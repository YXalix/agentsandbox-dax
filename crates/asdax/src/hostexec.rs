//! Intercepting E2B SDK command execution and running workspace-pure
//! commands on the host instead of in the guest.
//!
//! The Python SDK issues every `commands.run` as a Connect
//! (`application/connect+json`) server-streaming `Process.Start` request and
//! reads `StartResponse` events (`start`/`data`/`end`) back.  This module
//! buffers the first message of such a request, classifies the shell command
//! ([`classify`], ported from AgentENV), and:
//!
//!   - `Pure` + the sandbox exposes a host workspace (a daxfs split root the
//!     host mounts) + non-interactive: run `bash -c <script>` on the host
//!     under the workspace mount — every absolute guest path maps under the
//!     mount, so reads see exactly what the guest would read and writes land
//!     in the shared overlay, visible to the guest through d_revalidate.
//!     The result is returned as a synthesized envd event stream.
//!   - anything else: replay the buffered body byte for byte to the guest
//!     envd through the normal proxy path.
//!
//! Only the Connect JSON codec is decoded; any other content type is treated
//! as not interceptable and forwarded untouched.

pub mod classify;

use std::path::Path;
use std::pin::Pin;
use std::task::{Context as TaskContext, Poll};
use std::time::Duration;

use axum::body::Body;
use axum::http::header::CONTENT_TYPE;
use axum::http::{HeaderMap, HeaderValue, Method, StatusCode};
use axum::response::{IntoResponse, Response};
use bytes::{Bytes, BytesMut};
use http_body::{Body as HttpBody, Frame};
use http_body_util::BodyExt;
use tokio::io::AsyncReadExt;
use tokio::time::timeout;
use tracing::{info, warn};

use crate::proxy;
use crate::sandbox::App;

use classify::{Classification, Classifier};

/// envd's `Process.Start` RPC path, intercepted for host execution.
const START_PATH: &str = "/process.Process/Start";
/// Never buffer more of a request than the largest command anyone sanely
/// sends; a command beyond this falls back to the guest.
const MAX_START_REQUEST_BYTES: usize = 16 * 1024 * 1024;
/// How long the first message of a Start request may take to arrive.
const START_REQUEST_IDLE_TIMEOUT: Duration = Duration::from_secs(30);
/// Upper bound for a host-side command; pure commands are reads and short
/// edits, so a hit means the classifier was wrong about the workload.
const HOST_EXEC_TIMEOUT: Duration = Duration::from_secs(600);
/// Chunk size for synthesized stdout/stderr events.
const DATA_CHUNK: usize = 64 * 1024;

/// Entry point for every envd request: intercept `Process.Start` when we can
/// decode it, otherwise behave exactly like the plain proxy.
pub async fn handle(app: &App, req: axum::extract::Request, sandbox_id: &str) -> Response<Body> {
    let (parts, body) = req.into_parts();
    let interceptable = parts.method == Method::POST
        && parts
            .uri
            .path()
            .strip_prefix("/proxy")
            .unwrap_or(parts.uri.path())
            .ends_with(START_PATH)
        && connect_json(&parts.headers)
        && parts.headers.contains_key("e2b-sandbox-id");
    if !interceptable {
        return proxy::forward(
            app,
            axum::extract::Request::from_parts(parts, body),
            sandbox_id,
        )
        .await;
    }

    let buffered = match BufferedBody::read(body).await {
        Ok(buffered) => buffered,
        Err(status) => {
            warn!("sandbox {sandbox_id}: buffering Process.Start failed with {status}");
            return status.into_response();
        }
    };
    let request = decode_start_request(buffered.data());
    let workspace = app.workspace(sandbox_id).await;
    let script = request.as_ref().ok().and_then(|request| {
        request
            .process
            .as_ref()
            .and_then(|process| process.script.clone())
    });
    let interactive = request
        .as_ref()
        .ok()
        .is_some_and(|request| request.pty.is_some() || request.stdin == Some(true));
    let (route, classification) = match (&request, script.as_deref()) {
        (Ok(request), Some(_)) => {
            let process = request.process.as_ref().expect("script implies process");
            let result = Classifier::new("/").classify_detailed(&process.for_classification());
            let route = match result.classification {
                Classification::Pure if interactive => "guest-interactive",
                Classification::Pure if workspace.is_none() => "guest-no-workspace",
                Classification::Pure => "host",
                _ => "guest",
            };
            (route, result)
        }
        (Ok(_), None) => (
            "guest",
            classify::CommandClassification {
                classification: Classification::NonPure("unsupported_process"),
                read_only: false,
            },
        ),
        (Err(_), _) => (
            "guest",
            classify::CommandClassification {
                classification: Classification::Unknown("decode_failed"),
                read_only: false,
            },
        ),
    };
    let command_preview = script
        .as_deref()
        .map(|script| {
            let first = script.lines().next().unwrap_or(script);
            first.chars().take(100).collect::<String>()
        })
        .unwrap_or_default();
    info!(
        sandbox_id,
        route,
        classification = classification.classification.as_str(),
        reason = classification
            .classification
            .reason()
            .unwrap_or("not_applicable"),
        read_only = classification.read_only,
        command = %command_preview,
        "host file command observed"
    );

    if route != "host" {
        let req = axum::extract::Request::from_parts(parts, buffered.into_body());
        return proxy::forward(app, req, sandbox_id).await;
    }

    let workspace = workspace.expect("route host implies a workspace");
    let process = request
        .expect("route host implies a decoded request")
        .process
        .expect("script implies process");
    execute_on_host(&workspace, &process, sandbox_id).await
}

fn connect_json(headers: &HeaderMap) -> bool {
    headers
        .get(CONTENT_TYPE)
        .and_then(|value| value.to_str().ok())
        .and_then(|value| value.split(';').next())
        .is_some_and(|value| value.trim() == "application/connect+json")
}

/// One decoded `Process.Start` request: only what classification and host
/// execution consume.  Unknown JSON fields are ignored so newer SDKs keep
/// working.
#[derive(Debug, serde::Deserialize)]
struct StartRequest {
    process: Option<ProcessConfig>,
    #[serde(default)]
    pty: Option<serde_json::Value>,
    #[serde(default)]
    stdin: Option<bool>,
}

#[derive(Debug, Clone, serde::Deserialize)]
struct ProcessConfig {
    #[serde(default)]
    cmd: String,
    #[serde(default)]
    args: Vec<String>,
    #[serde(default)]
    cwd: Option<String>,
    /// The exact shell script when cmd is a shell running `-c <script>`.
    #[serde(skip)]
    script: Option<String>,
}

impl ProcessConfig {
    /// What [`Classifier`] sees: the process reduced to cmd/args/cwd.
    fn for_classification(&self) -> classify::ProcessStart {
        classify::ProcessStart {
            cmd: self.cmd.clone(),
            args: self.args.clone(),
            cwd: self.cwd.clone(),
        }
    }
}

fn decode_start_request(body: &[u8]) -> anyhow::Result<StartRequest> {
    let payload = first_message_payload(body)?;
    let mut request: StartRequest = serde_json::from_slice(payload)
        .map_err(|error| anyhow::anyhow!("decode StartRequest JSON: {error}"))?;
    if let Some(process) = request.process.as_mut() {
        process.script = shell_script(process);
    }
    Ok(request)
}

fn shell_script(process: &ProcessConfig) -> Option<String> {
    if !matches!(
        process.cmd.as_str(),
        "/bin/bash" | "bash" | "/bin/sh" | "sh"
    ) {
        return None;
    }
    match process.args.as_slice() {
        [flag, script] if flag == "-c" => Some(script.clone()),
        [login, flag, script] if login == "-l" && flag == "-c" => Some(script.clone()),
        _ => None,
    }
}

/// Returns whether `body` already holds one complete length-prefixed
/// Connect message.
fn has_complete_message(body: &[u8]) -> bool {
    message_len(body).is_some_and(|message_len| body.len() >= message_len)
}

/// Size of the first message, including its 5-byte prefix.
fn message_len(body: &[u8]) -> Option<usize> {
    if body.len() < 5 {
        return None;
    }
    let length = u32::from_be_bytes(body[1..5].try_into().expect("four bytes")) as usize;
    Some(5 + length)
}

fn first_message_payload(body: &[u8]) -> anyhow::Result<&[u8]> {
    let message_len = message_len(body)
        .ok_or_else(|| anyhow::anyhow!("truncated Process.Start request header"))?;
    if body[0] != 0 {
        anyhow::bail!("compressed or end-stream Process.Start frames are not supported");
    }
    if body.len() < message_len {
        anyhow::bail!("incomplete Process.Start request body");
    }
    Ok(&body[5..message_len])
}

// ---- request body buffering -------------------------------------------------

/// The part of a request body that was read for inspection, followed by the
/// part that was not, so the guest receives the request byte for byte.
struct BufferedBody {
    data: Bytes,
    trailers: Option<Frame<Bytes>>,
    remaining: Body,
}

impl BufferedBody {
    /// Reads `body` until the first Connect message is complete, the body
    /// ends, or the limits trip, so a streaming request is not held back.
    async fn read(body: Body) -> Result<Self, StatusCode> {
        let mut data = BytesMut::new();
        let mut trailers = None;
        let mut remaining = body;
        while !has_complete_message(&data) && data.len() <= MAX_START_REQUEST_BYTES {
            match timeout(START_REQUEST_IDLE_TIMEOUT, remaining.frame()).await {
                Ok(Some(Ok(frame))) => match frame.into_data() {
                    Ok(chunk) => data.extend_from_slice(&chunk),
                    Err(frame) => {
                        trailers = Some(frame);
                        break;
                    }
                },
                Ok(Some(Err(error))) => {
                    warn!("cannot read Process.Start body for host inspection: {error}");
                    return Err(StatusCode::BAD_REQUEST);
                }
                Ok(None) => break,
                Err(_) => {
                    warn!(
                        idle_timeout_ms = START_REQUEST_IDLE_TIMEOUT.as_millis() as u64,
                        "client stalled sending Process.Start body"
                    );
                    return Err(StatusCode::GATEWAY_TIMEOUT);
                }
            }
        }
        Ok(Self {
            data: data.freeze(),
            trailers,
            remaining,
        })
    }

    fn data(&self) -> &[u8] {
        &self.data
    }

    fn into_body(self) -> Body {
        Body::new(ReplayBody {
            data: (!self.data.is_empty()).then_some(self.data),
            trailers: self.trailers,
            remaining: self.remaining,
        })
    }
}

/// Replays the buffered part of a request body, then streams the rest.
struct ReplayBody {
    data: Option<Bytes>,
    trailers: Option<Frame<Bytes>>,
    remaining: Body,
}

impl HttpBody for ReplayBody {
    type Data = Bytes;
    type Error = axum::Error;

    fn poll_frame(
        self: Pin<&mut Self>,
        cx: &mut TaskContext<'_>,
    ) -> Poll<Option<Result<Frame<Bytes>, axum::Error>>> {
        let this = self.get_mut();
        if let Some(data) = this.data.take() {
            return Poll::Ready(Some(Ok(Frame::data(data))));
        }
        if let Some(trailers) = this.trailers.take() {
            return Poll::Ready(Some(Ok(trailers)));
        }
        Pin::new(&mut this.remaining).poll_frame(cx)
    }
}

// ---- host execution ----------------------------------------------------------

/// Runs one classified-pure command on the host against the sandbox's
/// workspace mount and answers with a synthesized envd event stream.
///
/// The command runs in a private mount namespace that re-bases the guest's
/// filesystem view onto the host: the workspace is bound over `/`, fresh
/// devtmpfs/proc/sysfs cover their empty image directories, and the host's
/// `/usr /bin /sbin /lib /lib64` are spliced back in via `/proc/1/root` so
/// host coreutils keep working.  Every absolute guest path (`/testbed/a`,
/// even symlinks baked into the image) then resolves exactly where the guest
/// would resolve it, while `/tmp` stays the shared daxfs directory.
async fn execute_on_host(
    workspace: &Path,
    process: &ProcessConfig,
    sandbox_id: &str,
) -> Response<Body> {
    let script = process
        .script
        .clone()
        .expect("host route implies a shell script");
    let cwd = process.cwd.as_deref().unwrap_or("/");
    let host_cwd = workspace.join(cwd.trim_start_matches('/'));
    if !host_cwd.is_dir() {
        return event_stream_error(&format!("cwd {cwd} does not exist in the workspace"));
    }

    let shell = match process.cmd.as_str() {
        "/bin/sh" | "sh" => "/bin/sh",
        _ => "/bin/bash",
    };
    let started = std::time::Instant::now();
    let mut child = match spawn_in_namespace(workspace, cwd, shell, &script) {
        Ok(child) => child,
        Err(error) => {
            warn!("sandbox {sandbox_id}: host exec spawn failed: {error:#}");
            return event_stream_error(&format!("host exec spawn failed: {error}"));
        }
    };
    let pid = child.id().unwrap_or(0);
    let mut stdout = child.stdout.take().expect("piped stdout");
    let mut stderr = child.stderr.take().expect("piped stderr");

    // Read both pipes while waiting so a chatty command cannot deadlock on a
    // full stderr buffer while stdout is being drained.
    let mut out = Vec::new();
    let mut err = Vec::new();
    let exit = tokio::time::timeout(
        HOST_EXEC_TIMEOUT,
        drive_to_exit(&mut child, &mut stdout, &mut stderr, &mut out, &mut err),
    )
    .await;
    let exit = match exit {
        Err(_) => {
            warn!(
                sandbox_id,
                pid,
                timeout_s = HOST_EXEC_TIMEOUT.as_secs(),
                "host command timed out; killing it"
            );
            let _ = child.start_kill();
            let _ = child.wait().await;
            return event_stream_error("host command timed out");
        }
        Ok(Err(error)) => {
            warn!("sandbox {sandbox_id}: host exec failed: {error:#}");
            return event_stream_error(&format!("host exec failed: {error}"));
        }
        Ok(Ok(exit)) => exit,
    };
    info!(
        sandbox_id,
        pid,
        exit_code = exit,
        stdout_bytes = out.len(),
        stderr_bytes = err.len(),
        elapsed_ms = started.elapsed().as_millis() as u64,
        "host command finished"
    );
    event_stream(exit, &out, &err)
}

/// Reads both pipes until EOF and reaps the child.  The pipes close no later
/// than process exit, so `wait` finishing is the only exit condition.
async fn drive_to_exit(
    child: &mut tokio::process::Child,
    stdout: &mut tokio::process::ChildStdout,
    stderr: &mut tokio::process::ChildStderr,
    out: &mut Vec<u8>,
    err: &mut Vec<u8>,
) -> std::io::Result<i32> {
    let mut wait = Box::pin(child.wait());
    let mut out_buf = [0u8; 8192];
    let mut err_buf = [0u8; 8192];
    let mut out_open = true;
    let mut err_open = true;
    loop {
        tokio::select! {
            status = &mut wait => {
                // The process is gone; nothing more can block a full drain.
                stdout.read_to_end(out).await.ok();
                stderr.read_to_end(err).await.ok();
                let status = status?;
                return Ok(status.code().unwrap_or(-1));
            }
            read = stdout.read(&mut out_buf), if out_open => {
                match read {
                    Ok(0) => out_open = false,
                    Ok(n) => out.extend_from_slice(&out_buf[..n]),
                    Err(_) => out_open = false,
                }
            }
            read = stderr.read(&mut err_buf), if err_open => {
                match read {
                    Ok(0) => err_open = false,
                    Ok(n) => err.extend_from_slice(&err_buf[..n]),
                    Err(_) => err_open = false,
                }
            }
        }
    }
}

/// Spawns `shell -c script` inside a private mount namespace whose `/` is
/// the workspace.  Runs as the host user (root), so the namespace setup is a
/// plain `unshare(CLONE_NEWNS)` plus mounts in the forked child before exec.
fn spawn_in_namespace(
    workspace: &Path,
    cwd: &str,
    shell: &str,
    script: &str,
) -> std::io::Result<tokio::process::Child> {
    use std::os::unix::io::AsRawFd as _;
    use std::os::unix::process::CommandExt as _;

    let workspace = workspace.canonicalize()?;
    // `cwd` is a guest path; inside the namespace it is a workspace path.
    let cwd_ns = Path::new("/").join(cwd.trim_start_matches('/'));
    // The shell is opened in the parent and inherited: execve through
    // /proc/self/fd has no cross-mount-namespace restriction (unlike
    // bind-mounting from such an fd, see rebasing_mounts).
    let shell_fd = nix::fcntl::open(
        shell,
        nix::fcntl::OFlag::O_RDONLY,
        nix::sys::stat::Mode::empty(),
    )
    .map_err(|error| std::io::Error::other(format!("open {shell}: {error}")))?;
    nix::fcntl::fcntl(
        &shell_fd,
        nix::fcntl::FcntlArg::F_SETFD(nix::fcntl::FdFlag::empty()),
    )
    .map_err(|error| std::io::Error::other(format!("clear cloexec: {error}")))?;
    let shell_ns = format!("/proc/self/fd/{}", shell_fd.as_raw_fd());

    let mut command = tokio::process::Command::new(&shell_ns);
    command
        .arg("-c")
        .arg(script)
        .env_clear()
        .env(
            "PATH",
            "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin",
        )
        .env("HOME", "/root")
        .stdin(std::process::Stdio::null())
        .stdout(std::process::Stdio::piped())
        .stderr(std::process::Stdio::piped());
    unsafe {
        command.as_std_mut().pre_exec(move || {
            nix::sched::unshare(nix::sched::CloneFlags::CLONE_NEWNS)?;
            rebasing_mounts(&workspace, &cwd_ns)
        });
    }
    command.spawn()
}

/// Mount namespace setup for one host-executed command, running in the
/// forked child after `unshare(CLONE_NEWNS)`.  Only async-signal-safe-ish
/// syscalls: nix wrappers and `mkdir(2)`, no allocation-heavy std calls.
///
/// Everything the command needs from the host (the shell itself, the
/// coreutils directories) is opened by path BEFORE the workspace covers the
/// old root: bind-mounting from an fd opened in another mount namespace
/// fails with EINVAL.
fn rebasing_mounts(workspace: &Path, cwd_ns: &Path) -> std::io::Result<()> {
    use std::os::unix::io::{AsRawFd as _, IntoRawFd as _};

    use nix::mount::{MsFlags, mount};
    use nix::unistd::mkdir;

    fn mount_ctx(
        source: Option<&str>,
        target: &Path,
        fstype: Option<&str>,
        flags: MsFlags,
        data: Option<&str>,
        what: &str,
    ) -> std::io::Result<()> {
        mount(source, target, fstype, flags, data)
            .map_err(|error| std::io::Error::other(format!("mount {what}: {error}")))
    }

    /// Open without CLOEXEC: the shell fd stays alive for the execve through
    /// /proc/self/fd after all the mounts.
    fn open_kept(
        path: &str,
        flags: nix::fcntl::OFlag,
    ) -> std::io::Result<std::os::unix::io::OwnedFd> {
        nix::fcntl::open(path, flags, nix::sys::stat::Mode::empty())
            .map_err(|error| std::io::Error::other(format!("open {path}: {error}")))
    }

    const NONE: Option<&str> = None;
    // Nothing the namespace mounts may propagate back to the host.
    mount_ctx(
        NONE,
        Path::new("/"),
        NONE,
        MsFlags::MS_REC | MsFlags::MS_PRIVATE,
        NONE,
        "make-private",
    )?;
    // Open the host directories while the old root still resolves: the
    // workspace bind below covers these paths, and an fd opened in another
    // mount namespace (before unshare) cannot be bind-mounted here, so the
    // child opens them itself after unshare.
    let mut host_dirs: Vec<(std::os::unix::io::OwnedFd, &'static str)> = Vec::new();
    for dir in ["/usr", "/bin", "/sbin", "/lib", "/lib64"] {
        if Path::new(dir).is_dir() {
            host_dirs.push((open_kept(dir, nix::fcntl::OFlag::O_RDONLY)?, dir));
        }
    }
    // Open the workspace before it covers its own host path, stack it over
    // the namespace root, then pin it as "/" via fchdir + chroot(".").  The
    // mount stacked on "/" is not followed by lookups starting from the
    // inherited root, so the chroot is what actually re-bases every absolute
    // path onto the guest's filesystem.
    let workspace_fd = open_kept(
        workspace.to_string_lossy().as_ref(),
        nix::fcntl::OFlag::O_PATH | nix::fcntl::OFlag::O_DIRECTORY,
    )?;
    mount_ctx(
        Some(workspace.to_string_lossy().as_ref()),
        Path::new("/"),
        NONE,
        MsFlags::MS_BIND,
        NONE,
        "workspace-bind",
    )?;
    nix::unistd::fchdir(&workspace_fd)
        .map_err(|error| std::io::Error::other(format!("fchdir workspace: {error}")))?;
    nix::unistd::chroot(".")
        .map_err(|error| std::io::Error::other(format!("chroot workspace: {error}")))?;
    nix::unistd::close(workspace_fd.into_raw_fd()).ok();
    // Fresh virtual filesystems on the image's directories (the guest init
    // leaves empty mount-point dirs behind; create them when absent).
    for (target, fstype) in [("/dev", "devtmpfs"), ("/proc", "proc"), ("/sys", "sysfs")] {
        let target = Path::new(target);
        if !target.is_dir() {
            mkdir(
                target,
                nix::sys::stat::Mode::S_IRWXU
                    | nix::sys::stat::Mode::S_IRGRP
                    | nix::sys::stat::Mode::S_IXGRP
                    | nix::sys::stat::Mode::S_IROTH
                    | nix::sys::stat::Mode::S_IXOTH,
            )
            .or_else(|error| match error {
                nix::errno::Errno::EEXIST => Ok(()),
                error => Err(error),
            })
            .map_err(|error| {
                std::io::Error::other(format!("mkdir {}: {error}", target.display()))
            })?;
        }
        mount_ctx(
            Some(fstype),
            target,
            Some(fstype),
            MsFlags::empty(),
            NONE,
            fstype,
        )?;
    }
    // Host binaries and libraries back on top, through the inherited fds:
    // /proc/self/fd only works once the fresh procfs above is in place.
    for (fd, dir) in &host_dirs {
        let target = Path::new(dir);
        if !target.is_dir() {
            // Creates the mount point in the workspace overlay; an empty
            // directory the guest can see as well, nothing more.
            mkdir(
                target,
                nix::sys::stat::Mode::S_IRWXU
                    | nix::sys::stat::Mode::S_IRGRP
                    | nix::sys::stat::Mode::S_IXGRP
                    | nix::sys::stat::Mode::S_IROTH
                    | nix::sys::stat::Mode::S_IXOTH,
            )
            .or_else(|error| match error {
                nix::errno::Errno::EEXIST => Ok(()),
                error => Err(error),
            })
            .map_err(|error| {
                std::io::Error::other(format!("mkdir {}: {error}", target.display()))
            })?;
        }
        mount_ctx(
            Some(format!("/proc/self/fd/{}", fd.as_raw_fd()).as_str()),
            target,
            NONE,
            MsFlags::MS_BIND,
            NONE,
            &format!("host-dir {dir}"),
        )?;
    }
    std::env::set_current_dir(cwd_ns)?;
    Ok(())
}

// ---- synthesized envd responses ------------------------------------------------

/// Builds the Connect JSON body for one server-streaming message.
fn envelope(json: &str) -> Bytes {
    let mut envelope = BytesMut::with_capacity(5 + json.len());
    envelope.extend_from_slice(&[0]);
    envelope.extend_from_slice(&(json.len() as u32).to_be_bytes());
    envelope.extend_from_slice(json.as_bytes());
    envelope.freeze()
}

fn start_event(pid: u32) -> Bytes {
    envelope(&format!(r#"{{"event":{{"start":{{"pid":{pid}}}}}}}"#))
}

fn data_events(stream: &str, chunks: &[u8]) -> Vec<Bytes> {
    chunks
        .chunks(DATA_CHUNK)
        .map(|chunk| {
            let encoded = base64::Engine::encode(&base64::engine::general_purpose::STANDARD, chunk);
            envelope(&format!(
                r#"{{"event":{{"data":{{"{stream}":"{encoded}"}}}}}}"#
            ))
        })
        .collect()
}

fn end_event(exit_code: i32) -> Bytes {
    envelope(&format!(
        r#"{{"event":{{"end":{{"exitCode":{exit_code},"exited":true}}}}}}"#
    ))
}

fn event_stream(exit_code: i32, stdout: &[u8], stderr: &[u8]) -> Response<Body> {
    let mut body = Vec::new();
    body.extend_from_slice(&start_event(1));
    for event in data_events("stdout", stdout) {
        body.extend_from_slice(&event);
    }
    for event in data_events("stderr", stderr) {
        body.extend_from_slice(&event);
    }
    body.extend_from_slice(&end_event(exit_code));
    connect_response(body)
}

fn event_stream_error(message: &str) -> Response<Body> {
    let escaped = message.replace('\\', "\\\\").replace('"', "\\\"");
    let mut body = Vec::new();
    body.extend_from_slice(&start_event(1));
    body.extend_from_slice(&envelope(&format!(
        r#"{{"event":{{"end":{{"exitCode":1,"exited":true,"error":"{escaped}"}}}}}}"#
    )));
    connect_response(body)
}

fn connect_response(body: Vec<u8>) -> Response<Body> {
    let mut response = Response::new(Body::from(body));
    *response.status_mut() = StatusCode::OK;
    let headers = response.headers_mut();
    headers.insert(
        CONTENT_TYPE,
        HeaderValue::from_static("application/connect+json"),
    );
    headers.insert("connect-protocol-version", HeaderValue::from_static("1"));
    response
}

#[cfg(test)]
mod tests {
    use super::*;
    use futures::future::FutureExt as _;

    fn envelope_of(value: serde_json::Value) -> Vec<u8> {
        let json = serde_json::to_vec(&value).unwrap();
        let mut body = Vec::new();
        body.push(0);
        body.extend_from_slice(&(json.len() as u32).to_be_bytes());
        body.extend_from_slice(&json);
        body
    }

    #[test]
    fn decodes_e2b_start_request() {
        let body = envelope_of(serde_json::json!({
            "process": {"cmd": "/bin/bash", "args": ["-l", "-c", "cat /testbed/a"], "cwd": "/testbed"},
            "stdin": false,
        }));
        let request = decode_start_request(&body).expect("valid request");
        let process = request.process.expect("process");
        assert_eq!(process.cmd, "/bin/bash");
        assert_eq!(process.script.as_deref(), Some("cat /testbed/a"));
        assert!(!process.for_classification().args.is_empty());
    }

    #[test]
    fn detects_complete_first_message() {
        let body = envelope_of(serde_json::json!({"process": {"cmd": "cat"}}));
        assert!(!has_complete_message(&body[..4]));
        assert!(!has_complete_message(&body[..body.len() - 1]));
        assert!(has_complete_message(&body));
        assert!(has_complete_message(&[body.as_slice(), b"tail"].concat()));
    }

    #[test]
    fn rejects_garbage_and_truncated_bodies() {
        assert!(decode_start_request(b"\0\0\0").is_err());
        assert!(decode_start_request(b"\x01\0\0\0\x02{}").is_err());
        assert!(decode_start_request(b"\0\0\0\x05{}").is_err());
        // A process of the wrong JSON type fails to decode, like it would
        // against envd's protobuf.
        let body = envelope_of(serde_json::json!({"process": 1}));
        assert!(decode_start_request(&body).is_err());
    }

    #[tokio::test]
    async fn namespace_rebasing_runs_against_the_workspace() {
        if unsafe { libc::geteuid() } != 0 {
            eprintln!("skipping: needs root");
            return;
        }
        let workspace =
            std::env::temp_dir().join(format!("asdax-ns-test-{}", uuid::Uuid::new_v4()));
        std::fs::create_dir_all(workspace.join("testbed/pkg")).unwrap();
        std::fs::write(workspace.join("testbed/pkg/marker.go"), "package pkg\n").unwrap();
        let mut child =
            spawn_in_namespace(&workspace, "/", "/bin/bash", "cat /testbed/pkg/marker.go")
                .expect("spawn in namespace");
        let mut out = String::new();
        child
            .stdout
            .take()
            .unwrap()
            .read_to_string(&mut out)
            .await
            .ok();
        let _ = child.wait().await;
        std::fs::remove_dir_all(&workspace).ok();
        assert_eq!(out, "package pkg\n", "namespace view must be the workspace");
    }

    #[test]
    fn envelopes_encode_protojson_events() {
        let body = event_stream(3, b"hello", b"oops");
        let bytes = http_body_util::BodyExt::collect(body.into_body())
            .now_or_never()
            .expect("ready")
            .unwrap()
            .to_bytes();
        let mut rest = &bytes[..];
        let mut events = Vec::new();
        while !rest.is_empty() {
            assert_eq!(rest[0], 0);
            let len = u32::from_be_bytes(rest[1..5].try_into().unwrap()) as usize;
            events.push(serde_json::from_slice::<serde_json::Value>(&rest[5..5 + len]).unwrap());
            rest = &rest[5 + len..];
        }
        assert_eq!(events[0]["event"]["start"]["pid"], 1);
        assert_eq!(
            events[1]["event"]["data"]["stdout"],
            base64::Engine::encode(&base64::engine::general_purpose::STANDARD, b"hello")
        );
        assert_eq!(
            events[2]["event"]["data"]["stderr"],
            base64::Engine::encode(&base64::engine::general_purpose::STANDARD, b"oops")
        );
        assert_eq!(events[3]["event"]["end"]["exitCode"], 3);
        assert_eq!(events[3]["event"]["end"]["exited"], true);
    }
}
