//! QEMU and virtiofsd command lines and process life cycle.

use std::os::unix::fs::{DirBuilderExt, symlink};
use std::path::{Path, PathBuf};
use std::time::Duration;

use anyhow::{Result, bail};
use serde::{Deserialize, Serialize};
use serde_json::json;
use tokio::io::AsyncWriteExt;
use tokio::net::UnixStream;
use tokio::process::{Child, Command};
use tokio::time::{Instant, sleep};
use uuid::Uuid;

use crate::config::Config;
use crate::qmp::Qmp;
use crate::template::TemplateMeta;
use crate::ublk;
use crate::util;

/// Port envd listens on inside the guest (see tools-image/pivot-init).
pub const ENVD_PORT: u16 = 49983;

/// What the guest sees as its root filesystem.
#[derive(Clone, Copy, Debug, PartialEq, Eq, Serialize, Deserialize, clap::ValueEnum)]
#[serde(rename_all = "lowercase")]
pub enum Mode {
    /// virtiofs with the DAX window: file pages are mapped from the host page cache.
    Dax,
    /// virtiofs without DAX: the guest keeps its own page cache.
    Nodax,
    /// Single-layer rootfs: one per-sandbox COW ublk device, mounted
    /// read-write directly; no upper disk, no overlayfs.
    Ublk,
    /// The shared EROFS lower in a virtio-pmem device: the guest mounts it
    /// with `dax=always`, so reads land directly on the host page cache the
    /// QEMU of every sandbox of the template maps.
    Pmem,
    /// daxfs split image as the whole root filesystem: superblock, base
    /// metadata, overlay and pcache in a writable virtio-pmem region, file
    /// data on either a read-only virtio-blk disk served by a ublk loop or
    /// (with `--backing-pmem`) a second shared read-only virtio-pmem device.
    /// The host mounts the same region + backing, so the guest root
    /// filesystem is a workspace the host can run classified-pure SDK
    /// commands against.
    Daxfs,
}

#[derive(Clone, Copy, Debug, PartialEq, Eq, Serialize, Deserialize, clap::ValueEnum)]
#[serde(rename_all = "lowercase")]
pub enum Accel {
    Tcg,
    Kvm,
}

impl Mode {
    pub fn uses_ublk(self) -> bool {
        matches!(self, Self::Ublk)
    }

    pub fn uses_private_memory(self) -> bool {
        matches!(self, Self::Ublk | Self::Pmem | Self::Daxfs)
    }

    pub fn name(self) -> &'static str {
        match self {
            Self::Dax => "dax",
            Self::Nodax => "nodax",
            Self::Ublk => "ublk",
            Self::Pmem => "pmem",
            Self::Daxfs => "daxfs",
        }
    }
}

impl Accel {
    pub fn name(self) -> &'static str {
        match self {
            Self::Tcg => "tcg",
            Self::Kvm => "kvm",
        }
    }
}

/// Guest CPU architecture: x86_64 guests run `-M pc` under KVM, aarch64
/// guests run `-M virt` (TCG or KVM).  Defaults to the host arch so the
/// native flow needs no configuration; `ASDAX_GUEST_ARCH` overrides it for
/// the aarch64 cross-TCG builds.  Stored in the template meta because the
/// sandbox VM must be started with the same machine type its snapshot was
/// taken from.
#[derive(Clone, Copy, Debug, Default, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "lowercase")]
pub enum GuestArch {
    #[default]
    Aarch64,
    X86_64,
}

impl GuestArch {
    /// The arch of this build/runtime: env override, else the host arch.
    pub fn current() -> Self {
        match std::env::var("ASDAX_GUEST_ARCH").as_deref() {
            Ok("x86_64") => Self::X86_64,
            Ok("aarch64") | Ok("arm64") | Err(_) => match std::env::consts::ARCH {
                "x86_64" => Self::X86_64,
                "aarch64" | "arm64" => Self::Aarch64,
                other => panic!("unsupported host arch for asdax: {other}"),
            },
            Ok(other) => panic!("invalid ASDAX_GUEST_ARCH={other} (want aarch64|x86_64)"),
        }
    }

    /// QEMU machine type of the guest (the snapshot binds to it).
    pub fn machine(self) -> &'static str {
        match self {
            Self::Aarch64 => "virt",
            Self::X86_64 => "pc",
        }
    }

    /// PCI slot assignment: `[net, primary root device, secondary device,
    /// daxfs backing]`.  The pc machine's PIIX3 chipset occupies slot 1 (and
    /// its default VGA slot 2 until `-nodefaults`), while arm virt keeps
    /// `0x1..` free — so x86 shifts every pinned address up by one slot.
    pub fn pci_slots(self) -> [&'static str; 4] {
        match self {
            Self::Aarch64 => ["0x1", "0x2", "0x3", "0x4"],
            Self::X86_64 => ["0x2", "0x3", "0x4", "0x5"],
        }
    }

    /// Boot console of the guest kernel (first `-serial`).
    pub fn console(self) -> &'static str {
        match self {
            Self::Aarch64 => "ttyAMA0",
            Self::X86_64 => "ttyS0",
        }
    }

    pub fn qemu_binary(self) -> &'static str {
        match self {
            Self::Aarch64 => "qemu-system-aarch64",
            Self::X86_64 => "qemu-system-x86_64",
        }
    }
}

#[derive(Clone, Debug)]
pub enum Root {
    /// Read-only ext4 share and a writable upper on /dev/vda.
    VirtioFs { shared: PathBuf, upper: PathBuf },
    /// Writable ext4 on /dev/vda, a per-sandbox COW ublk device the guest
    /// mounts as its whole root filesystem.
    Ublk { device: PathBuf },
    /// The shared read-only EROFS lower in a virtio-pmem device and a
    /// writable upper on /dev/vda.
    Pmem { lower: PathBuf, upper: PathBuf },
    /// The daxfs split root: metadata, overlay and pcache in a per-sandbox
    /// virtio-pmem region, file data on /dev/vda or a shared read-only
    /// virtio-pmem device (`--backing-pmem`).
    Daxfs { region: PathBuf, backing: PathBuf },
}

fn file_uri(path: &Path) -> String {
    format!("file:{}", path.display())
}

/// Size of the writable upper pmem device: the template's disk capacity,
/// padded to the [`crate::template::PMEM_ALIGN`] alignment
/// `ublk::create_pmem_upper` gives the backing file.  Zero when the upper
/// stays on its virtio-blk disk.
fn upper_pmem_size(meta: &TemplateMeta) -> u64 {
    const ALIGN: u64 = crate::template::PMEM_ALIGN;
    if meta.upper_pmem {
        meta.disk.div_ceil(ALIGN) * ALIGN
    } else {
        0
    }
}

struct VmPaths<'a> {
    state_dir: &'a Path,
    runtime_dir: &'a Path,
}

/// One QEMU invocation.  The template VM and every sandbox of a template must
/// be built from the same arguments apart from the paths and the hostfwd port,
/// otherwise the snapshot does not restore.
fn qemu_args(
    cfg: &Config,
    meta: &TemplateMeta,
    paths: &VmPaths<'_>,
    port: u16,
    root: &Root,
    memory: &Path,
    incoming: bool,
) -> Vec<String> {
    let private_memory = incoming && meta.mode.uses_private_memory();
    let mut args = base_args(meta, memory, private_memory);
    let mut append = format!(
        "console={} reboot=k panic=-1 aenv_gate=1 ip=dhcp",
        meta.arch.console()
    );
    extend_root_args(&mut args, &mut append, meta, paths.runtime_dir, root);
    extend_common_args(
        &mut args,
        cfg,
        meta,
        paths.state_dir,
        paths.runtime_dir,
        port,
        append,
    );
    // The pc machine puts its default VGA into slot 2, colliding with the
    // pinned rootfs device; drop every implicit device (the explicit set is
    // complete).  The arm virt machine has no such conflict, and its
    // snapshots predate the flag — keep its command line unchanged.
    if meta.arch == GuestArch::X86_64 {
        args.push("-nodefaults".into());
    }
    if incoming {
        args.extend(["-incoming".into(), "defer".into()]);
    }
    args
}

fn base_args(meta: &TemplateMeta, memory: &Path, private_memory: bool) -> Vec<String> {
    let mib = meta.memory_mib;
    let (share, readonly) = if private_memory {
        ("off", "on")
    } else {
        ("on", "off")
    };
    // The virtio-pmem devices count as memory devices: they only attach with
    // pluggable slots declared up front.
    let m = match meta.mode {
        Mode::Pmem => format!(
            "{mib}M,slots=4,maxmem={}M",
            mib + u32::try_from(meta.backing_size >> 20).unwrap_or(0)
                + u32::try_from(upper_pmem_size(meta) >> 20).unwrap_or(0)
        ),
        Mode::Daxfs => format!(
            "{mib}M,slots=4,maxmem={}M",
            mib + u32::try_from(meta.backing_size >> 20).unwrap_or(0)
                + if meta.backing_pmem {
                    u32::try_from(meta.daxfs_backing_size >> 20).unwrap_or(0)
                } else {
                    0
                }
        ),
        _ => format!("{mib}M"),
    };
    vec![
        "-M".into(),
        meta.arch.machine().into(),
        "-accel".into(),
        meta.accel.name().into(),
        "-cpu".into(),
        meta.cpu.clone(),
        "-smp".into(),
        meta.smp.to_string(),
        "-m".into(),
        m,
        "-object".into(),
        format!(
            "memory-backend-file,id=mem,size={mib}M,mem-path={},share={share},readonly={readonly},rom=off,discard-data=off",
            memory.display()
        ),
        "-machine".into(),
        "memory-backend=mem".into(),
    ]
}

fn extend_root_args(
    args: &mut Vec<String>,
    append: &mut String,
    meta: &TemplateMeta,
    runtime_dir: &Path,
    root: &Root,
) {
    let [net_slot, root_slot, upper_slot, backing_slot] = meta.arch.pci_slots();
    let _ = net_slot; // the net device is added by extend_common_args
    match root {
        Root::VirtioFs { upper, .. } => {
            append.push_str(" aenv_root=virtiofs");
            if meta.mode == Mode::Nodax {
                append.push_str(" aenv_dax=0");
            }
            args.extend([
                "-chardev".into(),
                format!(
                    "socket,id=char0,path={}",
                    runtime_dir.join("vfsd.sock").display()
                ),
                "-device".into(),
                match meta.mode {
                    Mode::Dax => format!(
                        "vhost-user-fs-pci,chardev=char0,tag=rootfs,addr={root_slot},cache-size={}",
                        meta.window
                    ),
                    _ => format!("vhost-user-fs-pci,chardev=char0,tag=rootfs,addr={root_slot}"),
                },
                "-drive".into(),
                format!(
                    "file={},if=none,id=upper,format=raw,cache=none",
                    upper.display()
                ),
                "-device".into(),
                format!("virtio-blk-pci,drive=upper,addr={upper_slot}"),
            ]);
        }
        Root::Ublk { device } => {
            append.push_str(" aenv_root=ublk");
            args.extend([
                "-drive".into(),
                format!(
                    "file={},if=none,id=root,format=raw,cache=none",
                    device.display()
                ),
                "-device".into(),
                format!("virtio-blk-pci,drive=root,addr={root_slot}"),
            ]);
        }
        Root::Pmem { lower, upper } => {
            append.push_str(" aenv_root=pmem");
            // Every sandbox QEMU maps the same template image, read-only and
            // shared: FS-DAX reads in the guest land directly on those host
            // page-cache pages, one physical copy across all sandboxes.
            args.extend([
                "-object".into(),
                format!(
                    "memory-backend-file,id=pmem,size={},mem-path={},share=on,readonly=on,discard-data=off",
                    meta.backing_size,
                    lower.display()
                ),
                "-device".into(),
                format!("virtio-pmem-pci,memdev=pmem,addr={root_slot}"),
            ]);
            if meta.upper_pmem {
                // The writable upper is the sandbox's own file mapped as a
                // second pmem device: the guest mounts it `dax=always`, so
                // overlay writes land directly in the file's host pages.
                append.push_str(" aenv_upper=pmem");
                args.extend([
                    "-object".into(),
                    format!(
                        "memory-backend-file,id=upmem,size={},mem-path={},share=on,readonly=off,discard-data=off",
                        upper_pmem_size(meta),
                        upper.display()
                    ),
                    "-device".into(),
                    format!("virtio-pmem-pci,memdev=upmem,addr={upper_slot}"),
                ]);
            } else {
                args.extend([
                    "-drive".into(),
                    format!(
                        "file={},if=none,id=upper,format=raw,cache=none",
                        upper.display()
                    ),
                    "-device".into(),
                    format!("virtio-blk-pci,drive=upper,addr={upper_slot}"),
                ]);
            }
        }
        Root::Daxfs { region, backing } => {
            append.push_str(" aenv_root=daxfs");
            // pmem0: superblock + base metadata + overlay + pcache.  With
            // --backing-pmem each sandbox maps its own COW ublk device over
            // the read-only template region: untrusted guest writes to pmem0
            // can never poison other sandboxes or the template.
            args.extend([
                "-object".into(),
                format!(
                    "memory-backend-file,id=pmem,size={},mem-path={},share=on,readonly=off,discard-data=off",
                    meta.backing_size,
                    region.display()
                ),
                "-device".into(),
                format!("virtio-pmem-pci,memdev=pmem,addr={root_slot}"),
            ]);
            if meta.backing_pmem {
                // pmem1: shared read-only base file data on a pooled direct-I/O
                // ublk loop; backing_phys= keeps base reads out of guest page
                // cache.
                append.push_str(" aenv_daxfs_backing=pmem");
                args.extend([
                    "-object".into(),
                    format!(
                        "memory-backend-file,id=daxdata,size={},mem-path={},share=on,readonly=on,discard-data=off",
                        meta.daxfs_backing_size,
                        backing.display()
                    ),
                    "-device".into(),
                    format!("virtio-pmem-pci,memdev=daxdata,addr={backing_slot}"),
                ]);
            } else {
                // The file data disk behind /dev/vda is the shared read-only
                // ublk loop over the template backing file.
                args.extend([
                    "-drive".into(),
                    format!(
                        "file={},if=none,id=backing,format=raw,cache=none,readonly=on",
                        backing.display()
                    ),
                    "-device".into(),
                    format!("virtio-blk-pci,drive=backing,addr={backing_slot}"),
                ]);
            }
        }
    }
}

fn extend_common_args(
    args: &mut Vec<String>,
    cfg: &Config,
    meta: &TemplateMeta,
    dir: &Path,
    runtime_dir: &Path,
    port: u16,
    append: String,
) {
    let net_slot = meta.arch.pci_slots()[0];
    args.extend([
        "-kernel".into(),
        cfg.kernel.display().to_string(),
        "-initrd".into(),
        cfg.initrd.display().to_string(),
        "-append".into(),
        append,
        "-netdev".into(),
        format!("user,id=n0,hostfwd=tcp:127.0.0.1:{port}-:{ENVD_PORT}"),
        "-device".into(),
        // No option ROM: the guest does not PXE boot, and it keeps asdax
        // independent of QEMU's firmware directory.
        // Pinned addresses: the snapshot names its devices by them.
        format!("virtio-net-pci,netdev=n0,addr={net_slot},romfile="),
        "-serial".into(),
        format!("file:{}", dir.join("console.log").display()),
        "-serial".into(),
        format!(
            "unix:{},server=on,wait=off",
            runtime_dir.join("gate.sock").display()
        ),
        "-qmp".into(),
        format!(
            "unix:{},server=on,wait=off",
            runtime_dir.join("qmp.sock").display()
        ),
        "-display".into(),
        "none".into(),
        "-monitor".into(),
        "none".into(),
        "-no-reboot".into(),
    ]);
}

pub struct VmOptions<'a> {
    pub port: u16,
    pub root: &'a Root,
    pub memory: &'a Path,
    pub devices: Vec<ublk::Device>,
    pub shared_devices: Vec<ublk::SharedDevice>,
    pub incoming: bool,
}

struct RuntimeDir {
    path: PathBuf,
}

impl RuntimeDir {
    fn create(cfg: &Config, state_dir: &Path) -> Result<Self> {
        let path = cfg.runtime_dir.join(Uuid::new_v4().simple().to_string());
        let mut builder = std::fs::DirBuilder::new();
        builder.recursive(true).mode(0o700);
        builder.create(&path)?;
        let runtime = Self { path };
        let link = state_dir.join("runtime");
        let _ = std::fs::remove_file(&link);
        symlink(&runtime.path, &link)?;
        Ok(runtime)
    }

    fn join(&self, name: &str) -> PathBuf {
        self.path.join(name)
    }
}

impl Drop for RuntimeDir {
    fn drop(&mut self) {
        let _ = std::fs::remove_dir_all(&self.path);
    }
}

pub fn remove_stale_runtime_dir(cfg: &Config, state_dir: &Path) {
    let Ok(path) = std::fs::read_link(state_dir.join("runtime")) else {
        return;
    };
    if path.starts_with(&cfg.runtime_dir) {
        let _ = std::fs::remove_dir_all(path);
    }
}

/// A running VM together with its virtiofsd, if any.
pub struct Vm {
    pub qemu: Child,
    pub virtiofsd: Option<Child>,
    devices: Vec<ublk::Device>,
    shared_devices: Vec<ublk::SharedDevice>,
    runtime_dir: RuntimeDir,
    qmp: Qmp,
}

impl Vm {
    /// Start the processes for one VM; `dir` holds the sockets and logs.
    pub async fn start(
        cfg: &Config,
        meta: &TemplateMeta,
        dir: &Path,
        options: VmOptions<'_>,
    ) -> Result<Self> {
        let VmOptions {
            port,
            root,
            memory,
            devices,
            shared_devices,
            incoming,
        } = options;
        std::fs::create_dir_all(dir)?;
        let runtime_dir = RuntimeDir::create(cfg, dir)?;

        let vfsd_sock = runtime_dir.join("vfsd.sock");
        let mut virtiofsd = None;
        if let Root::VirtioFs { shared, .. } = root {
            let _ = std::fs::remove_file(&vfsd_sock);
            let mut command = Command::new(&cfg.virtiofsd);
            command
                .args(["--socket-path"])
                .arg(&vfsd_sock)
                .arg("--shared-dir")
                .arg(shared);
            if meta.mode == Mode::Dax {
                command
                    .arg("--dax-window-size")
                    .arg(meta.window.to_string());
            }
            let mut child = util::spawn(command, &dir.join("vfsd.log"))?;
            if let Err(error) = util::wait_file(&vfsd_sock, &mut child, "virtiofsd socket").await {
                let _ = child.kill().await;
                remove_devices(cfg, devices, shared_devices).await;
                return Err(error);
            }
            tracing::debug!("virtiofsd socket ready at {}", vfsd_sock.display());
            virtiofsd = Some(child);
        }

        let mut command = Command::new(&cfg.qemu);
        command.args(qemu_args(
            cfg,
            meta,
            &VmPaths {
                state_dir: dir,
                runtime_dir: &runtime_dir.path,
            },
            port,
            root,
            memory,
            incoming,
        ));
        let mut qemu = match util::spawn(command, &dir.join("qemu.log")) {
            Ok(qemu) => qemu,
            Err(error) => {
                if let Some(virtiofsd) = virtiofsd.as_mut() {
                    let _ = virtiofsd.kill().await;
                }
                remove_devices(cfg, devices, shared_devices).await;
                return Err(error);
            }
        };
        let qmp_sock = runtime_dir.join("qmp.sock");
        let ready = async {
            util::wait_file(&qmp_sock, &mut qemu, "qmp socket").await?;
            Qmp::connect(&qmp_sock).await
        }
        .await;
        let qmp = match ready {
            Ok(qmp) => qmp,
            Err(error) => {
                let _ = qemu.kill().await;
                if let Some(virtiofsd) = virtiofsd.as_mut() {
                    let _ = virtiofsd.kill().await;
                }
                remove_devices(cfg, devices, shared_devices).await;
                return Err(error);
            }
        };
        tracing::debug!("QMP ready at {}", qmp_sock.display());

        Ok(Self {
            qemu,
            virtiofsd,
            devices,
            shared_devices,
            runtime_dir,
            qmp,
        })
    }

    /// Freeze the VM at the gate and write its state to `path`.
    ///
    /// The snapshot is taken before PID 1 mounts the root filesystem. Shared
    /// file-backed RAM stays in `memory.raw`; only device state enters `path`.
    pub async fn snapshot(&mut self, path: &Path) -> Result<()> {
        self.qmp.execute("stop", json!({})).await?;
        self.ignore_shared_ram().await?;
        self.qmp
            .execute("migrate", json!({ "uri": file_uri(path) }))
            .await?;
        self.wait_migration("migrate").await?;
        ensure_file(path)?;
        Ok(())
    }

    /// Load `path` into this VM, resume it and release PID 1 from the gate.
    pub async fn restore(&mut self, path: &Path) -> Result<()> {
        ensure_file(path)?;
        self.ignore_shared_ram().await?;
        self.qmp
            .execute("migrate-incoming", json!({ "uri": file_uri(path) }))
            .await?;
        self.wait_migration("migrate-incoming").await?;
        // The source was stopped, so the destination comes up paused.
        self.qmp.execute("cont", json!({})).await?;
        let mut gate = UnixStream::connect(self.runtime_dir.join("gate.sock")).await?;
        gate.write_all(b"go\n").await?;
        Ok(())
    }

    async fn ignore_shared_ram(&mut self) -> Result<()> {
        self.qmp
            .execute(
                "migrate-set-capabilities",
                json!({ "capabilities": [
                    { "capability": "x-ignore-shared", "state": true }
                ] }),
            )
            .await?;
        Ok(())
    }

    async fn wait_migration(&mut self, what: &str) -> Result<()> {
        let deadline = Instant::now() + Duration::from_secs(600);
        loop {
            let status = self.qmp.execute("query-migrate", json!({})).await?;
            match status["status"].as_str() {
                Some("completed") => return Ok(()),
                Some("failed") | Some("cancelled") => bail!("{what} failed: {status}"),
                _ => {}
            }
            if Instant::now() > deadline {
                bail!("{what} did not finish");
            }
            sleep(Duration::from_millis(50)).await;
        }
    }

    /// Terminate the VM and its virtiofsd.  Like E2B's kill this is abrupt.
    pub async fn shutdown(mut self, cfg: &Config) {
        let _ = self.qmp.execute("quit", json!({})).await;
        if !util::wait_exit(&mut self.qemu, Duration::from_secs(10)).await {
            let _ = self.qemu.kill().await;
        }
        if let Some(virtiofsd) = self.virtiofsd.as_mut() {
            let _ = virtiofsd.kill().await;
        }
        remove_devices(cfg, self.devices, self.shared_devices).await;
    }
}

async fn remove_devices(
    cfg: &Config,
    devices: Vec<ublk::Device>,
    shared_devices: Vec<ublk::SharedDevice>,
) {
    for device in devices {
        let id = device.id;
        if let Err(error) = device.remove(cfg).await {
            tracing::warn!("removing ublk device {id}: {error:#}");
        }
    }
    for device in shared_devices {
        let id = device.id;
        if let Err(error) = device.remove(cfg).await {
            tracing::warn!("releasing shared ublk device {id}: {error:#}");
        }
    }
}

fn ensure_file(path: &Path) -> Result<()> {
    if !path.is_file() {
        bail!("snapshot {} not found", path.display());
    }
    Ok(())
}

/// The last lines of a VM's logs, for error messages.
pub fn diagnose(dir: &Path) -> String {
    let mut out = String::new();
    for log in ["console.log", "qemu.log", "vfsd.log"] {
        if let Ok(text) = std::fs::read_to_string(dir.join(log)) {
            if text.is_empty() {
                continue;
            }
            let mut tail: Vec<&str> = text.lines().rev().take(15).collect();
            tail.reverse();
            out.push_str(&format!(
                "--- {log} (last lines) ---\n{}\n",
                tail.join("\n")
            ));
        }
    }
    out
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::template::ImageSettings;

    fn config() -> Config {
        crate::config::test_config("/state")
    }

    fn dax_meta() -> TemplateMeta {
        TemplateMeta {
            name: "base".into(),
            mode: Mode::Dax,
            window: 2 << 30,
            memory_mib: 128,
            smp: 2,
            accel: Accel::Tcg,
            cpu: "max".into(),
            // Pinned so the expected command lines below are valid on any
            // host arch; the x86_64 shapes get their own test.
            arch: GuestArch::Aarch64,
            backing: "/state/rootfs.ext4".into(),
            lower_fs: crate::template::LowerFs::Ext4,
            backing_size: 0,
            rootfs_device: None,
            memory_device: None,
            disk: 20 << 30,
            upper_pmem: false,
            backing_pmem: false,
            daxfs_backing: None,
            daxfs_backing_size: 0,
            image: ImageSettings::default(),
        }
    }

    fn pmem_meta() -> TemplateMeta {
        TemplateMeta {
            mode: Mode::Pmem,
            lower_fs: crate::template::LowerFs::Erofs,
            backing: "/state/templates/base/rootfs.erofs".into(),
            backing_size: crate::template::PMEM_ALIGN,
            ..dax_meta()
        }
    }

    fn pmem_upper_meta() -> TemplateMeta {
        TemplateMeta {
            upper_pmem: true,
            ..pmem_meta()
        }
    }

    fn ublk_meta() -> TemplateMeta {
        TemplateMeta {
            mode: Mode::Ublk,
            lower_fs: crate::template::LowerFs::Ext4,
            backing: "/state/templates/base/rootfs.ext4".into(),
            ..dax_meta()
        }
    }

    fn daxfs_meta() -> TemplateMeta {
        TemplateMeta {
            mode: Mode::Daxfs,
            backing: "/state/templates/base/region.raw".into(),
            backing_size: crate::template::PMEM_ALIGN,
            daxfs_backing: Some("/state/templates/base/backing.img".into()),
            ..dax_meta()
        }
    }

    #[test]
    fn uses_private_memory_without_vhost_user() {
        assert!(Mode::Ublk.uses_private_memory());
        assert!(Mode::Pmem.uses_private_memory());
        assert!(!Mode::Dax.uses_private_memory());
        assert!(!Mode::Nodax.uses_private_memory());
    }

    #[test]
    fn builds_expected_dax_command_line() {
        let args = qemu_args(
            &config(),
            &dax_meta(),
            &VmPaths {
                state_dir: Path::new("/state/vm"),
                runtime_dir: Path::new("/run/vm"),
            },
            20_000,
            &Root::VirtioFs {
                shared: "/state/lower".into(),
                upper: "/state/upper.ext4".into(),
            },
            Path::new("/state/memory.raw"),
            true,
        );

        let expected: Vec<String> = vec![
            "-M".into(),
            "virt".into(),
            "-accel".into(),
            "tcg".into(),
            "-cpu".into(),
            "max".into(),
            "-smp".into(),
            "2".into(),
            "-m".into(),
            "128M".into(),
            "-object".into(),
            "memory-backend-file,id=mem,size=128M,mem-path=/state/memory.raw,share=on,readonly=off,rom=off,discard-data=off".into(),
            "-machine".into(),
            "memory-backend=mem".into(),
            "-chardev".into(),
            "socket,id=char0,path=/run/vm/vfsd.sock".into(),
            "-device".into(),
            "vhost-user-fs-pci,chardev=char0,tag=rootfs,addr=0x2,cache-size=2147483648".into(),
            "-drive".into(),
            "file=/state/upper.ext4,if=none,id=upper,format=raw,cache=none".into(),
            "-device".into(),
            "virtio-blk-pci,drive=upper,addr=0x3".into(),
            "-kernel".into(),
            "/build/Image".into(),
            "-initrd".into(),
            "/build/initramfs.cpio.gz".into(),
            "-append".into(),
            "console=ttyAMA0 reboot=k panic=-1 aenv_gate=1 ip=dhcp aenv_root=virtiofs".into(),
            "-netdev".into(),
            "user,id=n0,hostfwd=tcp:127.0.0.1:20000-:49983".into(),
            "-device".into(),
            "virtio-net-pci,netdev=n0,addr=0x1,romfile=".into(),
            "-serial".into(),
            "file:/state/vm/console.log".into(),
            "-serial".into(),
            "unix:/run/vm/gate.sock,server=on,wait=off".into(),
            "-qmp".into(),
            "unix:/run/vm/qmp.sock,server=on,wait=off".into(),
            "-display".into(),
            "none".into(),
            "-monitor".into(),
            "none".into(),
            "-no-reboot".into(),
            "-incoming".into(),
            "defer".into(),
        ];
        assert_eq!(args, expected);
    }

    #[test]
    fn builds_expected_pmem_command_line() {
        let args = qemu_args(
            &config(),
            &pmem_meta(),
            &VmPaths {
                state_dir: Path::new("/state/vm"),
                runtime_dir: Path::new("/run/vm"),
            },
            20_000,
            &Root::Pmem {
                lower: "/state/templates/base/rootfs.erofs".into(),
                upper: "/state/upper.ext4".into(),
            },
            Path::new("/state/memory.raw"),
            true,
        );

        let expected: Vec<String> = vec![
            "-M".into(),
            "virt".into(),
            "-accel".into(),
            "tcg".into(),
            "-cpu".into(),
            "max".into(),
            "-smp".into(),
            "2".into(),
            "-m".into(),
            // The virtio-pmem device needs slots to attach.
            "128M,slots=4,maxmem=256M".into(),
            "-object".into(),
            "memory-backend-file,id=mem,size=128M,mem-path=/state/memory.raw,share=off,readonly=on,rom=off,discard-data=off".into(),
            "-machine".into(),
            "memory-backend=mem".into(),
            // The shared lower: every sandbox of the template maps the same
            // image, read-only and shared, as its FS-DAX pmem device.
            "-object".into(),
            "memory-backend-file,id=pmem,size=134217728,mem-path=/state/templates/base/rootfs.erofs,share=on,readonly=on,discard-data=off".into(),
            "-device".into(),
            "virtio-pmem-pci,memdev=pmem,addr=0x2".into(),
            "-drive".into(),
            "file=/state/upper.ext4,if=none,id=upper,format=raw,cache=none".into(),
            "-device".into(),
            "virtio-blk-pci,drive=upper,addr=0x3".into(),
            "-kernel".into(),
            "/build/Image".into(),
            "-initrd".into(),
            "/build/initramfs.cpio.gz".into(),
            "-append".into(),
            "console=ttyAMA0 reboot=k panic=-1 aenv_gate=1 ip=dhcp aenv_root=pmem".into(),
            "-netdev".into(),
            "user,id=n0,hostfwd=tcp:127.0.0.1:20000-:49983".into(),
            "-device".into(),
            "virtio-net-pci,netdev=n0,addr=0x1,romfile=".into(),
            "-serial".into(),
            "file:/state/vm/console.log".into(),
            "-serial".into(),
            "unix:/run/vm/gate.sock,server=on,wait=off".into(),
            "-qmp".into(),
            "unix:/run/vm/qmp.sock,server=on,wait=off".into(),
            "-display".into(),
            "none".into(),
            "-monitor".into(),
            "none".into(),
            "-no-reboot".into(),
            "-incoming".into(),
            "defer".into(),
        ];
        assert_eq!(args, expected);
    }

    #[test]
    fn builds_expected_pmem_upper_pmem_command_line() {
        let args = qemu_args(
            &config(),
            &pmem_upper_meta(),
            &VmPaths {
                state_dir: Path::new("/state/vm"),
                runtime_dir: Path::new("/run/vm"),
            },
            20_000,
            &Root::Pmem {
                lower: "/state/templates/base/rootfs.erofs".into(),
                upper: "/state/upper-pmem.ext4".into(),
            },
            Path::new("/state/memory.raw"),
            true,
        );

        // The upper is a second, writable virtio-pmem device: no virtio-blk
        // drive, and the maxmem reservation grows by the disk size.
        let expected: Vec<String> = vec![
            "-M".into(),
            "virt".into(),
            "-accel".into(),
            "tcg".into(),
            "-cpu".into(),
            "max".into(),
            "-smp".into(),
            "2".into(),
            "-m".into(),
            "128M,slots=4,maxmem=20736M".into(),
            "-object".into(),
            "memory-backend-file,id=mem,size=128M,mem-path=/state/memory.raw,share=off,readonly=on,rom=off,discard-data=off".into(),
            "-machine".into(),
            "memory-backend=mem".into(),
            "-object".into(),
            "memory-backend-file,id=pmem,size=134217728,mem-path=/state/templates/base/rootfs.erofs,share=on,readonly=on,discard-data=off".into(),
            "-device".into(),
            "virtio-pmem-pci,memdev=pmem,addr=0x2".into(),
            "-object".into(),
            "memory-backend-file,id=upmem,size=21474836480,mem-path=/state/upper-pmem.ext4,share=on,readonly=off,discard-data=off".into(),
            "-device".into(),
            "virtio-pmem-pci,memdev=upmem,addr=0x3".into(),
            "-kernel".into(),
            "/build/Image".into(),
            "-initrd".into(),
            "/build/initramfs.cpio.gz".into(),
            "-append".into(),
            "console=ttyAMA0 reboot=k panic=-1 aenv_gate=1 ip=dhcp aenv_root=pmem aenv_upper=pmem"
                .into(),
            "-netdev".into(),
            "user,id=n0,hostfwd=tcp:127.0.0.1:20000-:49983".into(),
            "-device".into(),
            "virtio-net-pci,netdev=n0,addr=0x1,romfile=".into(),
            "-serial".into(),
            "file:/state/vm/console.log".into(),
            "-serial".into(),
            "unix:/run/vm/gate.sock,server=on,wait=off".into(),
            "-qmp".into(),
            "unix:/run/vm/qmp.sock,server=on,wait=off".into(),
            "-display".into(),
            "none".into(),
            "-monitor".into(),
            "none".into(),
            "-no-reboot".into(),
            "-incoming".into(),
            "defer".into(),
        ];
        assert_eq!(args, expected);
    }

    #[test]
    fn builds_expected_daxfs_command_line() {
        let args = qemu_args(
            &config(),
            &daxfs_meta(),
            &VmPaths {
                state_dir: Path::new("/state/vm"),
                runtime_dir: Path::new("/run/vm"),
            },
            20_000,
            &Root::Daxfs {
                region: "/state/vm/region.raw".into(),
                backing: "/dev/ublkb7".into(),
            },
            Path::new("/state/memory.raw"),
            true,
        );

        // The split root: a writable pmem region plus a read-only virtio-blk
        // backing disk; the pluggable slot reserves region space.
        let expected: Vec<String> = vec![
            "-M".into(),
            "virt".into(),
            "-accel".into(),
            "tcg".into(),
            "-cpu".into(),
            "max".into(),
            "-smp".into(),
            "2".into(),
            "-m".into(),
            "128M,slots=4,maxmem=256M".into(),
            "-object".into(),
            "memory-backend-file,id=mem,size=128M,mem-path=/state/memory.raw,share=off,readonly=on,rom=off,discard-data=off".into(),
            "-machine".into(),
            "memory-backend=mem".into(),
            "-object".into(),
            "memory-backend-file,id=pmem,size=134217728,mem-path=/state/vm/region.raw,share=on,readonly=off,discard-data=off".into(),
            "-device".into(),
            "virtio-pmem-pci,memdev=pmem,addr=0x2".into(),
            "-drive".into(),
            "file=/dev/ublkb7,if=none,id=backing,format=raw,cache=none,readonly=on".into(),
            "-device".into(),
            "virtio-blk-pci,drive=backing,addr=0x4".into(),
            "-kernel".into(),
            "/build/Image".into(),
            "-initrd".into(),
            "/build/initramfs.cpio.gz".into(),
            "-append".into(),
            "console=ttyAMA0 reboot=k panic=-1 aenv_gate=1 ip=dhcp aenv_root=daxfs".into(),
            "-netdev".into(),
            "user,id=n0,hostfwd=tcp:127.0.0.1:20000-:49983".into(),
            "-device".into(),
            "virtio-net-pci,netdev=n0,addr=0x1,romfile=".into(),
            "-serial".into(),
            "file:/state/vm/console.log".into(),
            "-serial".into(),
            "unix:/run/vm/gate.sock,server=on,wait=off".into(),
            "-qmp".into(),
            "unix:/run/vm/qmp.sock,server=on,wait=off".into(),
            "-display".into(),
            "none".into(),
            "-monitor".into(),
            "none".into(),
            "-no-reboot".into(),
            "-incoming".into(),
            "defer".into(),
        ];
        assert_eq!(args, expected);
    }

    #[test]
    fn builds_expected_daxfs_backing_pmem_command_line() {
        let meta = TemplateMeta {
            backing_pmem: true,
            daxfs_backing_size: 2 * crate::template::PMEM_ALIGN,
            ..daxfs_meta()
        };
        let args = qemu_args(
            &config(),
            &meta,
            &VmPaths {
                state_dir: Path::new("/state/vm"),
                runtime_dir: Path::new("/run/vm"),
            },
            20_000,
            &Root::Daxfs {
                region: "/dev/ublkb5".into(),
                backing: "/dev/ublkb6".into(),
            },
            Path::new("/state/memory.raw"),
            true,
        );

        // Two virtio-pmem devices backed by ublk: per-sandbox COW region on
        // ublkb5, shared read-only base data on ublkb6.
        let expected: Vec<String> = vec![
            "-M".into(),
            "virt".into(),
            "-accel".into(),
            "tcg".into(),
            "-cpu".into(),
            "max".into(),
            "-smp".into(),
            "2".into(),
            "-m".into(),
            "128M,slots=4,maxmem=512M".into(),
            "-object".into(),
            "memory-backend-file,id=mem,size=128M,mem-path=/state/memory.raw,share=off,readonly=on,rom=off,discard-data=off".into(),
            "-machine".into(),
            "memory-backend=mem".into(),
            "-object".into(),
            "memory-backend-file,id=pmem,size=134217728,mem-path=/dev/ublkb5,share=on,readonly=off,discard-data=off".into(),
            "-device".into(),
            "virtio-pmem-pci,memdev=pmem,addr=0x2".into(),
            "-object".into(),
            "memory-backend-file,id=daxdata,size=268435456,mem-path=/dev/ublkb6,share=on,readonly=on,discard-data=off".into(),
            "-device".into(),
            "virtio-pmem-pci,memdev=daxdata,addr=0x4".into(),
            "-kernel".into(),
            "/build/Image".into(),
            "-initrd".into(),
            "/build/initramfs.cpio.gz".into(),
            "-append".into(),
            "console=ttyAMA0 reboot=k panic=-1 aenv_gate=1 ip=dhcp aenv_root=daxfs aenv_daxfs_backing=pmem".into(),
            "-netdev".into(),
            "user,id=n0,hostfwd=tcp:127.0.0.1:20000-:49983".into(),
            "-device".into(),
            "virtio-net-pci,netdev=n0,addr=0x1,romfile=".into(),
            "-serial".into(),
            "file:/state/vm/console.log".into(),
            "-serial".into(),
            "unix:/run/vm/gate.sock,server=on,wait=off".into(),
            "-qmp".into(),
            "unix:/run/vm/qmp.sock,server=on,wait=off".into(),
            "-display".into(),
            "none".into(),
            "-monitor".into(),
            "none".into(),
            "-no-reboot".into(),
            "-incoming".into(),
            "defer".into(),
        ];
        assert_eq!(args, expected);
    }

    #[test]
    fn builds_expected_ublk_command_line() {
        let args = qemu_args(
            &config(),
            &ublk_meta(),
            &VmPaths {
                state_dir: Path::new("/state/vm"),
                runtime_dir: Path::new("/run/vm"),
            },
            20_000,
            &Root::Ublk {
                device: "/dev/ublkb7".into(),
            },
            Path::new("/state/memory.raw"),
            true,
        );

        // Single-layer rootfs: exactly one virtio-blk, no upper disk and no
        // pmem device.
        let expected: Vec<String> = vec![
            "-M".into(),
            "virt".into(),
            "-accel".into(),
            "tcg".into(),
            "-cpu".into(),
            "max".into(),
            "-smp".into(),
            "2".into(),
            "-m".into(),
            "128M".into(),
            "-object".into(),
            "memory-backend-file,id=mem,size=128M,mem-path=/state/memory.raw,share=off,readonly=on,rom=off,discard-data=off".into(),
            "-machine".into(),
            "memory-backend=mem".into(),
            "-drive".into(),
            "file=/dev/ublkb7,if=none,id=root,format=raw,cache=none".into(),
            "-device".into(),
            "virtio-blk-pci,drive=root,addr=0x2".into(),
            "-kernel".into(),
            "/build/Image".into(),
            "-initrd".into(),
            "/build/initramfs.cpio.gz".into(),
            "-append".into(),
            "console=ttyAMA0 reboot=k panic=-1 aenv_gate=1 ip=dhcp aenv_root=ublk".into(),
            "-netdev".into(),
            "user,id=n0,hostfwd=tcp:127.0.0.1:20000-:49983".into(),
            "-device".into(),
            "virtio-net-pci,netdev=n0,addr=0x1,romfile=".into(),
            "-serial".into(),
            "file:/state/vm/console.log".into(),
            "-serial".into(),
            "unix:/run/vm/gate.sock,server=on,wait=off".into(),
            "-qmp".into(),
            "unix:/run/vm/qmp.sock,server=on,wait=off".into(),
            "-display".into(),
            "none".into(),
            "-monitor".into(),
            "none".into(),
            "-no-reboot".into(),
            "-incoming".into(),
            "defer".into(),
        ];
        assert_eq!(args, expected);
    }

    #[test]
    fn x86_64_guests_run_the_pc_machine_with_a_serial_console() {
        let meta = TemplateMeta {
            arch: GuestArch::X86_64,
            ..ublk_meta()
        };
        let args = qemu_args(
            &config(),
            &meta,
            &VmPaths {
                state_dir: Path::new("/state/vm"),
                runtime_dir: Path::new("/run/vm"),
            },
            20_000,
            &Root::Ublk {
                device: "/dev/ublkb7".into(),
            },
            Path::new("/state/memory.raw"),
            true,
        );
        let machine = args
            .iter()
            .position(|a| a == "-M")
            .map(|i| args[i + 1].clone())
            .unwrap();
        assert_eq!(machine, "pc");
        // pc's default VGA would collide with the pinned addr=0x2 device.
        assert!(args.iter().any(|a| a == "-nodefaults"));
        // The PIIX3 chipset occupies slot 1: net lands on 0x2, the rootfs
        // virtio-blk on 0x3.
        assert!(
            args.iter()
                .any(|a| a == "virtio-net-pci,netdev=n0,addr=0x2,romfile=")
        );
        assert!(args.iter().any(|a| a == "virtio-blk-pci,drive=root,addr=0x3"));
        let append = args
            .iter()
            .position(|a| a == "-append")
            .map(|i| args[i + 1].clone())
            .unwrap();
        assert_eq!(
            append,
            "console=ttyS0 reboot=k panic=-1 aenv_gate=1 ip=dhcp aenv_root=ublk"
        );
    }

    #[test]
    fn guest_arch_names_match_the_artefact_names() {
        assert_eq!(GuestArch::Aarch64.machine(), "virt");
        assert_eq!(GuestArch::Aarch64.console(), "ttyAMA0");
        assert_eq!(GuestArch::Aarch64.qemu_binary(), "qemu-system-aarch64");
        assert_eq!(GuestArch::X86_64.machine(), "pc");
        assert_eq!(GuestArch::X86_64.console(), "ttyS0");
        assert_eq!(GuestArch::X86_64.qemu_binary(), "qemu-system-x86_64");
        // Templates predating the arch field restore as aarch64.
        assert_eq!(
            serde_json::from_str::<GuestArch>("\"aarch64\"").unwrap(),
            GuestArch::Aarch64
        );
    }

    #[test]
    fn runtime_dir_is_removed_on_drop() {
        let root = std::env::temp_dir().join(format!("asdax-runtime-test-{}", Uuid::new_v4()));
        let state_dir = root.join("state");
        std::fs::create_dir_all(&state_dir).unwrap();
        let mut cfg = config();
        cfg.runtime_dir = root.join("run");
        let path = {
            let runtime = RuntimeDir::create(&cfg, &state_dir).unwrap();
            assert_eq!(
                std::fs::read_link(state_dir.join("runtime")).unwrap(),
                runtime.path
            );
            runtime.path.clone()
        };
        assert!(!path.exists());
        std::fs::remove_dir_all(root).unwrap();
    }

    #[test]
    fn stale_runtime_dir_is_removed_through_state_link() {
        let root = std::env::temp_dir().join(format!("asdax-runtime-test-{}", Uuid::new_v4()));
        let state_dir = root.join("state");
        std::fs::create_dir_all(&state_dir).unwrap();
        let mut cfg = config();
        cfg.runtime_dir = root.join("run");
        let runtime = RuntimeDir::create(&cfg, &state_dir).unwrap();
        let path = runtime.path.clone();
        std::mem::forget(runtime);
        remove_stale_runtime_dir(&cfg, &state_dir);
        assert!(!path.exists());
        std::fs::remove_dir_all(root).unwrap();
    }
}
