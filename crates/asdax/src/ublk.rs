//! Host ublk devices and the server's shared loop-device pool.

use std::collections::HashMap;
use std::ffi::OsStr;
use std::path::{Path, PathBuf};
use std::sync::Arc;
use std::time::Duration;

use anyhow::{Context, Result, bail};
use asdax_ublk::UblkDaemonClient;
use tokio::process::{Child, Command};
use tokio::sync::Mutex;
use tokio::time::{Instant, sleep, timeout};

use crate::config::Config;
use crate::util;

const UBLK_COMMAND_TIMEOUT: Duration = Duration::from_secs(15);
const DAEMON_START_TIMEOUT: Duration = Duration::from_secs(10);
const DAEMON_STOP_TIMEOUT: Duration = Duration::from_secs(10);
/// Waiting for a daemon from another build to stop its devices and unlink the
/// socket; longer than a normal shutdown because stop_all_devices runs.
const DAEMON_RESTART_TIMEOUT: Duration = Duration::from_secs(30);
const DAEMON_RETRY_INTERVAL: Duration = Duration::from_millis(50);

pub use asdax_ublk::LoopDeviceInfo;

pub struct Daemon {
    child: Option<Child>,
    client: UblkDaemonClient,
}

impl Daemon {
    pub async fn start(cfg: &Config) -> Result<Self> {
        std::fs::create_dir_all(&cfg.state_dir)?;
        let client = client(cfg);
        if client.ping().await.is_ok() {
            match running_daemon_exe(cfg) {
                // Same build serving our socket: keep it (template builds and
                // serves share one daemon by design).
                Some(exe) if exe == current_daemon_exe(cfg)? => {
                    return Ok(Self {
                        child: None,
                        client,
                    });
                }
                Some(exe) => {
                    // A daemon left over from an older build answers on our
                    // socket; restart it so protocol and device handling
                    // match this binary instead of failing in confusing ways.
                    tracing::info!(
                        exe = %exe.display(),
                        wanted = %cfg.ublk_daemon.display(),
                        "restarting ublk daemon from a different build"
                    );
                    stop_running_daemon(&client, cfg).await?;
                }
                // Pid unknown (daemon started by hand): reuse it as before.
                None => {
                    return Ok(Self {
                        child: None,
                        client,
                    });
                }
            }
        }

        let socket = cfg.ublk_daemon_socket();
        let _ = std::fs::remove_file(&socket);
        let log = cfg.state_dir.join("ublk-daemon.log");
        let mut command = Command::new(&cfg.ublk_daemon);
        command.arg("--socket-path").arg(&socket);
        let mut child = util::spawn_without_pdeathsig(command, &log)?;
        let deadline = Instant::now() + DAEMON_START_TIMEOUT;
        loop {
            if client.ping().await.is_ok() {
                return Ok(Self {
                    child: Some(child),
                    client,
                });
            }
            if let Some(status) = child.try_wait()? {
                bail!("ublk daemon exited with {status}; see {}", log.display());
            }
            if Instant::now() >= deadline {
                let _ = child.kill().await;
                bail!("ublk daemon did not become ready; see {}", log.display());
            }
            sleep(DAEMON_RETRY_INTERVAL).await;
        }
    }

    pub async fn shutdown(mut self) {
        let Some(child) = self.child.as_mut() else {
            return;
        };
        let _ = self.client.shutdown().await;
        if !util::wait_exit(child, DAEMON_STOP_TIMEOUT).await {
            let _ = child.kill().await;
        }
    }
}

/// The executable of the process recorded in `ublk-daemon.pid`, if it is alive.
fn running_daemon_exe(cfg: &Config) -> Option<PathBuf> {
    let pid = std::fs::read_to_string(cfg.state_dir.join("ublk-daemon.pid")).ok()?;
    std::fs::read_link(format!("/proc/{}/exe", pid.trim())).ok()
}

fn current_daemon_exe(cfg: &Config) -> Result<PathBuf> {
    cfg.ublk_daemon
        .canonicalize()
        .with_context(|| format!("canonicalize {}", cfg.ublk_daemon.display()))
}

/// Ask the running daemon to exit and wait until it unlinked its socket, so a
/// new daemon can bind the path without the old one deleting the socket under
/// it on its way out.
async fn stop_running_daemon(client: &UblkDaemonClient, cfg: &Config) -> Result<()> {
    client.shutdown().await?;
    let deadline = Instant::now() + DAEMON_RESTART_TIMEOUT;
    while cfg.ublk_daemon_socket().exists() && client.ping().await.is_ok() {
        if Instant::now() >= deadline {
            bail!("old ublk daemon did not exit after a shutdown request");
        }
        sleep(DAEMON_RETRY_INTERVAL).await;
    }
    Ok(())
}

fn client(cfg: &Config) -> UblkDaemonClient {
    UblkDaemonClient::new(cfg.ublk_daemon_socket())
}

pub struct Device {
    pub id: u32,
}

impl Device {
    pub fn path(&self) -> PathBuf {
        device_path(self.id)
    }

    pub async fn remove(self, cfg: &Config) -> Result<()> {
        delete(cfg, self.id).await
    }
}

#[derive(Clone, Debug, PartialEq, Eq, Hash)]
struct PoolKey {
    backing: PathBuf,
    direct_io: bool,
    read_only: bool,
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
    pub async fn acquire_loop_buffered(
        self: &Arc<Self>,
        cfg: &Config,
        backing: &Path,
    ) -> Result<SharedDevice> {
        self.acquire(cfg, backing, false, true).await
    }

    /// Read-only direct-I/O loop (daxfs split backing): guest reads bypass
    /// the host page cache, matching the split-image smoke setup.
    pub async fn acquire_loop_direct(
        self: &Arc<Self>,
        cfg: &Config,
        backing: &Path,
    ) -> Result<SharedDevice> {
        self.acquire(cfg, backing, true, true).await
    }

    async fn acquire(
        self: &Arc<Self>,
        cfg: &Config,
        backing: &Path,
        direct_io: bool,
        read_only: bool,
    ) -> Result<SharedDevice> {
        let key = PoolKey {
            backing: backing.canonicalize()?,
            direct_io,
            read_only,
        };
        let mut entries = self.entries.lock().await;
        let id = match entries.get_mut(&key) {
            Some(entry) => entry.acquire(),
            None => {
                let device = add_loop_with_io(cfg, &key.backing, direct_io, read_only).await?;
                record_pool_device(cfg, &device, &key)?;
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
            let id = device.id;
            device.remove(cfg).await?;
            // Only drop the on-disk record once the device is really gone, so
            // a failed delete is retried by cleanup_stale instead of leaking.
            let _ = std::fs::remove_file(pool_record(cfg, id));
        }
        Ok(())
    }
}

/// On-disk record of a shared pool device: a server that dies before the last
/// release leaves these files behind, and `cleanup_stale` deletes the devices
/// they name.  Content is informational (key the device was built from).
fn record_pool_device(cfg: &Config, device: &Device, key: &PoolKey) -> Result<()> {
    let path = pool_record(cfg, device.id);
    if let Some(parent) = path.parent() {
        std::fs::create_dir_all(parent)?;
    }
    std::fs::write(
        path,
        format!(
            "{} direct_io={} read_only={}\n",
            key.backing.display(),
            key.direct_io,
            key.read_only
        ),
    )?;
    Ok(())
}

fn pool_record(cfg: &Config, id: u32) -> PathBuf {
    cfg.state_dir.join("ublk-pool").join(id.to_string())
}

pub fn device_path(id: u32) -> PathBuf {
    PathBuf::from(format!("/dev/ublkb{id}"))
}

async fn add_loop_with_io(
    cfg: &Config,
    backing: &Path,
    direct_io: bool,
    read_only: bool,
) -> Result<Device> {
    let (id, _) = client(cfg)
        .create_loop(backing, direct_io, read_only)
        .await?;
    wait_device(id).await?;
    Ok(Device { id })
}

pub async fn create_upper(cfg: &Config, dir: &Path, size: u64) -> Result<(PathBuf, Device)> {
    let backing = dir.join("upper.ext4");
    std::fs::File::create(&backing)?.set_len(size)?;
    make_ext4(&backing, None).await?;
    let device = add_loop_with_io(cfg, &backing, true, false).await?;
    std::fs::write(dir.join("upper-ublk.id"), format!("{}\n", device.id))?;
    Ok((device.path(), device))
}

/// Read-only direct-I/O loop over an existing image: the daxfs split backing
/// the guest reads through /dev/vda.
pub async fn create_readonly_loop(cfg: &Config, backing: &Path) -> Result<Device> {
    add_loop_with_io(cfg, backing, true, true).await
}

/// A sandbox's single-layer rootfs: a COW ublk device over the shared
/// template image.  The daemon opens the origin read-only, so guest writes
/// only ever land in the per-sandbox sparse cow file, which is sized like the
/// origin (its ext4 already reserves the writable `--disk` space).
pub async fn create_rootfs_cow(cfg: &Config, dir: &Path, origin: &Path) -> Result<Device> {
    let size = std::fs::metadata(origin)
        .with_context(|| format!("stat rootfs origin {}", origin.display()))?
        .len();
    let cow = dir.join("rootfs-cow.raw");
    std::fs::File::create(&cow)?.set_len(size)?;
    add_cow_with_id(cfg, dir, origin, &cow, "rootfs-ublk.id").await
}

/// A per-VM ext4 upper mapped as a writable virtio-pmem device instead of a
/// virtio-blk disk: the guest mounts it with `dax=always`, so overlay writes
/// land directly in the file's host pages.  The size is padded up to
/// [`crate::template::PMEM_ALIGN`] like the pmem lower so the guest can use
/// shared FS-DAX vmemmap metadata for both devices.
pub async fn create_pmem_upper(dir: &Path, size: u64) -> Result<PathBuf> {
    let rounded = size.div_ceil(crate::template::PMEM_ALIGN) * crate::template::PMEM_ALIGN;
    let backing = dir.join("upper-pmem.ext4");
    std::fs::File::create(&backing)?.set_len(rounded)?;
    make_ext4(&backing, None).await?;
    Ok(backing)
}

pub async fn make_rootfs(backing: &Path, rootfs: &Path, extra: u64) -> Result<()> {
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
    // `extra` is writable space baked into the filesystem itself: the
    // single-layer ublk root has no separate upper disk, so its `--disk`
    // capacity lives in the ext4 free space.
    let image_size = used
        .saturating_add(used / 5)
        .saturating_add(128 << 20)
        .saturating_add(extra);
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

/// Per-sandbox daxfs region on a COW ublk device over the template's
/// pristine region.raw.  The daemon opens the template read-only, so both
/// guest overlay writes and pcache fills stay private to this sandbox even
/// if the guest writes directly to the pmem device, bypassing daxfs.
pub async fn create_region_cow(cfg: &Config, dir: &Path, origin: &Path) -> Result<Device> {
    let size = std::fs::metadata(origin)
        .with_context(|| format!("stat region origin {}", origin.display()))?
        .len();
    let cow = dir.join("region-cow.raw");
    std::fs::File::create(&cow)?.set_len(size)?;
    add_cow_with_id(cfg, dir, origin, &cow, "region-ublk.id").await
}

pub async fn add_cow(cfg: &Config, dir: &Path, origin: &Path, cow: &Path) -> Result<Device> {
    add_cow_with_id(cfg, dir, origin, cow, "memory-ublk.id").await
}

async fn add_cow_with_id(
    cfg: &Config,
    dir: &Path,
    origin: &Path,
    cow: &Path,
    id_name: &str,
) -> Result<Device> {
    let (id, _) = client(cfg).create_cow(origin, cow).await?;
    wait_device(id).await?;
    std::fs::write(dir.join(id_name), format!("{id}\n"))?;
    Ok(Device { id })
}

pub async fn delete(cfg: &Config, id: u32) -> Result<()> {
    if !Path::new(&format!("/sys/block/ublkb{id}")).exists() {
        return Ok(());
    }
    timeout(UBLK_COMMAND_TIMEOUT, client(cfg).delete(id))
        .await
        .map_err(|_| anyhow::anyhow!("deleting ublk device {id} timed out"))?
}

pub async fn loop_devices(cfg: &Config) -> Result<Vec<LoopDeviceInfo>> {
    timeout(UBLK_COMMAND_TIMEOUT, client(cfg).list())
        .await
        .map_err(|_| anyhow::anyhow!("listing ublk devices timed out"))?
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

#[cfg(test)]
mod tests {
    use super::{Device, PoolEntry};

    #[test]
    fn shared_entry_deletes_only_after_the_last_release() {
        let device = Device { id: u32::MAX };
        let mut entry = PoolEntry::new(device);
        assert_eq!(entry.acquire(), u32::MAX);
        assert_eq!(entry.acquire(), u32::MAX);
        assert!(!entry.release());
        assert!(entry.release());
    }
}
