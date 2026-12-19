//! Product-path self-test for the guest agent: the vsock device rides on
//! every VM, `pivot-init` starts the agent, the service relays requests to
//! it, and `asdax sandbox exec|pull|push` work on a restored sandbox.
//!
//! Run with:
//!   sudo -E cargo test -p agentsandbox-dax --test agent_smoke -- --ignored --nocapture
//! Prerequisites: root, guest kernel + QEMU + ublk-daemon built
//! (`make artifacts`), /dev/kvm and /dev/vhost-vsock on x86_64 hosts.

mod common;
use common::*;

use std::fs;
use std::io::Read as _;
use std::os::unix::fs::PermissionsExt;
use std::path::{Path, PathBuf};
use std::process::Stdio;
use std::time::{Duration, Instant};

use anyhow::{Context, bail};
use bytes::Bytes;
use hyper::header::HeaderName;
use hyper::{Method, StatusCode};
use sha2::{Digest, Sha256};
use tokio::io::AsyncWriteExt;

const TEMPLATE: &str = "selftest-agent";

/// A busybox rootfs whose init stays alive: enough for a template.
fn make_rootfs(work: &Path) -> anyhow::Result<PathBuf> {
    let rootfs = work.join("rootfs");
    fs::create_dir_all(rootfs.join("bin"))?;
    fs::create_dir_all(rootfs.join("etc"))?;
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
    fs::write(
        rootfs.join("etc/passwd"),
        "root:x:0:0:root:/root:/bin/sh\nuser:x:1000:1000:user:/home/user:/bin/sh\n",
    )?;
    Ok(rootfs)
}

/// `asdax sandbox <args...>` against the test's service, fed `stdin`.
async fn sandbox(env: &Env, args: &[&str], stdin: &[u8]) -> anyhow::Result<std::process::Output> {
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
    let mut child = command.spawn().context("spawn asdax")?;
    let mut pipe = child.stdin.take().context("stdin pipe")?;
    pipe.write_all(stdin).await?;
    drop(pipe);
    Ok(child.wait_with_output().await?)
}

async fn exec_check(
    env: &Env,
    args: &[&str],
    code: i32,
    stdout: &str,
    stderr: &str,
) -> anyhow::Result<()> {
    let out = sandbox(env, args, b"").await?;
    let got_out = String::from_utf8_lossy(&out.stdout);
    let got_err = String::from_utf8_lossy(&out.stderr);
    if out.status.code() != Some(code) || got_out != stdout || got_err != stderr {
        bail!(
            "asdax sandbox {} gave status {:?}, stdout {:?}, stderr {:?}; wanted {code}, {stdout:?}, {stderr:?}",
            args.join(" "),
            out.status.code(),
            got_out,
            got_err
        );
    }
    Ok(())
}

async fn run_checks(env: &mut Env) -> anyhow::Result<()> {
    let rootfs = make_rootfs(&env.work)?;
    let rootfs = rootfs.display().to_string();
    let mut build = vec![
        "template", "build", "--name", TEMPLATE, "--mode", "ublk", "--rootfs", &rootfs, "--memory",
        "512M", "--smp", "2", "--force",
    ];
    if cfg!(target_arch = "x86_64") {
        build.extend(["--accel", "kvm"]);
    }
    env.run_asdax(&build).await?;
    println!("### STEP-1-OK template built with the vsock device");

    let a = create_sandbox(env, TEMPLATE, 300).await?;
    let a = a.as_str();
    let cmdline = qemu_cmdline(env, a)?;
    let cid = cmdline
        .split("guest-cid=")
        .nth(1)
        .and_then(|rest| rest.split(',').next())
        .and_then(|cid| cid.parse::<u32>().ok())
        .with_context(|| format!("no guest-cid on the VM's command line: {cmdline}"))?;
    anyhow::ensure!(cid > 2, "guest-cid {cid}");
    anyhow::ensure!(
        cmdline.contains(&format!("hostfwd=tcp:127.0.0.1:{cid}-:")),
        "the cid should be the envd port: {cmdline}"
    );
    println!("### STEP-2-OK restored VM carries vhost-vsock with cid {cid}");

    let octets = vec![(
        HeaderName::from_static("content-type"),
        "application/octet-stream".to_string(),
    )];
    let (status, body) = raw_request(
        env.api_port,
        None,
        Method::POST,
        &format!("/sandboxes/{a}/agent"),
        b"PING\n".to_vec(),
        octets.clone(),
    )
    .await?;
    assert_eq!(
        (status, body),
        (StatusCode::OK, Bytes::from_static(b"PONG 2\n"))
    );
    let (status, _) = raw_request(
        env.api_port,
        None,
        Method::POST,
        &format!("/sandboxes/{}/agent", uuid::Uuid::new_v4()),
        b"PING\n".to_vec(),
        octets,
    )
    .await?;
    assert_eq!(status, StatusCode::NOT_FOUND);
    println!("### STEP-3-OK the service relays to the agent, 404 for an unknown sandbox");

    exec_check(
        env,
        &["exec", &a, "--", "sh", "-c", "echo o; echo e >&2; exit 42"],
        42,
        "o\n",
        "e\n",
    )
    .await?;
    // Words keep their boundaries; shell syntax needs a shell.
    exec_check(
        env,
        &[
            "exec",
            &a,
            "--env",
            "K=a b",
            "--",
            "echo",
            "$K",
            "two words",
        ],
        0,
        "$K two words\n",
        "",
    )
    .await?;
    exec_check(
        env,
        &["exec", &a, "--cwd", "/tmp", "--", "sh", "-c", "pwd"],
        0,
        "/tmp\n",
        "",
    )
    .await?;
    let out = sandbox(env, &["exec", &a, "--", "cat"], b"hello\n").await?;
    assert_eq!(out.status.code(), Some(0));
    assert_eq!(out.stdout, b"hello\n");
    let started = Instant::now();
    let out = sandbox(
        env,
        &["exec", &a, "--timeout", "1", "--", "sleep", "30"],
        b"",
    )
    .await?;
    assert_eq!(out.status.code(), Some(124), "{:?}", out.stderr);
    assert!(started.elapsed() < Duration::from_secs(10));
    println!("### STEP-4-OK exec: exit code, streams, quoting, env, cwd, stdin, timeout");

    let mut blob = vec![0u8; 1024 * 1024 + 7];
    fs::File::open("/dev/urandom")?.read_exact(&mut blob)?;
    let source = env.work.join("blob.bin");
    fs::write(&source, &blob)?;
    let api = format!("http://127.0.0.1:{}", env.api_port);
    env.run_asdax(&[
        "--api-url",
        &api,
        "sandbox",
        "push",
        a,
        source.to_str().unwrap(),
        "/tmp/blob",
    ])
    .await?;
    let out = sandbox(env, &["exec", &a, "--", "sha256sum", "/tmp/blob"], b"").await?;
    let digest = format!("{:x}", Sha256::digest(&blob));
    let printed = String::from_utf8_lossy(&out.stdout);
    assert!(printed.starts_with(&digest), "{printed}");
    sandbox(
        env,
        &["exec", &a, "--", "cp", "/tmp/blob", "/tmp/blob.copy"],
        b"",
    )
    .await?;
    let dest = env.work.join("blob.back");
    env.run_asdax(&[
        "--api-url",
        &api,
        "sandbox",
        "pull",
        a,
        "/tmp/blob.copy",
        dest.to_str().unwrap(),
    ])
    .await?;
    assert_eq!(
        fs::read(&dest)?,
        blob,
        "pull did not bring the file back intact"
    );
    println!("### STEP-5-OK push and pull carry a 1 MiB file intact");

    let b = create_sandbox(env, TEMPLATE, 300).await?;
    let b = b.as_str();
    exec_check(
        env,
        &["exec", &a, "--", "sh", "-c", "echo A > /tmp/who"],
        0,
        "",
        "",
    )
    .await?;
    exec_check(
        env,
        &["exec", &b, "--", "sh", "-c", "echo B > /tmp/who"],
        0,
        "",
        "",
    )
    .await?;
    exec_check(env, &["exec", &a, "--", "cat", "/tmp/who"], 0, "A\n", "").await?;
    exec_check(env, &["exec", &b, "--", "cat", "/tmp/who"], 0, "B\n", "").await?;
    println!("### STEP-6-OK two sandboxes answer each on its own");
    for id in [a, b] {
        delete_sandbox(env, id).await?;
    }
    Ok(())
}

#[tokio::test(flavor = "multi_thread")]
#[ignore = "requires root, KVM and the build artifacts (make artifacts); run under sudo with --ignored"]
async fn agent_product_path() {
    let mut env = Env::start().await.expect("start asdax serve");
    let result = run_checks(&mut env).await;
    env.cleanup().await;
    if let Err(error) = result {
        panic!("agent self-test failed: {error:#}");
    }
    println!("### AGENT-SELFTEST-OK");
}
