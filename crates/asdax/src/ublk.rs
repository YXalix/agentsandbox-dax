//! Host ublk devices and the server's shared loop-device pool.

use std::collections::HashMap;
use std::ffi::OsStr;
use std::path::{Path, PathBuf};
use std::sync::Arc;
use std::time::Duration;

use anyhow::{Context, Result, bail};
use tokio::process::{Child, Command};
use tokio::sync::Mutex;
use tokio::time::sleep;

use crate::config::Config;
use crate::util;

const UBLK_COMMAND_TIMEOUT: Duration = Duration::from_secs(15);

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

#[derive(Clone, Debug, PartialEq, Eq, Hash)]
struct PoolKey {
    backing: PathBuf,
    direct_io: bool,
}

struct PoolEntry {
    device: Device,
    users: usize,
}

impl PoolEntry {
    fn new(device: Device) -> Self {
        Self { device, users: 0 }
    }

    fn acquire(&mut self) -> u32 {
        self.users += 1;
        self.device.id
    }

    fn release(&mut self) -> bool {
        assert!(self.users > 0);
        self.users -= 1;
        self.users == 0
    }
}

#[derive(Default)]
pub struct DevicePool {
    entries: Mutex<HashMap<PoolKey, PoolEntry>>,
}

pub struct SharedDevice {
    pool: Arc<DevicePool>,
    key: PoolKey,
    pub id: u32,
}

impl SharedDevice {
    pub fn path(&self) -> PathBuf {
        device_path(self.id)
    }

    pub async fn remove(self, cfg: &Config) -> Result<()> {
        self.pool.release(cfg, &self.key).await
    }
}

impl DevicePool {
    pub async fn acquire_loop(
        self: &Arc<Self>,
        cfg: &Config,
        backing: &Path,
    ) -> Result<SharedDevice> {
        self.acquire(cfg, backing, true).await
    }

    pub async fn acquire_loop_buffered(
        self: &Arc<Self>,
        cfg: &Config,
        backing: &Path,
    ) -> Result<SharedDevice> {
        self.acquire(cfg, backing, false).await
    }

    async fn acquire(
        self: &Arc<Self>,
        cfg: &Config,
        backing: &Path,
        direct_io: bool,
    ) -> Result<SharedDevice> {
        let key = PoolKey {
            backing: backing.canonicalize()?,
            direct_io,
        };
        let mut entries = self.entries.lock().await;
        let id = match entries.get_mut(&key) {
            Some(entry) => entry.acquire(),
            None => {
                let device = add_loop_with_io(cfg, &key.backing, direct_io).await?;
                let mut entry = PoolEntry::new(device);
                let id = entry.acquire();
                entries.insert(key.clone(), entry);
                id
            }
        };
        Ok(SharedDevice {
            pool: Arc::clone(self),
            key,
            id,
        })
    }

    async fn release(&self, cfg: &Config, key: &PoolKey) -> Result<()> {
        let device = {
            let mut entries = self.entries.lock().await;
            let entry = entries
                .get_mut(key)
                .context("shared ublk device is not in the server pool")?;
            if entry.release() {
                entries.remove(key).map(|entry| entry.device)
            } else {
                None
            }
        };
        if let Some(device) = device {
            device.remove(cfg).await?;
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
    util::run_with_timeout(
        &cfg.ublk,
        &[
            std::ffi::OsStr::new("del"),
            std::ffi::OsStr::new("-n"),
            std::ffi::OsStr::new(&id.to_string()),
        ],
        UBLK_COMMAND_TIMEOUT,
    )
    .await
}

#[derive(Clone, Debug, PartialEq, Eq)]
pub struct LoopDeviceInfo {
    pub id: u32,
    pub backing: PathBuf,
    pub direct_io: bool,
}

pub async fn loop_devices(cfg: &Config) -> Result<Vec<LoopDeviceInfo>> {
    let output =
        util::output_with_timeout(Command::new(&cfg.ublk).arg("list"), UBLK_COMMAND_TIMEOUT)
            .await?;
    anyhow::ensure!(
        output.status.success(),
        "ublk list failed: {}",
        String::from_utf8_lossy(&output.stderr).trim()
    );
    parse_loop_devices(&String::from_utf8_lossy(&output.stdout))
}

fn parse_loop_devices(output: &str) -> Result<Vec<LoopDeviceInfo>> {
    let mut devices = Vec::new();
    let mut id = None;
    for line in output.lines() {
        if line.starts_with("dev id ") {
            id = Some(parse_device_id(line)?);
        } else if let Some(target) = line.trim().strip_prefix("target ")
            && let Some(id) = id.take()
        {
            let target: serde_json::Value = serde_json::from_str(target)
                .with_context(|| format!("parse ublk loop target for device {id}"))?;
            let Some(backing) = target.get("backing_file").and_then(|value| value.as_str()) else {
                continue;
            };
            devices.push(LoopDeviceInfo {
                id,
                backing: PathBuf::from(backing),
                direct_io: target.get("direct_io").and_then(|value| value.as_u64()) == Some(1),
            });
        }
    }
    Ok(devices)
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
    use std::path::PathBuf;

    use super::{Device, LoopDeviceInfo, PoolEntry, parse_device_id, parse_loop_devices};

    #[test]
    fn parses_loop_add_output() {
        assert_eq!(parse_device_id("dev id 42: nr_hw_queues 1\n").unwrap(), 42);
        assert!(parse_device_id("ublk failed").is_err());
    }

    #[test]
    fn shared_entry_deletes_only_after_the_last_release() {
        let device = Device {
            id: u32::MAX,
            child: None,
            program: PathBuf::from("ublk"),
        };
        let mut entry = PoolEntry::new(device);
        assert_eq!(entry.acquire(), u32::MAX);
        assert_eq!(entry.acquire(), u32::MAX);
        assert!(!entry.release());
        assert!(entry.release());
    }

    #[test]
    fn parses_loop_list_targets() {
        let output = r#"dev id 3: nr_hw_queues 1 queue_depth 128
	target {"backing_file":"/state/base/rootfs.ext4","dev_size":1024,"direct_io":1,"name":"loop","type":0}
dev id 7: nr_hw_queues 1 queue_depth 128
	target {"backing_file":"/state/base/memory.raw","dev_size":4096,"direct_io":0,"name":"loop","type":0}
"#;
        assert_eq!(
            parse_loop_devices(output).unwrap(),
            vec![
                LoopDeviceInfo {
                    id: 3,
                    backing: PathBuf::from("/state/base/rootfs.ext4"),
                    direct_io: true,
                },
                LoopDeviceInfo {
                    id: 7,
                    backing: PathBuf::from("/state/base/memory.raw"),
                    direct_io: false,
                },
            ]
        );
    }
}
