//! Sandbox life cycle: restore the template snapshot onto a private overlay,
//! then destroy.

use std::collections::{BTreeMap, BTreeSet, HashMap};
use std::path::{Path, PathBuf};
use std::sync::{Arc, Mutex};
use std::time::Duration;

use std::convert::Infallible;

use anyhow::{Context, Result, anyhow, bail};
use bytes::Bytes;
use http_body_util::{BodyExt, Full};
use hyper::http::{Request, Uri};
use serde_json::Value;
use time::OffsetDateTime;
use time::format_description::well_known::Rfc3339;
use tokio::sync::Mutex as AsyncMutex;
use tokio::time::{Instant, sleep, timeout};
use tracing::{debug, error, info};
use uuid::Uuid;

use crate::Config;
use crate::overlay;
use crate::proxy::{self, HttpClient};
use crate::qemu::{Mode, Root, Vm, VmOptions, diagnose, remove_stale_runtime_dir};
use crate::template::{self, TemplateMeta};
use crate::ublk;
use crate::util;

/// envd shipped in the guest initramfs (tools-image/mkinitramfs.sh).
pub const ENVD_VERSION: &str = "0.6.1";
const CREATE_TIMEOUT: Duration = Duration::from_secs(180);

/// Anything addressed by an id that is not known.
#[derive(Debug)]
pub struct NotFound(pub String);

impl std::fmt::Display for NotFound {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        f.write_str(&self.0)
    }
}

impl std::error::Error for NotFound {}

/// What the E2B API reports about a sandbox.
#[derive(Clone)]
pub struct SandboxInfo {
    pub id: String,
    pub template: String,
    pub client_id: String,
    pub metadata: serde_json::Map<String, Value>,
    pub started_at: OffsetDateTime,
    pub end_at: OffsetDateTime,
    pub cpu_count: u32,
    pub memory_mb: u32,
    pub disk_size_mb: u64,
}

struct Sandbox {
    info: SandboxInfo,
    /// Host port forwarded to the guest's envd.
    port: u16,
    vm: Vm,
    /// Host mount of the sandbox's daxfs root filesystem; `Some` only for
    /// daxfs-split sandboxes, where classified-pure SDK commands run here.
    workspace: Option<PathBuf>,
}

pub struct NewSandbox<'a> {
    pub template: &'a str,
    pub timeout: Duration,
    pub metadata: serde_json::Map<String, Value>,
    pub env_vars: BTreeMap<String, String>,
}

pub struct App {
    pub cfg: Config,
    pub http: HttpClient,
    sandboxes: AsyncMutex<HashMap<String, Sandbox>>,
    device_pool: Arc<ublk::DevicePool>,
    /// Offset of the next port to try, and the ports in use.
    ports: Mutex<(u16, BTreeSet<u16>)>,
}

impl App {
    pub fn new(cfg: Config) -> Self {
        Self {
            cfg,
            http: proxy::client(),
            sandboxes: AsyncMutex::new(HashMap::new()),
            device_pool: Arc::new(ublk::DevicePool::default()),
            ports: Mutex::new((0, BTreeSet::new())),
        }
    }

    /// Host port of a sandbox's envd, for the proxy.
    pub async fn port(&self, id: &str) -> Option<u16> {
        self.sandboxes
            .lock()
            .await
            .get(id)
            .map(|sandbox| sandbox.port)
    }

    /// Host mount of the sandbox's workspace, for host execution of
    /// classified-pure SDK commands.  `None` for sandbox kinds whose
    /// root filesystem the host does not mount.
    pub async fn workspace(&self, id: &str) -> Option<PathBuf> {
        self.sandboxes
            .lock()
            .await
            .get(id)
            .and_then(|sandbox| sandbox.workspace.clone())
    }

    pub async fn list(&self) -> Vec<SandboxInfo> {
        self.sandboxes
            .lock()
            .await
            .values()
            .map(|sandbox| sandbox.info.clone())
            .collect()
    }

    pub async fn get(&self, id: &str) -> Option<SandboxInfo> {
        self.sandboxes
            .lock()
            .await
            .get(id)
            .map(|sandbox| sandbox.info.clone())
    }

    /// Restore a sandbox of `req.template` and wait until its envd answers.
    pub async fn create(&self, req: NewSandbox<'_>) -> Result<SandboxInfo> {
        let meta = template::load(&self.cfg, req.template)
            .map_err(|error| NotFound(format!("{error:#}")))?;
        let id = Uuid::new_v4().to_string();
        let port = self.alloc_port()?;
        let dir = self.cfg.sandbox(&id);
        let started = Instant::now();
        info!("sandbox {id} ({}) creating", meta.name);
        let mut envs = meta.image.env.clone();
        envs.extend(req.env_vars);
        let vm = timeout(CREATE_TIMEOUT, self.start(&meta, port, &dir, &envs))
            .await
            .map_err(|_| {
                anyhow!(
                    "sandbox creation timed out after {}s",
                    CREATE_TIMEOUT.as_secs()
                )
            })
            .and_then(|result| result);
        let (vm, workspace) = match vm {
            Ok(started) => started,
            Err(error) => {
                error!(
                    "sandbox {id} failed to start: {error:#}\n{}",
                    diagnose(&dir)
                );
                let _ = overlay::umount(&dir.join("mnt"));
                teardown(&self.cfg, &dir).await;
                self.release_port(port);
                // The wording lets the benchmark clean up after a failed create.
                return Err(anyhow!(
                    "sandbox {id} operation WaitReady failed: {error:#}"
                ));
            }
        };

        let now = OffsetDateTime::now_utc();
        let info = SandboxInfo {
            id: id.clone(),
            template: meta.name.clone(),
            client_id: String::new(),
            metadata: req.metadata,
            started_at: now,
            end_at: now.saturating_add(time::Duration::try_from(req.timeout)?),
            cpu_count: meta.smp,
            memory_mb: meta.memory_mib,
            disk_size_mb: meta.disk >> 20,
        };
        info!(
            "sandbox {} ({}) ready on port {port} in {:.2}s",
            info.id,
            info.template,
            started.elapsed().as_secs_f64()
        );
        self.sandboxes.lock().await.insert(
            id,
            Sandbox {
                info: info.clone(),
                port,
                vm,
                workspace,
            },
        );
        Ok(info)
    }

    /// Destroy a sandbox.  Its writes go with it.
    pub async fn kill(&self, id: &str) -> Result<()> {
        let Some(sandbox) = self.sandboxes.lock().await.remove(id) else {
            info!("sandbox {id} is already absent");
            return Ok(());
        };
        self.release_port(sandbox.port);
        let cfg = self.cfg.clone();
        let dir = self.cfg.sandbox(id);
        let workspace = sandbox.workspace.clone();
        tokio::spawn(async move {
            // Unmount the host workspace first: host daxfs pins and flushes
            // the ublk backing devices on umount, and STOP_DEV blocks while
            // the block devices are still mounted.
            if let Some(mnt) = &workspace {
                let _ = overlay::umount(mnt);
            }
            sandbox.vm.shutdown(&cfg).await;
            teardown(&cfg, &dir).await;
        })
        .await
        .context("sandbox cleanup task failed")?;
        Ok(())
    }

    /// Destroy every live sandbox; the signal-triggered graceful shutdown
    /// uses this so an interrupted test cannot leave QEMU, host daxfs
    /// workspaces or ublk devices behind.
    pub async fn kill_all(&self) {
        let ids: Vec<String> = self.sandboxes.lock().await.keys().cloned().collect();
        for id in ids {
            info!("sandbox {id} destroyed by service shutdown");
            if let Err(error) = self.kill(&id).await {
                error!("killing sandbox {id} during shutdown: {error:#}");
            }
        }
    }

    pub async fn set_timeout(&self, id: &str, duration: Duration) -> Result<()> {
        let mut sandboxes = self.sandboxes.lock().await;
        let sandbox = sandboxes
            .get_mut(id)
            .ok_or_else(|| NotFound(format!("sandbox {id} not found")))?;
        sandbox.info.end_at =
            OffsetDateTime::now_utc().saturating_add(time::Duration::try_from(duration)?);
        Ok(())
    }

    /// Kill sandboxes whose timeout has passed.
    pub async fn reap(self: Arc<Self>) {
        loop {
            sleep(Duration::from_secs(1)).await;
            let now = OffsetDateTime::now_utc();
            let expired: Vec<String> = self
                .sandboxes
                .lock()
                .await
                .values()
                .filter(|sandbox| sandbox.info.end_at <= now)
                .map(|sandbox| sandbox.info.id.clone())
                .collect();
            for id in expired {
                info!("sandbox {id} timed out");
                if let Err(error) = self.kill(&id).await {
                    error!("killing timed-out sandbox {id}: {error:#}");
                }
            }
        }
    }

    /// Boot the VM, load the snapshot and wait until envd is ready to be used.
    /// Returns the VM and, for daxfs sandboxes, the host workspace mount.
    async fn start(
        &self,
        meta: &TemplateMeta,
        port: u16,
        dir: &Path,
        envs: &BTreeMap<String, String>,
    ) -> Result<(Vm, Option<PathBuf>)> {
        std::fs::create_dir_all(dir)?;
        anyhow::ensure!(
            meta.backing.is_file(),
            "template '{}' uses the legacy rootfs layout; rebuild it with ext4",
            meta.name
        );
        let mut devices = Vec::new();
        let mut shared_devices = Vec::new();
        let prepared = async {
            let root = match meta.mode {
                Mode::Ublk => {
                    // Single-layer rootfs: one per-sandbox COW ublk device
                    // over the shared template image; the guest mounts it
                    // read-write directly, with no upper disk or overlayfs.
                    let device = ublk::create_rootfs_cow(&self.cfg, dir, &meta.backing).await?;
                    let path = device.path();
                    devices.push(device);
                    Root::Ublk { device: path }
                }
                // The shared lower is the template's image file; every
                // sandbox QEMU maps it read-only through its pmem backend.
                Mode::Pmem => {
                    anyhow::ensure!(
                        meta.backing_size > 0,
                        "pmem template '{}' does not record a backing size; rebuild it",
                        meta.name
                    );
                    let upper = if meta.upper_pmem {
                        // The upper is the sandbox's own ext4 file, mapped
                        // writable as its second pmem device.
                        ublk::create_pmem_upper(dir, meta.disk).await?
                    } else {
                        let (upper, device) = ublk::create_upper(&self.cfg, dir, meta.disk).await?;
                        devices.push(device);
                        upper
                    };
                    Root::Pmem {
                        lower: meta.backing.clone(),
                        upper,
                    }
                }
                Mode::Daxfs => {
                    let backing = meta.daxfs_backing.as_ref().ok_or_else(|| {
                        anyhow::anyhow!(
                            "daxfs template '{}' does not record a backing file; rebuild it",
                            meta.name
                        )
                    })?;
                    if meta.backing_pmem {
                        // Per-sandbox COW ublk region (template origin opened
                        // read-only by the daemon) + shared read-only base
                        // data loop.  Direct guest writes to pmem0 only touch
                        // this sandbox's COW file, never other sandboxes or
                        // the template.
                        let region_dev =
                            ublk::create_region_cow(&self.cfg, dir, &meta.backing).await?;
                        let region = region_dev.path();
                        devices.push(region_dev);

                        let backing_dev = self
                            .device_pool
                            .acquire_loop_direct(&self.cfg, backing)
                            .await?;
                        let backing = backing_dev.path();
                        shared_devices.push(backing_dev);

                        Root::Daxfs { region, backing }
                    } else {
                        // Legacy layout: private copy of the whole region
                        // (overlay + pcache) plus a shared read-only loop on
                        // /dev/vda.
                        let region = dir.join("region.raw");
                        std::fs::copy(&meta.backing, &region).with_context(|| {
                            format!("copy template region {}", meta.backing.display())
                        })?;
                        let device = self
                            .device_pool
                            .acquire_loop_direct(&self.cfg, backing)
                            .await?;
                        let path = device.path();
                        shared_devices.push(device);
                        Root::Daxfs {
                            region,
                            backing: path,
                        }
                    }
                }
                _ => {
                    let lower = self.cfg.template(&meta.name).join("lower");
                    anyhow::ensure!(
                        overlay::is_mounted(&lower),
                        "template ext4 lower {} is not mounted; rebuild the template",
                        lower.display()
                    );
                    let (upper, device) = ublk::create_upper(&self.cfg, dir, meta.disk).await?;
                    devices.push(device);
                    Root::VirtioFs {
                        shared: lower,
                        upper,
                    }
                }
            };
            let memory_path = if meta.mode.uses_private_memory() {
                let memory = self
                    .device_pool
                    .acquire_loop_buffered(
                        &self.cfg,
                        &self.cfg.template(&meta.name).join(template::MEMORY),
                    )
                    .await?;
                let path = memory.path();
                shared_devices.push(memory);
                path
            } else {
                let origin = self.cfg.template(&meta.name).join(template::MEMORY);
                let cow = dir.join("memory-cow.raw");
                std::fs::File::create(&cow)?.set_len(u64::from(meta.memory_mib) << 20)?;
                let memory = ublk::add_cow(&self.cfg, dir, &origin, &cow).await?;
                let path = memory.path();
                devices.push(memory);
                path
            };
            Ok::<_, anyhow::Error>((root, memory_path))
        }
        .await;
        let (root, memory) = match prepared {
            Ok(prepared) => prepared,
            Err(error) => {
                for device in devices {
                    let _ = device.remove(&self.cfg).await;
                }
                for device in shared_devices {
                    let _ = device.remove(&self.cfg).await;
                }
                return Err(error);
            }
        };
        // daxfs: the host mounts the sandbox's root filesystem (its COW
        // region + shared backing) so classified-pure SDK commands can run
        // here instead of in the guest.
        let workspace = if let Root::Daxfs { region, backing } = &root {
            let mnt = dir.join("mnt");
            std::fs::create_dir_all(&mnt)?;
            let options = format!("path={},backing={}", region.display(), backing.display());
            mount_daxfs(&options, &mnt)
                .await
                .with_context(|| format!("mount daxfs workspace {}", mnt.display()))?;
            Some(mnt)
        } else {
            None
        };
        debug!("devices ready for {}", dir.display());
        let mut vm = match Vm::start(
            &self.cfg,
            meta,
            dir,
            VmOptions {
                port,
                root: &root,
                memory: &memory,
                devices,
                shared_devices,
                incoming: true,
            },
        )
        .await
        {
            Ok(vm) => vm,
            Err(error) => {
                if let Some(mnt) = &workspace {
                    let _ = overlay::umount(mnt);
                }
                return Err(error);
            }
        };
        debug!("VM ready for {}", dir.display());
        let ready = async {
            vm.restore(&self.cfg.template(&meta.name).join(template::SNAPSHOT))
                .await?;
            debug!("snapshot restored for {}", dir.display());
            self.wait_envd(port).await?;
            debug!("envd ready for {}", dir.display());
            self.init_envd(port, meta, envs).await
        }
        .await;
        if let Err(error) = ready {
            if let Some(mnt) = &workspace {
                let _ = overlay::umount(mnt);
            }
            vm.shutdown(&self.cfg).await;
            return Err(error);
        }
        Ok((vm, workspace))
    }

    /// Do what the E2B orchestrator does right after a sandbox is up: tell
    /// envd the environment, working directory and user of the image.  envd
    /// merges them into every process it starts.
    async fn init_envd(
        &self,
        port: u16,
        meta: &TemplateMeta,
        envs: &BTreeMap<String, String>,
    ) -> Result<()> {
        let now = OffsetDateTime::now_utc().format(&Rfc3339)?;
        let mut init = serde_json::json!({ "envVars": envs, "timestamp": now });
        for (field, value) in [
            ("defaultWorkdir", &meta.image.workdir),
            ("defaultUser", &meta.image.user),
        ] {
            if let Some(value) = value {
                init[field] = Value::from(value.as_str());
            }
        }
        let request = Request::post(format!("http://127.0.0.1:{port}/init"))
            .header("content-type", "application/json")
            .body(
                Full::new(Bytes::from(serde_json::to_vec(&init)?))
                    .map_err(|never: Infallible| match never {})
                    .boxed_unsync(),
            )?;
        let response = self.http.request(request).await?;
        let status = response.status();
        bail_unless_success(status, "envd /init")?;
        Ok(())
    }

    async fn wait_envd(&self, port: u16) -> Result<()> {
        let url: Uri = format!("http://127.0.0.1:{port}/health").parse()?;
        let deadline = Instant::now() + Duration::from_secs(120);
        loop {
            // envd answers /health with 204.
            if let Ok(Ok(response)) =
                timeout(Duration::from_secs(2), self.http.get(url.clone())).await
                && response.status().is_success()
            {
                return Ok(());
            }
            if Instant::now() > deadline {
                bail!("envd did not answer on port {port}");
            }
            sleep(Duration::from_millis(50)).await;
        }
    }

    fn alloc_port(&self) -> Result<u16> {
        let (lo, hi) = self.cfg.ports;
        let span = hi - lo + 1;
        let mut ports = self.ports.lock().unwrap();
        for _ in 0..span {
            let port = lo + ports.0;
            ports.0 = (ports.0 + 1) % span;
            if !ports.1.contains(&port) && std::net::TcpListener::bind(("127.0.0.1", port)).is_ok()
            {
                ports.1.insert(port);
                return Ok(port);
            }
        }
        bail!("no free host port in {lo}-{hi}")
    }

    fn release_port(&self, port: u16) {
        self.ports.lock().unwrap().1.remove(&port);
    }
}

async fn teardown(cfg: &Config, dir: &Path) {
    delete_stale_devices(cfg, dir).await;
    if let Err(error) = std::fs::remove_dir_all(dir) {
        error!("removing {}: {error}", dir.display());
    }
}

/// Host-side mount of a sandbox's daxfs split image.  Requires the
/// out-of-tree daxfs host module (`dev/host-daxfs-module.sh load`); the guest
/// and the host then see one coherent root filesystem (open-to-open, via
/// d_revalidate).
async fn mount_daxfs(options: &str, mnt: &Path) -> Result<()> {
    util::run(
        Path::new("mount"),
        &[
            std::ffi::OsStr::new("-t"),
            std::ffi::OsStr::new("daxfs"),
            std::ffi::OsStr::new("-o"),
            std::ffi::OsStr::new(options),
            std::ffi::OsStr::new("none"),
            mnt.as_os_str(),
        ],
    )
    .await
}

async fn delete_stale_devices(cfg: &Config, dir: &Path) {
    for name in [
        "memory-ublk.id",
        "rootfs-ublk.id",
        "upper-ublk.id",
        "region-ublk.id",
    ] {
        let Ok(id) = std::fs::read_to_string(dir.join(name)) else {
            continue;
        };
        if let Ok(id) = id.trim().parse::<u32>() {
            info!("deleting stale ublk device {id} for {}", dir.display());
            if let Err(error) = ublk::delete(cfg, id).await {
                error!("deleting stale ublk device {id}: {error:#}");
            }
        }
    }
}

/// Kill VMs left behind by a previous asdax and drop their directories.
pub async fn cleanup_stale(cfg: &Config) -> Result<()> {
    let root = cfg.sandboxes();
    let entries = match std::fs::read_dir(&root) {
        Ok(entries) => entries
            .flatten()
            .map(|entry| entry.path())
            .collect::<Vec<_>>(),
        Err(error) if error.kind() == std::io::ErrorKind::NotFound => Vec::new(),
        Err(error) => return Err(error).with_context(|| format!("read {}", root.display())),
    };
    if !entries.is_empty() {
        info!("cleaning up {} stale sandbox directories", entries.len());
    }
    for dir in &entries {
        for name in ["qemu.pid", "vfsd.pid"] {
            if let Ok(pid) = std::fs::read_to_string(dir.join(name)) {
                kill_stale(pid.trim(), dir);
            }
        }
    }
    std::thread::sleep(Duration::from_millis(200));
    for dir in entries {
        remove_stale_runtime_dir(cfg, &dir);
        // Unmount the host workspace before deleting ublk devices: STOP_DEV
        // blocks while the block devices are still mounted.
        let _ = overlay::umount(&dir.join("mnt"));
        let _ = overlay::umount(&dir.join("merged"));
        delete_stale_devices(cfg, &dir).await;
        let _ = std::fs::remove_dir_all(dir);
    }
    delete_stale_pool_devices(cfg).await;
    Ok(())
}

/// Delete shared pool loop devices a killed server never released; their ids
/// sit in `state/ublk-pool/` until the last pool release removes the record.
async fn delete_stale_pool_devices(cfg: &Config) {
    let dir = cfg.state_dir.join("ublk-pool");
    let Ok(entries) = std::fs::read_dir(&dir) else {
        return;
    };
    for entry in entries.flatten() {
        let Some(id) = entry
            .file_name()
            .to_str()
            .and_then(|name| name.parse::<u32>().ok())
        else {
            continue;
        };
        info!("deleting stale shared ublk device {id}");
        // Keep the record when the delete fails so a later cleanup_stale run
        // retries; the record is the only on-disk trace of this device.
        if ublk::delete(cfg, id).await.is_ok() {
            let _ = std::fs::remove_file(entry.path());
        } else {
            error!("deleting stale shared ublk device {id}: delete failed; record kept");
        }
    }
}

/// SIGKILL `pid` only if it is still a helper that was started for `dir`.
fn kill_stale(pid: &str, dir: &Path) {
    let Ok(pid) = pid.parse::<libc::pid_t>() else {
        return;
    };
    let Ok(cmdline) = std::fs::read(format!("/proc/{pid}/cmdline")) else {
        return;
    };
    let wanted = dir.as_os_str().as_encoded_bytes();
    if cmdline.windows(wanted.len()).any(|window| window == wanted) {
        // SAFETY: kill(2) with a plain signal number.
        unsafe {
            libc::kill(pid, libc::SIGKILL);
        }
    }
}

fn bail_unless_success(status: hyper::StatusCode, what: &str) -> Result<()> {
    if !status.is_success() {
        bail!("{what} answered {status}");
    }
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;

    #[tokio::test]
    async fn stale_cleanup_does_not_scan_ublk_devices() {
        let root = std::env::temp_dir().join(format!("asdax-cleanup-test-{}", Uuid::new_v4()));
        let stale = root.join("sandboxes/stale");
        std::fs::create_dir_all(&stale).unwrap();
        std::fs::create_dir(root.join("templates")).unwrap();
        let mut cfg = crate::config::test_config(root.to_str().unwrap());
        cfg.ublk_daemon = root.join("ublk-daemon-must-not-run");

        cleanup_stale(&cfg).await.unwrap();

        assert!(!stale.exists());
        std::fs::remove_dir_all(root).unwrap();
    }

    #[tokio::test]
    async fn stale_cleanup_removes_shared_pool_records() {
        let root = std::env::temp_dir().join(format!("asdax-pool-test-{}", Uuid::new_v4()));
        let pool = root.join("ublk-pool");
        std::fs::create_dir_all(&pool).unwrap();
        // Ids that do not exist in sysfs: delete must short-circuit without
        // contacting the daemon (whose path here must not run).
        std::fs::write(pool.join("999999"), "/backing.img direct_io=true read_only=true\n")
            .unwrap();
        std::fs::create_dir_all(root.join("templates")).unwrap();
        let mut cfg = crate::config::test_config(root.to_str().unwrap());
        cfg.ublk_daemon = root.join("ublk-daemon-must-not-run");

        cleanup_stale(&cfg).await.unwrap();

        assert!(std::fs::read_dir(&pool).unwrap().next().is_none());
        std::fs::remove_dir_all(root).unwrap();
    }
}
