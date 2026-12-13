//! Host ublk devices used for template memory and sandbox disks.

use std::ffi::OsStr;
use std::path::{Path, PathBuf};
use std::time::Duration;

use anyhow::{Context, Result, bail};
use tokio::process::{Child, Command};
use tokio::time::sleep;

use crate::config::Config;
use crate::util;

pub struct Device {
    pub id: u32,
    child: Option<Child>,
    program: PathBuf,
}

impl Drop for Device {
    fn drop(&mut self) {
        if Path::new(&format!("/sys/block/ublkb{}", self.id)).exists() {
            let _ = std::process::Command::new(&self.program)
                .args(["del", "-n"])
                .arg(self.id.to_string())
                .stdin(std::process::Stdio::null())
                .stdout(std::process::Stdio::null())
                .stderr(std::process::Stdio::null())
                .spawn();
        }
    }
}

impl Device {
    pub fn path(&self) -> PathBuf {
        device_path(self.id)
    }

    /// Transfer a shared device's lifetime to the template metadata.
    pub fn into_id(self) -> u32 {
        let id = self.id;
        std::mem::forget(self);
        id
    }

    pub async fn remove(mut self, cfg: &Config) -> Result<()> {
        delete(cfg, self.id).await?;
        if let Some(child) = self.child.as_mut()
            && !util::wait_exit(child, Duration::from_secs(10)).await
        {
            let _ = child.kill().await;
        }
        Ok(())
    }
}

pub fn device_path(id: u32) -> PathBuf {
    PathBuf::from(format!("/dev/ublkb{id}"))
}

pub async fn add_loop(cfg: &Config, backing: &Path) -> Result<Device> {
    add_loop_with_io(cfg, backing, true).await
}

pub async fn add_loop_buffered(cfg: &Config, backing: &Path) -> Result<Device> {
    add_loop_with_io(cfg, backing, false).await
}

async fn add_loop_with_io(cfg: &Config, backing: &Path, direct_io: bool) -> Result<Device> {
    let mut command = Command::new(&cfg.ublk);
    command
        .arg("add")
        .arg("-t")
        .arg("loop")
        .arg("-f")
        .arg(backing);
    if !direct_io {
        command.arg("--buffered_io");
    }
    let output = command
        .output()
        .await
        .with_context(|| format!("run {} add -t loop", cfg.ublk.display()))?;
    anyhow::ensure!(
        output.status.success(),
        "ublk add -t loop {} failed: {}",
        backing.display(),
        String::from_utf8_lossy(&output.stderr).trim()
    );
    let text = String::from_utf8_lossy(&output.stdout);
    let id = parse_device_id(&text)?;
    wait_device(id).await?;
    Ok(Device {
        id,
        child: None,
        program: cfg.ublk.clone(),
    })
}

pub async fn create_upper(cfg: &Config, dir: &Path, size: u64) -> Result<(PathBuf, Device)> {
    let backing = dir.join("upper.ext4");
    std::fs::File::create(&backing)?.set_len(size)?;
    make_ext4(&backing, None).await?;
    let device = add_loop(cfg, &backing).await?;
    std::fs::write(dir.join("upper-ublk.id"), format!("{}\n", device.id))?;
    Ok((device.path(), device))
}

/// A per-VM ext4 upper mapped as a writable virtio-pmem device instead of a
/// virtio-blk disk: the guest mounts it with `dax=always`, so overlay writes
/// land directly in the file's host pages.  The size is padded up to 2 MiB
/// because the pmem backend wants a huge-page-aligned mapping, like the pmem
/// lower.
pub async fn create_pmem_upper(dir: &Path, size: u64) -> Result<PathBuf> {
    const MIB2: u64 = 2 << 20;
    let rounded = size.div_ceil(MIB2) * MIB2;
    let backing = dir.join("upper-pmem.ext4");
    std::fs::File::create(&backing)?.set_len(rounded)?;
    make_ext4(&backing, None).await?;
    Ok(backing)
}

pub async fn make_rootfs(backing: &Path, rootfs: &Path) -> Result<()> {
    let output = Command::new("du")
        .args(["-sk", "--apparent-size"])
        .arg(rootfs)
        .output()
        .await
        .context("measure rootfs with du")?;
    anyhow::ensure!(
        output.status.success(),
        "du {} failed: {}",
        rootfs.display(),
        String::from_utf8_lossy(&output.stderr).trim()
    );
    let used_kib = String::from_utf8_lossy(&output.stdout)
        .split_whitespace()
        .next()
        .context("parse du output")?
        .parse::<u64>()
        .context("parse rootfs size")?;
    let used = used_kib.saturating_mul(1024);
    let image_size = used.saturating_add(used / 5).saturating_add(128 << 20);
    std::fs::File::create(backing)?.set_len(image_size)?;
    make_ext4(backing, Some(rootfs)).await
}

pub async fn make_ext4(backing: &Path, rootfs: Option<&Path>) -> Result<()> {
    let mut args = vec![
        OsStr::new("-q"),
        OsStr::new("-F"),
        OsStr::new("-t"),
        OsStr::new("ext4"),
    ];
    if let Some(rootfs) = rootfs {
        args.extend([OsStr::new("-d"), rootfs.as_os_str()]);
    }
    args.push(backing.as_os_str());
    util::run(Path::new("mke2fs"), &args).await
}

pub async fn add_cow(cfg: &Config, dir: &Path, origin: &Path, cow: &Path) -> Result<Device> {
    let id_file = dir.join("memory-ublk.id");
    let _ = std::fs::remove_file(&id_file);
    let mut command = Command::new(&cfg.ublk_cow);
    command
        .arg("--origin")
        .arg(origin)
        .arg("--cow")
        .arg(cow)
        .arg("--id-file")
        .arg(&id_file);
    let mut child = util::spawn(command, &dir.join("memory-ublk.log"))?;
    if let Err(error) = util::wait_file(&id_file, &mut child, "ublk COW device").await {
        let _ = child.kill().await;
        return Err(error);
    }
    let id = std::fs::read_to_string(&id_file)?
        .trim()
        .parse::<u32>()
        .context("parse ublk COW device id")?;
    wait_device(id).await?;
    Ok(Device {
        id,
        child: Some(child),
        program: cfg.ublk.clone(),
    })
}

pub async fn delete(cfg: &Config, id: u32) -> Result<()> {
    if !Path::new(&format!("/sys/block/ublkb{id}")).exists() {
        return Ok(());
    }
    util::run(
        &cfg.ublk,
        &[
            std::ffi::OsStr::new("del"),
            std::ffi::OsStr::new("-n"),
            std::ffi::OsStr::new(&id.to_string()),
        ],
    )
    .await
}

async fn wait_device(id: u32) -> Result<()> {
    let path = device_path(id);
    for _ in 0..200 {
        if path.exists() {
            return Ok(());
        }
        sleep(Duration::from_millis(25)).await;
    }
    bail!("timed out waiting for {}", path.display())
}

fn parse_device_id(output: &str) -> Result<u32> {
    let first = output.lines().next().context("empty ublk add output")?;
    let id = first
        .strip_prefix("dev id ")
        .and_then(|rest| rest.split(':').next())
        .context("unrecognized ublk add output")?;
    Ok(id.parse()?)
}

#[cfg(test)]
mod tests {
    use super::parse_device_id;

    #[test]
    fn parses_loop_add_output() {
        assert_eq!(parse_device_id("dev id 42: nr_hw_queues 1\n").unwrap(), 42);
        assert!(parse_device_id("ublk failed").is_err());
    }
}
