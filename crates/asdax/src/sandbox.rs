//! Sandbox life cycle: restore the template snapshot onto a private overlay,
//! then destroy.

use std::collections::{BTreeMap, BTreeSet, HashMap};
use std::path::Path;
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
use crate::template::{self, TemplateMeta};
use crate::ublk;
use crate::util;
use crate::vmm::{AgentTransport, Mode, Root, Vm, VmOptions, diagnose, remove_stale_runtime_dir};

/// envd shipped in the guest initramfs (guest/initramfs/mkinitramfs.sh).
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
    agent_transport: AgentTransport,
    vm: Vm,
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

    /// How to reach the guest agent of a sandbox.
    pub async fn agent_transport(&self, id: &str) -> Option<AgentTransport> {
        self.sandboxes
            .lock()
            .await
            .get(id)
            .map(|sandbox| sandbox.agent_transport.clone())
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
        let vm = match vm {
            Ok(started) => started,
            Err(error) => {
                error!(
                    "sandbox {id} failed to start: {error:#}\n{}",
                    diagnose(&dir)
                );
                teardown(&self.cfg, &dir).await;
                self.release_port(port);
                let logs = self.cfg.sandbox_logs().join(&id);
                let where_logs = if logs.is_dir() {
                    format!(" (logs: {})", logs.display())
                } else {
                    String::new()
                };
                // The wording lets the benchmark clean up after a failed create.
                return Err(anyhow!(
                    "sandbox {id} operation WaitReady failed: {error:#}{where_logs}"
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
                agent_transport: vm.agent_transport(),
                vm,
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
        tokio::spawn(async move {
            sandbox.vm.shutdown(&cfg).await;
            teardown(&cfg, &dir).await;
        })
        .await
        .context("sandbox cleanup task failed")?;
        Ok(())
    }

    /// Destroy every live sandbox; the signal-triggered graceful shutdown
    /// uses this so an interrupted test cannot leave QEMU or ublk devices
    /// behind.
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
    /// Returns the VM.
    async fn start(
        &self,
        meta: &TemplateMeta,
        port: u16,
        dir: &Path,
        envs: &BTreeMap<String, String>,
    ) -> Result<Vm> {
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
            };
            // Every sandbox maps the template RAM through its own private
            // buffered loop device from the shared pool.
            let memory = self
                .device_pool
                .acquire_loop_buffered(
                    &self.cfg,
                    &self.cfg.template(&meta.name).join(template::MEMORY),
                )
                .await?;
            let memory_path = memory.path();
            shared_devices.push(memory);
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
            vm.shutdown(&self.cfg).await;
            return Err(error);
        }
        write_runtime_meta(dir, &vm, &root, &memory, meta.upper_pmem)?;
        Ok(vm)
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

/// Delete the TAP device a killed Firecracker sandbox left behind.
async fn remove_stale_tap(dir: &Path) {
    let Ok(name) = std::fs::read_to_string(dir.join("tap")) else {
        return;
    };
    let name = name.trim();
    if name.starts_with("asdax-")
        && name.len() <= 15
        && name.bytes().all(|b| b.is_ascii_alphanumeric() || b == b'-')
    {
        let _ = util::run(
            Path::new("ip"),
            &[
                std::ffi::OsStr::new("link"),
                std::ffi::OsStr::new("del"),
                std::ffi::OsStr::new(name),
            ],
        )
        .await;
    }
}

const DEFAULT_SANDBOX_LOG_KEEP: usize = 200;

fn sandbox_log_keep() -> usize {
    std::env::var("ASDAX_SANDBOX_LOG_KEEP")
        .ok()
        .and_then(|value| value.parse().ok())
        .unwrap_or(DEFAULT_SANDBOX_LOG_KEEP)
}

async fn teardown(cfg: &Config, dir: &Path) {
    delete_stale_devices(cfg, dir).await;
    let keep = sandbox_log_keep();
    if let Some(logs) = archive_logs(cfg, dir, keep) {
        info!("sandbox logs kept in {}", logs.display());
    }
    if let Err(error) = std::fs::remove_dir_all(dir) {
        error!("removing {}: {error}", dir.display());
    }
    prune_sandbox_logs(cfg, keep);
}

/// Move a dead sandbox's small diagnostic logs out of its state directory
/// into `state/sandbox-logs/<id>/` so they survive `remove_dir_all`.
fn archive_logs(cfg: &Config, dir: &Path, keep: usize) -> Option<std::path::PathBuf> {
    if keep == 0 {
        return None;
    }
    let dest = cfg.sandbox_logs().join(dir.file_name()?);
    let mut moved = 0usize;
    for name in ["console.log", "qemu.log", "firecracker.log"] {
        let src = dir.join(name);
        if !src.is_file() {
            continue;
        }
        if let Err(error) =
            std::fs::create_dir_all(&dest).and_then(|()| std::fs::rename(&src, dest.join(name)))
        {
            error!("archiving {}: {error}", src.display());
            continue;
        }
        moved += 1;
    }
    if moved == 0 {
        let _ = std::fs::remove_dir(&dest);
        return None;
    }
    Some(dest)
}

fn prune_sandbox_logs(cfg: &Config, keep: usize) {
    let root = cfg.sandbox_logs();
    let Ok(entries) = std::fs::read_dir(&root) else {
        return;
    };
    let mut dirs: Vec<(std::time::SystemTime, std::path::PathBuf)> = entries
        .flatten()
        .filter_map(|entry| {
            let path = entry.path();
            if !entry.file_type().ok()?.is_dir() {
                return None;
            }
            let modified = entry
                .metadata()
                .and_then(|meta| meta.modified())
                .unwrap_or(std::time::SystemTime::UNIX_EPOCH);
            Some((modified, path))
        })
        .collect();
    if dirs.len() <= keep {
        return;
    }
    dirs.sort_by(|a, b| b.0.cmp(&a.0).then_with(|| a.1.cmp(&b.1)));
    for (_, path) in dirs.into_iter().skip(keep) {
        if let Err(error) = std::fs::remove_dir_all(&path) {
            error!("pruning sandbox logs {}: {error}", path.display());
        }
    }
}

/// Machine-readable view of a sandbox's VMM pid and VMA roles, so host-side
/// tools (like tracebench) never have to infer them from `ublk-pool/` records
/// or QEMU argv.  Kept world-readable because serve runs as root while
/// sampling tools usually run as the invoking user.
fn write_runtime_meta(
    dir: &Path,
    vm: &Vm,
    root: &Root,
    memory: &Path,
    upper_pmem: bool,
) -> Result<()> {
    use std::os::unix::fs::PermissionsExt;

    let mut shared_file: Vec<&Path> = Vec::new();
    let mut priv_pmem: Vec<&Path> = Vec::new();
    match root {
        Root::Ublk { .. } => {}
        Root::Pmem { lower, upper } => {
            shared_file.push(lower.as_path());
            if upper_pmem {
                priv_pmem.push(upper.as_path());
            }
        }
        Root::Daxfs { region, backing } => {
            priv_pmem.push(region.as_path());
            shared_file.push(backing.as_path());
        }
    }
    let paths = |items: &[&Path]| -> Vec<String> {
        items.iter().map(|p| p.display().to_string()).collect()
    };
    let value = serde_json::json!({
        "pid": vm.pid(),
        "ram": [memory.display().to_string()],
        "shared_file": paths(&shared_file),
        "priv_pmem": paths(&priv_pmem),
    });
    std::fs::set_permissions(dir, std::fs::Permissions::from_mode(0o755))?;
    let path = dir.join("asdax.json");
    std::fs::write(&path, serde_json::to_vec_pretty(&value)?)?;
    std::fs::set_permissions(&path, std::fs::Permissions::from_mode(0o644))?;
    Ok(())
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
        for name in ["qemu.pid", "firecracker.pid"] {
            if let Ok(pid) = std::fs::read_to_string(dir.join(name)) {
                kill_stale(pid.trim(), dir);
            }
        }
    }
    std::thread::sleep(Duration::from_millis(200));
    for dir in entries {
        remove_stale_tap(&dir).await;
        remove_stale_runtime_dir(cfg, &dir);
        // Unmount any stale mounts under this directory before deleting
        // ublk devices: STOP_DEV blocks while the backing devices are
        // still mounted.
        let _ = overlay::umount(&dir.join("mnt"));
        let _ = overlay::umount(&dir.join("merged"));
        delete_stale_devices(cfg, &dir).await;
        archive_logs(cfg, &dir, sandbox_log_keep());
        let _ = std::fs::remove_dir_all(dir);
    }
    prune_sandbox_logs(cfg, sandbox_log_keep());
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
        std::fs::write(
            pool.join("999999"),
            "/backing.img direct_io=true read_only=true\n",
        )
        .unwrap();
        std::fs::create_dir_all(root.join("templates")).unwrap();
        let mut cfg = crate::config::test_config(root.to_str().unwrap());
        cfg.ublk_daemon = root.join("ublk-daemon-must-not-run");

        cleanup_stale(&cfg).await.unwrap();

        assert!(std::fs::read_dir(&pool).unwrap().next().is_none());
        std::fs::remove_dir_all(root).unwrap();
    }

    #[tokio::test]
    async fn teardown_keeps_logs_and_drops_scratch_files() {
        let root = std::env::temp_dir().join(format!("asdax-logs-test-{}", Uuid::new_v4()));
        let cfg = crate::config::test_config(root.to_str().unwrap());
        let dir = cfg.sandbox("sb-1");
        std::fs::create_dir_all(&dir).unwrap();
        std::fs::write(dir.join("console.log"), b"console tail\n").unwrap();
        std::fs::write(dir.join("qemu.log"), b"qemu stderr\n").unwrap();
        std::fs::write(dir.join("rootfs-cow.raw"), b"scratch").unwrap();

        teardown(&cfg, &dir).await;

        assert!(!dir.exists());
        let logs = cfg.sandbox_logs().join("sb-1");
        assert_eq!(
            std::fs::read(logs.join("console.log")).unwrap(),
            b"console tail\n"
        );
        assert_eq!(
            std::fs::read(logs.join("qemu.log")).unwrap(),
            b"qemu stderr\n"
        );

        let empty = cfg.sandbox("sb-2");
        std::fs::create_dir_all(&empty).unwrap();
        teardown(&cfg, &empty).await;
        assert!(!cfg.sandbox_logs().join("sb-2").exists());
        std::fs::remove_dir_all(root).unwrap();
    }

    #[tokio::test]
    async fn stale_cleanup_keeps_logs_and_prunes_old_archives() {
        let root = std::env::temp_dir().join(format!("asdax-stale-logs-test-{}", Uuid::new_v4()));
        let cfg = crate::config::test_config(root.to_str().unwrap());
        std::fs::create_dir_all(root.join("templates")).unwrap();
        for id in ["stale-a", "stale-b"] {
            let dir = cfg.sandbox(id);
            std::fs::create_dir_all(&dir).unwrap();
            std::fs::write(dir.join("console.log"), format!("{id}\n")).unwrap();
        }

        cleanup_stale(&cfg).await.unwrap();

        assert!(
            !cfg.sandboxes().exists()
                || std::fs::read_dir(cfg.sandboxes()).unwrap().next().is_none()
        );
        assert_eq!(
            std::fs::read_to_string(cfg.sandbox_logs().join("stale-a/console.log")).unwrap(),
            "stale-a\n"
        );

        for i in 0..6 {
            let dir = cfg.sandbox(&format!("sb-{i}"));
            std::fs::create_dir_all(&dir).unwrap();
            std::fs::write(dir.join("console.log"), format!("{i}\n")).unwrap();
            archive_logs(&cfg, &dir, 6 + i);
        }
        prune_sandbox_logs(&cfg, 3);
        let remaining: Vec<_> = std::fs::read_dir(cfg.sandbox_logs())
            .unwrap()
            .flatten()
            .map(|entry| entry.file_name().to_string_lossy().into_owned())
            .collect();
        assert_eq!(remaining.len(), 3);
        for i in 3..6 {
            assert!(cfg.sandbox_logs().join(format!("sb-{i}")).exists());
        }
        std::fs::remove_dir_all(root).unwrap();
    }
}
