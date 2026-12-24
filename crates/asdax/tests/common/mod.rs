//! Scaffolding shared by the product-path tests: a private `asdax serve`
//! with its own state and runtime directories, and raw HTTP against it.
#![allow(dead_code)]

use std::fs;
use std::net::TcpListener;
use std::os::unix::fs::MetadataExt;
use std::path::{Path, PathBuf};
use std::process::Stdio;
use std::time::Duration;

use anyhow::{Context, bail};
use bytes::Bytes;
use http_body_util::{BodyExt, Full};
use hyper::header::{CONTENT_TYPE, HeaderName};
use hyper::http::Request;
use hyper::{Method, StatusCode};
use serde_json::{Value, json};
use sha2::{Digest, Sha256};
use tokio::process::{Child, Command};

pub fn repo_root() -> PathBuf {
    PathBuf::from(env!("CARGO_MANIFEST_DIR"))
        .join("../../")
        .canonicalize()
        .expect("repo root")
}

/// Missing prerequisite: report SKIP and exit 97.  Cargo translates a
/// non-zero test exit into its own failure status, so the Python test runner
/// also recognizes the `### SKIP:` marker in the log.
pub fn skip(reason: &str, hint: &str) -> ! {
    eprintln!("### SKIP: {reason}");
    if !hint.is_empty() {
        eprintln!("### HINT: {hint}");
    }
    std::process::exit(97);
}

pub fn require_file(path: &Path, hint: &str) {
    if !path.exists() {
        skip(&format!("missing {}", path.display()), hint);
    }
}

pub fn guest_arch() -> &'static str {
    if cfg!(target_arch = "x86_64") {
        "x86_64"
    } else {
        "aarch64"
    }
}

pub fn sha256_file(path: &Path) -> anyhow::Result<String> {
    Ok(format!("{:x}", Sha256::digest(&fs::read(path)?)))
}

pub fn file_blocks(path: &Path) -> anyhow::Result<u64> {
    Ok(fs::metadata(path)?.blocks())
}

pub fn free_port() -> u16 {
    TcpListener::bind("127.0.0.1:0")
        .expect("bind :0")
        .local_addr()
        .expect("local addr")
        .port()
}

/// One running `asdax serve` with its own state/runtime directories, plus
/// everything cleanup needs.
pub struct Env {
    pub work: PathBuf,
    pub state_dir: PathBuf,
    pub runtime_dir: PathBuf,
    pub api_port: u16,
    pub serve: Option<Child>,
    pub serve_log: PathBuf,
}

impl Env {
    pub async fn start() -> anyhow::Result<Env> {
        let root = repo_root();
        let bin = PathBuf::from(env!("CARGO_BIN_EXE_asdax"));
        let build = root.join("build");
        require_file(
            &build.join("kernel/Image"),
            "build the guest kernel (make kernel)",
        );
        require_file(
            &build.join(format!("bin/qemu-system-{}", guest_arch())),
            "build QEMU (make qemu)",
        );
        require_file(
            &build.join("bin/asdax-ublk-daemon"),
            "build the ublk daemon (make ublk-daemon)",
        );
        if unsafe { libc::geteuid() } != 0 {
            skip(
                "this test needs root (ublk ctrl device)",
                "rerun as root, or through `python3 -m lab test --all`",
            );
        }
        if cfg!(target_arch = "x86_64") && !Path::new("/dev/kvm").exists() {
            skip("x86_64 guests need /dev/kvm", "run on a KVM-capable host");
        }

        let work = {
            // Keep the prefix short: QEMU puts its qmp socket under
            // <runtime>/<template-id>/qmp.sock and unix sockets cap paths at
            // 108 bytes (a full UUID in the name overflows it).
            let base = std::env::temp_dir();
            let suffix = uuid::Uuid::new_v4().simple().to_string()[..8].to_string();
            let dir = base.join(format!("asdax-ci-{suffix}"));
            fs::create_dir_all(&dir)?;
            dir
        };
        let state_dir = work.join("state");
        let runtime_dir = work.join("runtime");
        fs::create_dir_all(&state_dir)?;
        fs::create_dir_all(&runtime_dir)?;
        let serve_log = work.join("serve.log");

        let api_port = free_port();
        let mut serve = Command::new(&bin)
            .args([
                "serve",
                "--listen",
                &format!("127.0.0.1:{api_port}"),
                "--port-range",
                "27000-27010",
            ])
            .env("ASDAX_STATE_DIR", &state_dir)
            .env("ASDAX_RUNTIME_DIR", &runtime_dir)
            .env("RUST_LOG", "info")
            .stdout(Stdio::from(fs::File::create(&serve_log)?))
            .stderr(Stdio::from(
                fs::OpenOptions::new().append(true).open(&serve_log)?,
            ))
            .spawn()
            .context("spawn asdax serve")?;

        // Wait for /health; if the process dies first, surface its log.
        let mut ok = false;
        for _ in 0..120 {
            if let Ok(true) = health(api_port).await {
                ok = true;
                break;
            }
            if let Some(status) = serve.try_wait()? {
                let _ = serve.wait().await;
                let log = fs::read_to_string(&serve_log).unwrap_or_default();
                bail!("serve exited early ({status}):\n{log}");
            }
            tokio::time::sleep(Duration::from_millis(500)).await;
        }
        if !ok {
            bail!("serve never became healthy; log at {}", serve_log.display());
        }

        Ok(Env {
            work,
            state_dir,
            runtime_dir,
            api_port,
            serve: Some(serve),
            serve_log,
        })
    }

    pub fn template_dir(&self, name: &str) -> PathBuf {
        self.state_dir.join("templates").join(name)
    }

    pub fn sandbox_dir(&self, id: &str) -> PathBuf {
        self.state_dir.join("sandboxes").join(id)
    }

    /// The `asdax` binary set up like `serve`: same state and runtime
    /// directories, so `template build` and the sandbox commands line up.
    pub fn asdax(&self) -> Command {
        let mut command = Command::new(PathBuf::from(env!("CARGO_BIN_EXE_asdax")));
        command
            .env("ASDAX_STATE_DIR", &self.state_dir)
            .env("ASDAX_RUNTIME_DIR", &self.runtime_dir);
        command
    }

    /// Run the CLI; a failure carries its output.
    pub async fn run_asdax(&self, args: &[&str]) -> anyhow::Result<()> {
        let out = self
            .asdax()
            .args(args)
            .output()
            .await
            .with_context(|| format!("run asdax {}", args.join(" ")))?;
        if !out.status.success() {
            bail!(
                "asdax {} failed:\n{}{}",
                args.join(" "),
                String::from_utf8_lossy(&out.stdout),
                String::from_utf8_lossy(&out.stderr)
            );
        }
        Ok(())
    }

    /// Stop the service, let it destroy its sandboxes, and remove everything
    /// the test created.
    pub async fn cleanup(&mut self) {
        // SIGTERM: serve destroys every sandbox in order before exiting.
        if let Some(child) = self.serve.take() {
            if let Some(pid) = child.id() {
                unsafe { libc::kill(pid as i32, libc::SIGTERM) };
            }
            let mut child = child;
            match tokio::time::timeout(Duration::from_secs(30), child.wait()).await {
                Ok(_) => {}
                Err(_) => {
                    let _ = child.start_kill();
                    let _ = child.wait().await;
                }
            }
        }
        self.stop_daemon();
        let _ = fs::remove_dir_all(&self.work);
    }

    /// The daemon is spawned by the `template build` CLI (serve only reuses
    /// it), so it outlives the serve.  Stop it and clear the socket/pid files
    /// it would otherwise leave behind.
    fn stop_daemon(&self) {
        let pid_file = self.state_dir.join("ublk-daemon.pid");
        let pid = fs::read_to_string(&pid_file)
            .ok()
            .and_then(|pid| pid.trim().parse::<i32>().ok());
        if let Some(pid) = pid {
            unsafe { libc::kill(pid, libc::SIGTERM) };
            for _ in 0..50 {
                if unsafe { libc::kill(pid, 0) } != 0 {
                    break;
                }
                std::thread::sleep(Duration::from_millis(100));
            }
            unsafe { libc::kill(pid, libc::SIGKILL) };
        }
        let _ = fs::remove_file(self.state_dir.join("ublk-daemon.sock"));
        let _ = fs::remove_file(pid_file);
    }
}

impl Drop for Env {
    fn drop(&mut self) {
        // A test may panic past `cleanup`: nothing root-owned may outlive it.
        // SIGKILL is blunt, but QEMU then dies with its parent (pdeathsig)
        // and the next service start sweeps stale ublk devices.
        if let Some(child) = self.serve.take()
            && let Some(pid) = child.id()
        {
            unsafe { libc::kill(pid as i32, libc::SIGKILL) };
        }
        self.stop_daemon();
        let _ = fs::remove_dir_all(&self.work);
    }
}

pub async fn health(api_port: u16) -> anyhow::Result<bool> {
    let (status, body) = raw_request(
        api_port,
        None,
        Method::GET,
        "/health",
        Vec::new(),
        Vec::new(),
    )
    .await?;
    Ok(status == StatusCode::OK && body == *"ok")
}

pub async fn create_sandbox(
    env: &Env,
    template: &str,
    timeout_secs: u64,
) -> anyhow::Result<String> {
    let (status, body) = raw_request(
        env.api_port,
        None,
        Method::POST,
        "/sandboxes",
        json!({
            "templateID": template,
            "timeout": timeout_secs,
            "envVars": {},
            "metadata": {},
        })
        .to_string()
        .into_bytes(),
        Vec::new(),
    )
    .await?;
    if !status.is_success() {
        bail!("create sandbox: HTTP {status}: {body:?}");
    }
    let value: Value = serde_json::from_slice(&body)?;
    Ok(value["sandboxID"]
        .as_str()
        .context("answer names no sandboxID")?
        .to_string())
}

pub async fn delete_sandbox(env: &Env, id: &str) -> anyhow::Result<()> {
    let (status, body) = raw_request(
        env.api_port,
        None,
        Method::DELETE,
        &format!("/sandboxes/{id}"),
        Vec::new(),
        Vec::new(),
    )
    .await?;
    if !status.is_success() {
        bail!("delete sandbox {id}: HTTP {status}: {body:?}");
    }
    Ok(())
}

/// Raw HTTP against the control plane (the client lives in the binary, not
/// in a library this test can link).
pub async fn raw_request(
    api_port: u16,
    sandbox_id: Option<&str>,
    method: Method,
    path: &str,
    body: Vec<u8>,
    extra_headers: Vec<(HeaderName, String)>,
) -> anyhow::Result<(StatusCode, Bytes)> {
    let client = hyper_util::client::legacy::Client::builder(hyper_util::rt::TokioExecutor::new())
        .build_http();
    let mut builder = Request::builder()
        .method(method)
        .uri(format!("http://127.0.0.1:{api_port}{path}"));
    let has_content_type = extra_headers.iter().any(|(name, _)| name == CONTENT_TYPE);
    if !body.is_empty() && !has_content_type {
        builder = builder.header(CONTENT_TYPE, "application/json");
    }
    if let Some(id) = sandbox_id {
        builder = builder.header("e2b-sandbox-id", id.to_string());
    }
    for (name, value) in extra_headers {
        builder = builder.header(name, value);
    }
    let request = builder.body(Full::new(Bytes::from(body)))?;
    let response = tokio::time::timeout(Duration::from_secs(120), client.request(request))
        .await
        .context("request timeout")?
        .context("request failed")?;
    let status = response.status();
    let body = response.into_body().collect().await?.to_bytes();
    Ok((status, body))
}

pub fn qemu_cmdline(env: &Env, sandbox_id: &str) -> anyhow::Result<String> {
    let pid: i32 = fs::read_to_string(env.sandbox_dir(sandbox_id).join("qemu.pid"))?
        .trim()
        .parse()
        .context("parse qemu.pid")?;
    Ok(String::from_utf8_lossy(&fs::read(format!("/proc/{pid}/cmdline"))?).replace('\0', " "))
}

/// Run `asdax sandbox <args...>` against the test's service with stdin bytes.
pub async fn sandbox_cli(
    env: &Env,
    args: &[&str],
    stdin: &[u8],
) -> anyhow::Result<std::process::Output> {
    let mut command = env.asdax();
    command
        .args([
            "--api-url",
            &format!("http://127.0.0.1:{}", env.api_port),
            "sandbox",
        ])
        .args(args)
        .stdin(Stdio::piped())
        .stdout(Stdio::piped())
        .stderr(Stdio::piped());
    let mut child = command.spawn()?;
    let mut pipe = child.stdin.take().context("stdin pipe")?;
    tokio::io::AsyncWriteExt::write_all(&mut pipe, stdin).await?;
    drop(pipe);
    Ok(child.wait_with_output().await?)
}
