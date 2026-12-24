//! Product-path check that two `pmem` sandboxes share one copy of the EROFS
//! lower in the host page cache: proves it via PFN intersection in both QEMU
//! processes' pagemaps (or Rss vs single-copy residency when PFNs are hidden),
//! and checks the `asdax.json` VMA-role metadata contract.

use std::collections::BTreeSet;
use std::fs;
use std::path::{Path, PathBuf};

use anyhow::bail;
use hyper::Method;

mod common;
use common::*;

const TEMPLATE: &str = "selftest-pmem-share";

fn make_rootfs(work: &Path) -> anyhow::Result<PathBuf> {
    let target = work.join("rootfs");
    let status = std::process::Command::new(repo_root().join("scripts/mk-testroot.sh"))
        .arg(&target)
        .status()?;
    if !status.success() {
        bail!("mk-testroot.sh failed with {status}");
    }
    fs::create_dir_all(target.join("data"))?;
    let mut urandom = fs::File::open("/dev/urandom")?;
    for (name, mib) in [("f1.bin", 32), ("f2.bin", 32), ("f3.bin", 16)] {
        let mut out = fs::File::create(target.join("data").join(name))?;
        std::io::copy(&mut std::io::Read::take(&mut urandom, mib << 20), &mut out)?;
    }
    Ok(target)
}

fn ranges_for(pid: u32, needle: &str) -> Vec<(u64, u64)> {
    let Ok(maps) = fs::read_to_string(format!("/proc/{pid}/maps")) else {
        return Vec::new();
    };
    maps.lines()
        .filter_map(|line| {
            let fields: Vec<&str> = line.split_whitespace().collect();
            let path = fields.get(5).copied().unwrap_or("");
            if !path.contains(needle) {
                return None;
            }
            let (a, b) = fields[0].split_once('-')?;
            Some((
                u64::from_str_radix(a, 16).ok()?,
                u64::from_str_radix(b, 16).ok()?,
            ))
        })
        .collect()
}

fn pfns(pid: u32, needle: &str) -> BTreeSet<u64> {
    let mut found = BTreeSet::new();
    let page = 4096u64;
    let Ok(mut pm) = fs::File::open(format!("/proc/{pid}/pagemap")) else {
        return found;
    };
    for (a, b) in ranges_for(pid, needle) {
        use std::io::{Read, Seek, SeekFrom};
        if pm.seek(SeekFrom::Start(a / page * 8)).is_err() {
            continue;
        }
        let mut buf = vec![0u8; ((b - a) / page * 8) as usize];
        if pm.read_exact(&mut buf).is_err() {
            continue;
        }
        for chunk in buf.chunks_exact(8) {
            let v = u64::from_le_bytes(chunk.try_into().unwrap());
            let pfn = v & ((1u64 << 55) - 1);
            if (v >> 63) & 1 == 1 && pfn != 0 {
                found.insert(pfn);
            }
        }
    }
    found
}

fn rss_kb(pid: u32, needle: &str) -> u64 {
    let wanted: BTreeSet<(u64, u64)> = ranges_for(pid, needle).into_iter().collect();
    let Ok(text) = fs::read_to_string(format!("/proc/{pid}/smaps")) else {
        return 0;
    };
    let mut inside = false;
    let mut total = 0;
    for line in text.lines() {
        if line.starts_with("Rss:") && inside {
            total += line
                .split_whitespace()
                .nth(1)
                .and_then(|v| v.parse::<u64>().ok())
                .unwrap_or(0);
        } else if let Some((range, _)) = line.split_once(' ') {
            if let Some((a, b)) = range.split_once('-') {
                inside = matches!(
                    (u64::from_str_radix(a, 16), u64::from_str_radix(b, 16)),
                    (Ok(a), Ok(b)) if wanted.contains(&(a, b))
                );
            }
        }
    }
    total
}

fn resident_bytes(path: &Path) -> u64 {
    unsafe {
        let len = fs::metadata(path).map(|m| m.len()).unwrap_or(0) as usize;
        if len == 0 {
            return 0;
        }
        let addr = libc::mmap(
            std::ptr::null_mut(),
            len,
            libc::PROT_READ,
            libc::MAP_PRIVATE,
            std::fs::File::open(path).unwrap().into_raw_fd(),
            0,
        );
        if addr == libc::MAP_FAILED {
            return 0;
        }
        let pages = len.div_ceil(4096);
        let mut vec = vec![0u8; pages];
        let ok = libc::mincore(addr, pages * 4096, vec.as_mut_ptr());
        libc::munmap(addr, len);
        if ok != 0 {
            return 0;
        }
        vec.into_iter().filter(|b| b & 1 != 0).count() as u64 * 4096
    }
}

use std::os::unix::io::IntoRawFd;

async fn exec_ok(env: &Env, id: &str, script: &str) -> anyhow::Result<String> {
    let out = sandbox_cli(env, &["exec", id, "--", "sh", "-c", script], b"").await?;
    if !out.status.success() {
        bail!(
            "sandbox exec failed ({:?}): {}",
            out.status.code(),
            String::from_utf8_lossy(&out.stderr)
        );
    }
    Ok(String::from_utf8_lossy(&out.stdout).into_owned())
}

#[tokio::test(flavor = "multi_thread")]
#[ignore = "requires root, KVM and the build artifacts (make artifacts); run under sudo with --ignored"]
async fn pmem_share_product_path() {
    require_file(&repo_root().join("build/bin/mkfs.erofs"), "make erofs");
    let mut env = Env::start().await.expect("start asdax serve");
    let result = run(&mut env).await;
    env.cleanup().await;
    if let Err(error) = result {
        panic!("pmem-share self-test failed: {error:#}");
    }
}

async fn run(env: &mut Env) -> anyhow::Result<()> {
    let rootfs = make_rootfs(&env.work)?;
    let rootfs_s = rootfs.display().to_string();
    let accel = if cfg!(target_arch = "x86_64") || Path::new("/dev/kvm").exists() {
        "kvm"
    } else {
        "tcg"
    };
    env.run_asdax(&[
        "template", "build", "--name", TEMPLATE, "--mode", "pmem", "--lower", "erofs", "--rootfs",
        &rootfs_s, "--memory", "512M", "--smp", "2", "--accel", accel, "--force",
    ])
    .await?;

    let a = create_sandbox(env, TEMPLATE, 300).await?;
    let b = create_sandbox(env, TEMPLATE, 300).await?;
    let script = "cat /data/f1.bin /data/f2.bin /data/f3.bin /bin/busybox > /dev/null; md5sum /data/f1.bin /data/f2.bin /data/f3.bin";
    let md5_a = exec_ok(env, &a, script).await?;
    let md5_b = exec_ok(env, &b, script).await?;
    if md5_a != md5_b {
        bail!("guest md5 mismatch:\n{md5_a}\n{md5_b}");
    }

    let pa: u32 = fs::read_to_string(env.sandbox_dir(&a).join("qemu.pid"))?
        .trim()
        .parse()?;
    let pb: u32 = fs::read_to_string(env.sandbox_dir(&b).join("qemu.pid"))?
        .trim()
        .parse()?;

    // asdax.json contract: world-readable, correct pid and shared lower role.
    let meta_a: serde_json::Value =
        serde_json::from_str(&fs::read_to_string(env.sandbox_dir(&a).join("asdax.json"))?)?;
    if meta_a["pid"].as_u64() != Some(u64::from(pa)) {
        bail!("asdax.json pid {} != qemu.pid {pa}", meta_a["pid"]);
    }
    let shared: Vec<&str> = meta_a["shared_file"]
        .as_array()
        .map(|arr| arr.iter().filter_map(|v| v.as_str()).collect())
        .unwrap_or_default();
    if !shared.iter().any(|p| p.ends_with("rootfs.erofs")) {
        bail!("asdax.json shared_file missing rootfs.erofs: {shared:?}");
    }

    let lower = env.template_dir(TEMPLATE).join("rootfs.erofs");
    let lower_name = lower.file_name().unwrap().to_str().unwrap();
    let fa = pfns(pa, lower_name);
    let fb = pfns(pb, lower_name);
    if !fa.is_empty() && !fb.is_empty() {
        let overlap = fa.intersection(&fb).count();
        println!(
            "### pmem-share: pagemap PFNs {} / {}, shared {overlap} pages",
            fa.len(),
            fb.len()
        );
        if overlap < 1024 {
            bail!("expected >=1024 shared PFNs behind rootfs.erofs, got {overlap}");
        }
    } else {
        let (ra, rb) = (rss_kb(pa, lower_name), rss_kb(pb, lower_name));
        let held = resident_bytes(&lower) / 1024;
        println!("### pmem-share: PFNs hidden; Rss {ra}/{rb} kB over {held} kB resident");
        if ra < 16 * 1024 || rb < 16 * 1024 || ra + rb <= held * 3 / 2 {
            bail!(
                "two QEMUs do not appear to share resident pages (Rss {ra}/{rb}, resident {held} kB)"
            );
        }
    }

    delete_sandbox(env, &a).await?;
    delete_sandbox(env, &b).await?;
    let (st, _) = raw_request(
        env.api_port,
        None,
        Method::GET,
        "/v2/sandboxes",
        Vec::new(),
        Vec::new(),
    )
    .await?;
    if !st.is_success() {
        bail!("list sandboxes after delete: {st}");
    }
    println!("### PMEM-SHARE-SELFTEST-OK");
    Ok(())
}
