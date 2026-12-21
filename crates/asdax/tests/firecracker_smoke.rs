//! Product-path self-test for the Firecracker VMM backend (`--vmm firecracker`).
//!
//! Drives the real `asdax serve` binary over its HTTP API:
//!   1. builds Firecracker templates in all three rootfs modes (`ublk`,
//!      `pmem --upper-pmem`, `daxfs --backing-pmem`);
//!   2. restores two sandboxes per template and checks `exec` and `push`/`pull`
//!      through the vsock-UDS agent relay;
//!   3. checks each guest's `eth0` holds only its own sandbox `/30` address
//!      (matching the host TAP), not the template VM's baked-in `ip=`;
//!   4. checks two `pmem` sandboxes map the same `rootfs.erofs` inode and the
//!      same `MAP_PRIVATE` memory loop;
//!   5. checks `template delete` refuses a template in use by a Firecracker
//!      sandbox (found via `/proc/<pid>/fd`, since Firecracker takes device
//!      paths over its API socket), and teardown leaves no TAP or ublk device.
//!
//! Run with:
//!   sudo -E cargo test -p agentsandbox-dax --test firecracker_smoke -- --ignored --nocapture
//! Prerequisites: root, `/dev/kvm`, and `make firecracker kernel initramfs
//! ublk-daemon mkdaxfs erofs`.

mod common;
use common::*;

use std::fs;
use std::io::Read as _;
use std::os::unix::fs::PermissionsExt;
use std::path::{Path, PathBuf};
use std::process::Stdio;

use anyhow::{Context, bail};
use bytes::Bytes;
use hyper::Method;
use sha2::{Digest, Sha256};

fn make_rootfs(work: &Path) -> anyhow::Result<PathBuf> {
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
    fs::write(rootfs.join("etc/passwd"), "root:x:0:0:root:/root:/bin/sh\n")?;
    fs::write(rootfs.join("etc/marker"), "fc-smoke-v1\n")?;
    let mut blob = vec![0u8; 2 * 1024 * 1024];
    fs::File::open("/dev/urandom")?.read_exact(&mut blob)?;
    fs::write(rootfs.join("data/blob.bin"), blob)?;
    Ok(rootfs)
}

async fn sandbox(env: &Env, args: &[&str]) -> anyhow::Result<std::process::Output> {
    Ok(env
        .asdax()
        .args([
            "--api-url",
            &format!("http://127.0.0.1:{}", env.api_port),
            "sandbox",
        ])
        .args(args)
        .stdin(Stdio::null())
        .stdout(Stdio::piped())
        .stderr(Stdio::piped())
        .output()
        .await?)
}

async fn exec_stdout(env: &Env, id: &str, script: &str) -> anyhow::Result<String> {
    let out = sandbox(env, &["exec", id, "--", "sh", "-c", script]).await?;
    if !out.status.success() {
        bail!(
            "exec {script:?} in {id} failed ({}): {}",
            out.status,
            String::from_utf8_lossy(&out.stderr)
        );
    }
    Ok(String::from_utf8_lossy(&out.stdout).into_owned())
}

fn firecracker_pid(env: &Env, id: &str) -> anyhow::Result<i32> {
    let pid: i32 = fs::read_to_string(env.sandbox_dir(id).join("firecracker.pid"))?
        .trim()
        .parse()?;
    Ok(pid)
}

fn host_tap_cidr(env: &Env, id: &str) -> anyhow::Result<String> {
    let tap = fs::read_to_string(env.sandbox_dir(id).join("tap"))?;
    let tap = tap.trim();
    let out = std::process::Command::new("ip")
        .args(["-o", "-4", "addr", "show", "dev", tap])
        .output()?;
    let text = String::from_utf8_lossy(&out.stdout);
    text.split_whitespace()
        .nth(3)
        .map(str::to_string)
        .with_context(|| format!("no IPv4 address on {tap}: {text}"))
}

async fn check_mode(env: &Env, rootfs: &str, name: &str, mode_args: &[&str]) -> anyhow::Result<()> {
    let mut build = vec![
        "template",
        "build",
        "--name",
        name,
        "--vmm",
        "firecracker",
        "--rootfs",
        rootfs,
        "--memory",
        "512M",
        "--smp",
        "2",
        "--disk",
        "1G",
        "--accel",
        "kvm",
        "--force",
    ];
    build.extend_from_slice(mode_args);
    env.run_asdax(&build).await?;
    let snapshot = env.template_dir(name).join("snapshot.vmstate");
    let memory = env.template_dir(name).join("memory.raw");
    anyhow::ensure!(
        snapshot.is_file() && memory.is_file(),
        "template snapshot files"
    );

    let a = create_sandbox(env, name, 120).await?;
    let b = create_sandbox(env, name, 120).await?;

    // Each guest must hold only its own /30, matching the host TAP's subnet.
    for id in [&a, &b] {
        let cidr = host_tap_cidr(env, id)?;
        let (host_ip, prefix) = cidr.split_once('/').context("host TAP CIDR")?;
        anyhow::ensure!(prefix == "30", "expected a /30 TAP link, got {cidr}");
        let mut octets: Vec<u8> = host_ip.split('.').map(|p| p.parse().unwrap()).collect();
        octets[3] += 1;
        let expected = format!(
            "{}/{}",
            octets
                .iter()
                .map(u8::to_string)
                .collect::<Vec<_>>()
                .join("."),
            prefix
        );
        let guest_addrs = exec_stdout(env, id, "ip -4 -o addr show dev eth0").await?;
        anyhow::ensure!(
            guest_addrs.contains(&format!("inet {expected}"))
                && guest_addrs.matches("inet ").count() == 1,
            "guest {id} eth0 has {guest_addrs:?}, wanted only {expected}"
        );
    }

    // Agent relay over Firecracker's vsock UDS: PING, exec, push/pull.
    let (status, body) = raw_request(
        env.api_port,
        None,
        Method::POST,
        &format!("/sandboxes/{a}/agent"),
        b"PING\n".to_vec(),
        vec![(
            hyper::header::HeaderName::from_static("content-type"),
            "application/octet-stream".to_string(),
        )],
    )
    .await?;
    anyhow::ensure!(
        status.is_success() && body == Bytes::from_static(b"PONG 2\n"),
        "PING through firecracker vsock relay: {status} {body:?}"
    );
    let marker = exec_stdout(env, &a, "cat /etc/marker").await?;
    anyhow::ensure!(marker == "fc-smoke-v1\n", "unexpected marker {marker:?}");

    let blob = fs::read(format!("{rootfs}/data/blob.bin"))?;
    let source = env.work.join(format!("{name}-push.bin"));
    fs::write(&source, &blob)?;
    let api = format!("http://127.0.0.1:{}", env.api_port);
    env.run_asdax(&[
        "--api-url",
        &api,
        "sandbox",
        "push",
        &a,
        source.to_str().unwrap(),
        "/tmp/blob.bin",
    ])
    .await?;
    let dest = env.work.join(format!("{name}-pull.bin"));
    env.run_asdax(&[
        "--api-url",
        &api,
        "sandbox",
        "pull",
        &a,
        "/tmp/blob.bin",
        dest.to_str().unwrap(),
    ])
    .await?;
    anyhow::ensure!(
        format!("{:x}", Sha256::digest(fs::read(&dest)?)) == format!("{:x}", Sha256::digest(&blob)),
        "push/pull round-trip changed the blob"
    );

    // Write isolation between the two sandboxes.
    exec_stdout(env, &a, "echo A > /tmp/who").await?;
    exec_stdout(env, &b, "echo B > /tmp/who").await?;
    anyhow::ensure!(exec_stdout(env, &a, "cat /tmp/who").await? == "A\n");
    anyhow::ensure!(exec_stdout(env, &b, "cat /tmp/who").await? == "B\n");

    if mode_args.contains(&"pmem") {
        let maps_a = fs::read_to_string(format!("/proc/{}/maps", firecracker_pid(env, &a)?))?;
        let maps_b = fs::read_to_string(format!("/proc/{}/maps", firecracker_pid(env, &b)?))?;
        let lower = format!("{}/rootfs.erofs", env.template_dir(name).display());
        anyhow::ensure!(
            maps_a.contains(&lower) && maps_b.contains(&lower),
            "both firecracker processes must map the shared erofs lower"
        );
        let loops_a: Vec<&str> = maps_a
            .lines()
            .filter(|line| line.contains("r--s") && line.contains(&lower))
            .collect();
        let loops_b: Vec<&str> = maps_b
            .lines()
            .filter(|line| line.contains("r--s") && line.contains(&lower))
            .collect();
        let inode_of = |line: &str| line.split_whitespace().nth(4).unwrap_or("").to_string();
        anyhow::ensure!(
            !loops_a.is_empty()
                && loops_a
                    .iter()
                    .any(|la| loops_b.iter().any(|lb| inode_of(la) == inode_of(lb))),
            "sandboxes do not share the lower image's inode"
        );
        let mem_loop = |maps: &str| {
            maps.lines()
                .find(|line| line.contains("rw-p") && line.contains("/dev/ublkb"))
                .and_then(|line| line.split_whitespace().nth(4).map(str::to_string))
        };
        let mem_a = mem_loop(&maps_a).context("sandbox A memory loop mapping")?;
        let mem_b = mem_loop(&maps_b).context("sandbox B memory loop mapping")?;
        anyhow::ensure!(
            mem_a == mem_b,
            "sandboxes use different memory loops: {mem_a} vs {mem_b}"
        );
    }

    // Deleting a template while a Firecracker sandbox uses it must be refused.
    let out = env
        .asdax()
        .args(["template", "delete", name])
        .output()
        .await?;
    anyhow::ensure!(
        !out.status.success(),
        "template delete unexpectedly succeeded while sandboxes {a} and {b} are running"
    );

    for id in [&a, &b] {
        let tap = fs::read_to_string(env.sandbox_dir(id).join("tap"))?;
        delete_sandbox(env, id).await?;
        let tap_exists = std::process::Command::new("ip")
            .args(["link", "show", "dev", tap.trim()])
            .stdout(Stdio::null())
            .stderr(Stdio::null())
            .status()?
            .success();
        anyhow::ensure!(!tap_exists, "TAP {} survived sandbox deletion", tap.trim());
    }
    env.run_asdax(&["template", "delete", name]).await?;
    println!("### STEP-OK firecracker {name} ({})", mode_args.join(" "));
    Ok(())
}

#[tokio::test(flavor = "multi_thread")]
#[ignore = "requires root, KVM and the build artifacts (make artifacts); run under sudo with --ignored"]
async fn firecracker_product_path() {
    let fc = repo_root().join("build/bin/firecracker");
    if !fc.is_file() {
        eprintln!("### SKIP: missing {}", fc.display());
        eprintln!("### HINT: make firecracker");
        std::process::exit(97);
    }
    if unsafe { libc::geteuid() } != 0 || !Path::new("/dev/kvm").exists() {
        eprintln!("### SKIP: firecracker product test needs root and /dev/kvm");
        eprintln!("### HINT: run under sudo on a KVM host");
        std::process::exit(97);
    }

    let mut env = Env::start().await.expect("start asdax serve");
    let result = async {
        let rootfs = make_rootfs(&env.work)?;
        let rootfs = rootfs.display().to_string();
        check_mode(&env, &rootfs, "fc-smoke-ublk", &["--mode", "ublk"]).await?;
        check_mode(
            &env,
            &rootfs,
            "fc-smoke-pmem",
            &["--mode", "pmem", "--lower", "erofs", "--upper-pmem"],
        )
        .await?;
        check_mode(
            &env,
            &rootfs,
            "fc-smoke-daxfs",
            &["--mode", "daxfs", "--backing-pmem"],
        )
        .await?;
        Ok::<_, anyhow::Error>(())
    }
    .await;
    env.cleanup().await;
    if let Err(error) = result {
        panic!("firecracker self-test failed: {error:#}");
    }
    println!("### FIRECRACKER-SELFTEST-OK");
}
