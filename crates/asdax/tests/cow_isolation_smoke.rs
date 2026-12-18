//! Product-path self-test: COW isolation for `--mode daxfs --backing-pmem`.
//!
//! Port of the former dev/daxfs-cow-isolation-smoke.sh (deleted when this
//! test replaced it): it drives the real `asdax serve` binary over its HTTP
//! API and envd's connect-protocol command channel, so the assertions cover
//! template build, snapshot restore, sandbox lifecycle and the ublk-backed
//! writable-pmem isolation model end to end.
//!
//! Proven (mirroring the bash smoke's STEP-1..7):
//!   1. overlay isolation between two sandboxes (guest check + the peer's
//!      region-cow.raw gains no blocks);
//!   2. both sandboxes map the same read-only backing device for pmem1 while
//!      holding private COW devices for pmem0; pure base reads cause zero
//!      COW write amplification;
//!   3. a sandbox that bypasses daxfs and pwrites /dev/pmem0 directly
//!      (superblock + base inodes + pcache) cannot poison the peer, a
//!      freshly created sandbox, or the template;
//!   4. teardown deletes every sandbox without a STOP_DEV timeout.
//!
//! Run with:
//!   sudo -E cargo test -p asdax --test cow_isolation_smoke -- --ignored --nocapture
//! Prerequisites: root, guest kernel + QEMU + mkdaxfs + ublk-daemon built
//! (`make artifacts`), /dev/kvm on x86_64 hosts.

use std::fs;
use std::io::Read as _;
use std::net::TcpListener;
use std::os::unix::fs::{MetadataExt, PermissionsExt};
use std::path::{Path, PathBuf};
use std::process::Stdio;
use std::time::Duration;

use anyhow::{Context, anyhow, bail};
use base64::Engine;
use bytes::Bytes;
use http_body_util::{BodyExt, Full};
use hyper::header::{CONTENT_TYPE, HeaderName};
use hyper::http::Request;
use hyper::{Method, StatusCode};
use serde_json::{Value, json};
use sha2::{Digest, Sha256};
use tokio::process::{Child, Command};

/// The guest-side attack helper: overwrite superblock, base metadata and
/// pcache slots directly through /dev/pmem0, bypassing daxfs entirely.
const POISON_C: &str = r#"
#include <fcntl.h>
#include <stdio.h>
#include <stdlib.h>
#include <unistd.h>
int main(void)
{
    static unsigned char buf[4096];
    int fd = open("/dev/pmem0", O_RDWR);
    if (fd < 0) { perror("open /dev/pmem0"); return 1; }
    for (size_t i = 0; i < sizeof(buf); i++) buf[i] = 0xA5;
    if (pwrite(fd, buf, sizeof(buf), 0) != sizeof(buf)) { perror("pwrite sb"); return 1; }
    if (pwrite(fd, buf, sizeof(buf), 4096) != sizeof(buf)) { perror("pwrite base"); return 1; }
    for (off_t off = 128 * 1024 * 1024; off < 132 * 1024 * 1024; off += sizeof(buf))
        if (pwrite(fd, buf, sizeof(buf), off) != sizeof(buf)) { perror("pwrite pcache"); return 1; }
    fsync(fd);
    close(fd);
    write(1, "POISON_OK\n", 10);
    return 0;
}
"#;

const TEMPLATE: &str = "selftest-cow-isolation";

fn repo_root() -> PathBuf {
    PathBuf::from(env!("CARGO_MANIFEST_DIR"))
        .join("../../")
        .canonicalize()
        .expect("repo root")
}

fn require_file(path: &Path, hint: &str) {
    if !path.exists() {
        panic!("missing {} — {}", path.display(), hint);
    }
}

fn guest_arch() -> &'static str {
    if cfg!(target_arch = "x86_64") {
        "x86_64"
    } else {
        "aarch64"
    }
}

fn sha256_file(path: &Path) -> anyhow::Result<String> {
    Ok(format!("{:x}", Sha256::digest(&fs::read(path)?)))
}

fn file_blocks(path: &Path) -> anyhow::Result<u64> {
    Ok(fs::metadata(path)?.blocks())
}

fn free_port() -> u16 {
    TcpListener::bind("127.0.0.1:0")
        .expect("bind :0")
        .local_addr()
        .expect("local addr")
        .port()
}

/// One running `asdax serve` with its own state/runtime directories, plus
/// everything cleanup needs.
struct Env {
    work: PathBuf,
    state_dir: PathBuf,
    runtime_dir: PathBuf,
    api_port: u16,
    serve: Option<Child>,
    serve_log: PathBuf,
}

impl Env {
    async fn start() -> anyhow::Result<Env> {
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
        require_file(&build.join("bin/mkdaxfs"), "build mkdaxfs (make daxfs)");
        require_file(
            &build.join("bin/asdax-ublk-daemon"),
            "build the ublk daemon (make ublk-daemon)",
        );
        if unsafe { libc::geteuid() } != 0 {
            bail!("this test needs root (ublk ctrl device); run it under sudo");
        }
        if cfg!(target_arch = "x86_64") && !Path::new("/dev/kvm").exists() {
            bail!("x86_64 guests need /dev/kvm");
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

    fn template_dir(&self, name: &str) -> PathBuf {
        self.state_dir.join("templates").join(name)
    }

    fn sandbox_dir(&self, id: &str) -> PathBuf {
        self.state_dir.join("sandboxes").join(id)
    }

    async fn build_template(&self, rootfs: &Path) -> anyhow::Result<()> {
        let bin = PathBuf::from(env!("CARGO_BIN_EXE_asdax"));
        let mut args = vec![
            "template".to_string(),
            "build".to_string(),
            "--name".to_string(),
            TEMPLATE.to_string(),
            "--mode".to_string(),
            "daxfs".to_string(),
            "--backing-pmem".to_string(),
            "--rootfs".to_string(),
            rootfs.display().to_string(),
            "--memory".to_string(),
            "512M".to_string(),
            "--smp".to_string(),
            "2".to_string(),
            "--force".to_string(),
        ];
        if cfg!(target_arch = "x86_64") {
            args.push("--accel".to_string());
            args.push("kvm".to_string());
        }
        let out = Command::new(&bin)
            .args(&args)
            .env("ASDAX_STATE_DIR", &self.state_dir)
            .env("ASDAX_RUNTIME_DIR", &self.runtime_dir)
            .output()
            .await
            .context("run asdax template build")?;
        if !out.status.success() {
            bail!(
                "template build failed:\n{}{}",
                String::from_utf8_lossy(&out.stdout),
                String::from_utf8_lossy(&out.stderr)
            );
        }
        Ok(())
    }

    async fn cleanup(&mut self) {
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
        // The daemon is spawned by the `template build` CLI (serve only
        // reuses it), so it outlives the serve.  Stop it and clear the
        // socket/pid files it would otherwise leave behind.
        let pid_file = self.state_dir.join("ublk-daemon.pid");
        if let Ok(pid) = fs::read_to_string(&pid_file) {
            if let Ok(pid) = pid.trim().parse::<i32>() {
                unsafe { libc::kill(pid, libc::SIGTERM) };
                for _ in 0..20 {
                    if unsafe { libc::kill(pid, 0) } != 0 {
                        break;
                    }
                    tokio::time::sleep(Duration::from_millis(100)).await;
                }
                unsafe { libc::kill(pid, libc::SIGKILL) };
            }
        }
        let _ = fs::remove_file(self.state_dir.join("ublk-daemon.sock"));
        let _ = fs::remove_file(pid_file);
        let _ = fs::remove_dir_all(&self.work);
    }
}

async fn health(api_port: u16) -> anyhow::Result<bool> {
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

async fn create_sandbox(env: &Env, timeout_secs: u64) -> anyhow::Result<String> {
    let (status, body) = raw_request(
        env.api_port,
        None,
        Method::POST,
        "/sandboxes",
        json!({
            "templateID": TEMPLATE,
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

async fn delete_sandbox(env: &Env, id: &str) -> anyhow::Result<()> {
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
async fn raw_request(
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

struct ExecOut {
    stdout: String,
    stderr: String,
    exit_code: i64,
}

/// Run a shell snippet inside a sandbox through envd's connect-protocol
/// command channel (`POST /proxy/process.Process/Start`).
async fn exec_guest(env: &Env, sandbox_id: &str, script: &str) -> anyhow::Result<ExecOut> {
    let payload = json!({
        "process": {"cmd": "/bin/sh", "args": ["-c", format!(": $(true); {script}")]}
    })
    .to_string()
    .into_bytes();
    let mut frame = vec![0x00u8];
    frame.extend_from_slice(&(payload.len() as u32).to_be_bytes());
    frame.extend_from_slice(&payload);

    let headers = vec![
        (
            HeaderName::from_static("content-type"),
            "application/connect+json".to_string(),
        ),
        (
            HeaderName::from_static("connect-protocol-version"),
            "1".to_string(),
        ),
    ];
    let (status, body) = tokio::time::timeout(
        Duration::from_secs(120),
        raw_request(
            env.api_port,
            Some(sandbox_id),
            Method::POST,
            "/proxy/process.Process/Start",
            frame,
            headers,
        ),
    )
    .await
    .context("exec request timeout")??;
    if status != StatusCode::OK {
        bail!("exec: HTTP {status}: {}", String::from_utf8_lossy(&body));
    }

    // The connect envelope is a stream of 0x00 + u32-BE-length + JSON frames
    // (the flag byte's end-of-stream bit is ignored, like the SDK does).
    let mut stdout = Vec::new();
    let mut stderr = Vec::new();
    let mut exit_code: Option<i64> = None;
    let mut i = 0usize;
    while i + 5 <= body.len() {
        let len = u32::from_be_bytes([body[i + 1], body[i + 2], body[i + 3], body[i + 4]]) as usize;
        i += 5;
        if i + len > body.len() {
            break;
        }
        let msg: Value = serde_json::from_slice(&body[i..i + len])?;
        i += len;
        let event = &msg["event"];
        if let Some(data) = event.get("data") {
            for (slot, field) in [(&mut stdout, "stdout"), (&mut stderr, "stderr")] {
                if let Some(encoded) = data.get(field).and_then(Value::as_str) {
                    let decoded = base64::engine::general_purpose::STANDARD
                        .decode(encoded)
                        .context("decode connect data frame")?;
                    slot.extend_from_slice(&decoded);
                }
            }
        }
        if let Some(end) = event.get("end") {
            if let Some(code) = end.get("exitCode").and_then(Value::as_i64) {
                exit_code = Some(code);
            } else if end.get("exited").and_then(Value::as_bool) == Some(true) {
                let status = end.get("status").and_then(Value::as_str).unwrap_or("");
                exit_code = Some(
                    status
                        .rsplit(' ')
                        .next()
                        .and_then(|n| n.parse::<i64>().ok())
                        .unwrap_or(1),
                );
            }
        }
    }

    Ok(ExecOut {
        stdout: String::from_utf8_lossy(&stdout).into_owned(),
        stderr: String::from_utf8_lossy(&stderr).into_owned(),
        exit_code: exit_code.unwrap_or(1),
    })
}

async fn exec_must(env: &Env, sandbox_id: &str, script: &str) -> anyhow::Result<String> {
    let out = exec_guest(env, sandbox_id, script).await?;
    if out.exit_code != 0 {
        bail!(
            "guest command failed ({script}): exit {}\nstdout: {}\nstderr: {}",
            out.exit_code,
            out.stdout,
            out.stderr
        );
    }
    Ok(out.stdout)
}

/// Like exec_must, but judges by stdout content only: the poison helper
/// prints its completion marker after every pwrite + fsync succeeded, while
/// the process itself may then die by signal in the corrupted-rootfs
/// environment it just created (the bash smoke grepped stdout for the same
/// reason).
async fn exec_expect_stdout(
    env: &Env,
    sandbox_id: &str,
    script: &str,
    needle: &str,
) -> anyhow::Result<String> {
    let out = exec_guest(env, sandbox_id, script).await?;
    if !out.stdout.contains(needle) {
        bail!(
            "guest command output lacks {needle:?} ({script}): exit {}\nstdout: {}\nstderr: {}",
            out.exit_code,
            out.stdout,
            out.stderr
        );
    }
    Ok(out.stdout)
}

/// The /dev/ublkbN device that fronts the template's backing.img.
async fn backing_device(env: &Env) -> anyhow::Result<String> {
    let daemon = asdax_ublk::UblkDaemonClient::new(env.state_dir.join("ublk-daemon.sock"));
    let backing = env.template_dir(TEMPLATE).join("backing.img");
    let devices = daemon.list().await.context("list daemon devices")?;
    devices
        .into_iter()
        .find(|d| d.backing == backing)
        .map(|d| format!("/dev/ublkb{}", d.id))
        .ok_or_else(|| anyhow!("no daemon loop device over {}", backing.display()))
}

fn qemu_cmdline(env: &Env, sandbox_id: &str) -> anyhow::Result<String> {
    let pid: i32 = fs::read_to_string(env.sandbox_dir(sandbox_id).join("qemu.pid"))?
        .trim()
        .parse()
        .context("parse qemu.pid")?;
    Ok(String::from_utf8_lossy(&fs::read(format!("/proc/{pid}/cmdline"))?).replace('\0', " "))
}

fn make_rootfs(work: &Path) -> anyhow::Result<Vec<(String, String)>> {
    let rootfs = work.join("rootfs");
    fs::create_dir_all(rootfs.join("bin"))?;
    fs::create_dir_all(rootfs.join("etc"))?;
    fs::create_dir_all(rootfs.join("data"))?;

    let busybox = repo_root().join(format!(
        "build/dl/busybox/busybox-{}",
        if cfg!(target_arch = "x86_64") {
            "amd64"
        } else {
            "arm64"
        }
    ));
    require_file(&busybox, "fetch busybox (make busybox)");
    fs::copy(&busybox, rootfs.join("bin/busybox"))?;
    fs::set_permissions(rootfs.join("bin/busybox"), PermissionsExt::from_mode(0o755))?;
    // Explicit "busybox" target name: `cp busybox-<arch> bin/` would leave
    // every applet symlink dangling (guest /init then fails with ENOENT).
    for applet in String::from_utf8(
        std::process::Command::new(&busybox)
            .arg("--list")
            .output()
            .context("busybox --list")?
            .stdout,
    )?
    .lines()
    {
        std::os::unix::fs::symlink("busybox", rootfs.join("bin").join(applet))?;
    }
    fs::write(
        rootfs.join("init"),
        "#!/bin/sh\nwhile :; do sleep 3600; done\n",
    )?;
    fs::set_permissions(rootfs.join("init"), PermissionsExt::from_mode(0o755))?;
    fs::write(rootfs.join("etc/marker"), "cow-isolation-v1\n")?;

    // 32 MiB of base data across 32 files; remember two of their digests for
    // the post-attack integrity assertions (the guest hashes with busybox
    // sha256sum, the host with the sha2 crate).
    let mut digests = Vec::new();
    for i in 0..32u32 {
        let name = format!("f{i:02}.bin");
        let mut file = fs::File::open("/dev/urandom")?;
        let mut bytes = vec![0u8; 1024 * 1024];
        file.read_exact(&mut bytes)?;
        fs::write(rootfs.join("data").join(&name), &bytes)?;
        if i <= 1 {
            digests.push((
                format!("data/{name}"),
                format!("{:x}", Sha256::digest(&bytes)),
            ));
        }
    }

    let poison_src = work.join("pmem_poison.c");
    fs::write(&poison_src, POISON_C)?;
    let status = std::process::Command::new("gcc")
        .args([
            "-static",
            "-O2",
            "-o",
            rootfs.join("bin/pmem_poison").to_str().unwrap(),
            poison_src.to_str().unwrap(),
        ])
        .status()
        .context("gcc (needed to build the guest poison helper)")?;
    if !status.success() {
        bail!("gcc failed to build the poison helper");
    }
    Ok(digests)
}

async fn run_checks(env: &Env, digests: &[(String, String)]) -> anyhow::Result<()> {
    let (_, f00_sha) = &digests[0];
    let (_, f01_sha) = &digests[1];

    let template_region = env.template_dir(TEMPLATE).join("region.raw");
    let region_sha_before = sha256_file(&template_region)?;
    let sb_a = create_sandbox(env, 600).await?;
    let sb_b = create_sandbox(env, 600).await?;
    println!("### sandboxes up: A={sb_a} B={sb_b}");

    // ---- 1. overlay isolation ------------------------------------------------
    exec_must(env, &sb_a, "echo secret_a > /only_in_a.txt; sync").await?;
    exec_must(env, &sb_b, "test ! -e /only_in_a.txt").await?;
    let cow_b = env.sandbox_dir(&sb_b).join("region-cow.raw");
    let cow_b_before = file_blocks(&cow_b)?;
    exec_must(
        env,
        &sb_a,
        "dd if=/dev/zero of=/grow_a.bin bs=1M count=2; sync",
    )
    .await?;
    assert_eq!(
        file_blocks(&cow_b)?,
        cow_b_before,
        "A's writes leaked into B's COW region"
    );
    println!("### STEP-1-OK overlay isolated between A and B");

    // ---- 2. shared read-only backing, private pmem0 --------------------------
    let bdev = backing_device(env).await?;
    for id in [&sb_a, &sb_b] {
        let cmdline = qemu_cmdline(env, id)?;
        assert!(
            cmdline.contains(&format!("mem-path={bdev},")),
            "sandbox {id} pmem1 is not the shared backing device {bdev}: {cmdline}"
        );
    }
    println!("### STEP-2-OK both sandboxes share read-only base device {bdev}");

    let cow_before = file_blocks(&cow_b)?;
    exec_must(env, &sb_b, "sha256sum /data/*.bin > /dev/null; sync").await?;
    let cow_after = file_blocks(&cow_b)?;
    assert_eq!(
        cow_before, cow_after,
        "guest B pure reads caused COW write amplification"
    );
    println!("### STEP-2B-OK guest B read all 32 MiB of base files with zero COW writes");

    // ---- 3. direct /dev/pmem0 write attack in A ------------------------------
    exec_must(env, &sb_b, "sha256sum /data/f00.bin").await?;
    let poison = exec_expect_stdout(env, &sb_a, "/bin/pmem_poison", "POISON_OK").await?;
    println!(
        "### STEP-3-OK sandbox A directly overwrote /dev/pmem0 ({})",
        poison.trim()
    );

    let check = exec_must(
        env,
        &sb_b,
        "cat /etc/marker; sha256sum /data/f00.bin /data/f01.bin",
    )
    .await?;
    assert!(
        check.contains("cow-isolation-v1"),
        "B marker corrupted: {check}"
    );
    assert!(
        check.contains(f00_sha),
        "B f00.bin poisoned after A pmem attack: {check}"
    );
    assert!(
        check.contains(f01_sha),
        "B f01.bin poisoned after A pmem attack: {check}"
    );
    println!("### STEP-4-OK sandbox B unaffected by A's direct pmem0 writes");

    let region_sha_after = sha256_file(&template_region)?;
    assert_eq!(
        region_sha_before, region_sha_after,
        "template region.raw was modified by guest A"
    );
    println!("### STEP-5-OK template region.raw sha256 unchanged");

    let sb_c = create_sandbox(env, 600).await?;
    let check = exec_must(env, &sb_c, "cat /etc/marker; sha256sum /data/f00.bin").await?;
    assert!(
        check.contains("cow-isolation-v1"),
        "fresh sandbox C marker corrupted"
    );
    assert!(check.contains(f00_sha), "fresh sandbox C f00.bin corrupted");
    println!("### STEP-6-OK freshly created sandbox C from the same template is clean");

    // ---- 7. teardown with zero STOP_DEV timeouts -----------------------------
    let t0 = std::time::Instant::now();
    for id in [&sb_a, &sb_b, &sb_c] {
        delete_sandbox(env, id).await?;
    }
    println!(
        "### STEP-7-OK all sandboxes destroyed in {:.1}s",
        t0.elapsed().as_secs_f64()
    );

    let log = fs::read_to_string(&env.serve_log)?;
    assert!(
        !log.contains("deleting ublk device") || !log.contains("timed out"),
        "ublk delete timed out during teardown"
    );
    Ok(())
}

#[tokio::test(flavor = "multi_thread")]
#[ignore = "requires root, KVM and the build artifacts (make artifacts); run under sudo with --ignored"]
async fn cow_isolation_product_path() {
    let mut env = Env::start().await.expect("start asdax serve");
    let result = async {
        let work = env.work.clone();
        let digests = make_rootfs(&work)?;
        env.build_template(&work.join("rootfs")).await?;
        run_checks(&env, &digests).await
    }
    .await;
    env.cleanup().await;
    if let Err(error) = result {
        panic!("cow-isolation self-test failed: {error:#}");
    }
    println!("### DAXFS-COW-ISOLATION-SELFTEST-OK");
}
