//! Shared VMM types and the dispatch between the QEMU and Firecracker backends.

use std::os::unix::fs::{DirBuilderExt, symlink};
use std::path::{Path, PathBuf};
use std::time::Duration;

use anyhow::Result;
use serde::{Deserialize, Serialize};
use uuid::Uuid;

use crate::config::Config;
use crate::firecracker::FirecrackerVm;
use crate::qemu::QemuVm;
use crate::template::TemplateMeta;
use crate::ublk;

/// What the guest sees as its root filesystem.
#[derive(Clone, Copy, Debug, PartialEq, Eq, Serialize, Deserialize, clap::ValueEnum)]
#[serde(rename_all = "lowercase")]
pub enum Mode {
    /// Single-layer rootfs: one per-sandbox COW ublk device, mounted
    /// read-write directly; no upper disk, no overlayfs.
    Ublk,
    /// The shared EROFS lower in a virtio-pmem device: the guest mounts it
    /// with `dax=always`, so reads land directly on the host page cache the
    /// VMM of every sandbox of the template maps.
    Pmem,
    /// daxfs split image as the whole root filesystem: superblock, base
    /// metadata, overlay and pcache in a writable virtio-pmem region, file
    /// data on either a read-only virtio-blk disk served by a ublk loop or
    /// (with `--backing-pmem`) a second shared read-only virtio-pmem device.
    Daxfs,
}

#[derive(Clone, Copy, Debug, PartialEq, Eq, Serialize, Deserialize, clap::ValueEnum)]
#[serde(rename_all = "lowercase")]
pub enum Accel {
    Tcg,
    Kvm,
}

/// Virtual machine monitor used to boot a template and restore its sandboxes.
#[derive(Clone, Copy, Debug, Default, PartialEq, Eq, Serialize, Deserialize, clap::ValueEnum)]
#[serde(rename_all = "lowercase")]
pub enum Vmm {
    #[default]
    Qemu,
    Firecracker,
}

impl Mode {
    pub fn name(self) -> &'static str {
        match self {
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

impl Vmm {
    pub fn name(self) -> &'static str {
        match self {
            Self::Qemu => "qemu",
            Self::Firecracker => "firecracker",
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
    /// daxfs backing, guest agent]`.  The pc machine's PIIX3 chipset occupies
    /// slot 1 (and its default VGA slot 2 until `-nodefaults`), while arm virt
    /// keeps `0x1..` free — so x86 shifts every pinned address up by one slot.
    pub fn pci_slots(self) -> [&'static str; 5] {
        match self {
            Self::Aarch64 => ["0x1", "0x2", "0x3", "0x4", "0x5"],
            Self::X86_64 => ["0x2", "0x3", "0x4", "0x5", "0x6"],
        }
    }

    /// PCI slot of the optional virtio-balloon device, right after `pci_slots()[4]`.
    pub fn balloon_slot(self) -> &'static str {
        match self {
            Self::Aarch64 => "0x6",
            Self::X86_64 => "0x7",
        }
    }

    /// Boot console of the guest kernel (first serial port).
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

/// Size of the writable upper pmem device: the template's disk capacity,
/// padded to the [`crate::template::PMEM_ALIGN`] alignment
/// `ublk::create_pmem_upper` gives the backing file.  Zero when the upper
/// stays on its virtio-blk disk.
pub(crate) fn upper_pmem_size(meta: &TemplateMeta) -> u64 {
    const ALIGN: u64 = crate::template::PMEM_ALIGN;
    if meta.upper_pmem {
        meta.disk.div_ceil(ALIGN) * ALIGN
    } else {
        0
    }
}

pub(crate) struct VmPaths<'a> {
    pub state_dir: &'a Path,
    pub runtime_dir: &'a Path,
}

#[derive(Clone, Debug)]
pub enum AgentTransport {
    /// Host AF_VSOCK connect to `cid` (QEMU's vhost-vsock).
    VsockCid(u16),
    /// Firecracker's host-side vsock Unix socket (`CONNECT <port>`).
    UnixSocket(PathBuf),
}

pub struct VmOptions<'a> {
    pub port: u16,
    pub root: &'a Root,
    pub memory: &'a Path,
    pub devices: Vec<ublk::Device>,
    pub shared_devices: Vec<ublk::SharedDevice>,
    pub incoming: bool,
}

pub(crate) struct RuntimeDir {
    pub path: PathBuf,
}

impl RuntimeDir {
    pub fn create(cfg: &Config, state_dir: &Path) -> Result<Self> {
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

    pub fn join(&self, name: &str) -> PathBuf {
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

/// A running microVM, on either backend.
pub enum Vm {
    Qemu(QemuVm),
    Firecracker(FirecrackerVm),
}

impl Vm {
    pub async fn start(
        cfg: &Config,
        meta: &TemplateMeta,
        dir: &Path,
        options: VmOptions<'_>,
    ) -> Result<Self> {
        match meta.vmm {
            Vmm::Qemu => QemuVm::start(cfg, meta, dir, options).await.map(Self::Qemu),
            Vmm::Firecracker => FirecrackerVm::start(cfg, meta, dir, options)
                .await
                .map(Self::Firecracker),
        }
    }

    pub fn pid(&self) -> Option<u32> {
        match self {
            Self::Qemu(vm) => vm.pid(),
            Self::Firecracker(vm) => vm.pid(),
        }
    }

    pub fn agent_transport(&self) -> AgentTransport {
        match self {
            Self::Qemu(vm) => vm.agent_transport(),
            Self::Firecracker(vm) => vm.agent_transport(),
        }
    }

    /// Freeze the VM at the gate and write its state to `path`.
    pub async fn snapshot(&mut self, path: &Path) -> Result<()> {
        match self {
            Self::Qemu(vm) => vm.snapshot(path).await,
            Self::Firecracker(vm) => vm.snapshot(path).await,
        }
    }

    /// Load `path` into this VM, resume it and release PID 1 from the gate.
    pub async fn restore(&mut self, path: &Path) -> Result<()> {
        match self {
            Self::Qemu(vm) => vm.restore(path).await,
            Self::Firecracker(vm) => vm.restore(path).await,
        }
    }

    /// Wait until `needle` appears on the guest's serial console.
    pub async fn wait_ready(&mut self, needle: &str, limit: Duration) -> Result<()> {
        match self {
            Self::Qemu(vm) => vm.wait_ready(needle, limit).await,
            Self::Firecracker(vm) => vm.wait_ready(needle, limit).await,
        }
    }

    /// Terminate the VM and release its ublk and host network resources.
    pub async fn shutdown(self, cfg: &Config) {
        match self {
            Self::Qemu(vm) => vm.shutdown(cfg).await,
            Self::Firecracker(vm) => vm.shutdown(cfg).await,
        }
    }
}

pub(crate) async fn remove_devices(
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

/// The last lines of a VM's logs, for error messages.
pub fn diagnose(dir: &Path) -> String {
    let mut out = String::new();
    for log in ["console.log", "qemu.log", "firecracker.log"] {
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

    #[test]
    fn runtime_dir_is_removed_on_drop() {
        let root = std::env::temp_dir().join(format!("asdax-runtime-test-{}", Uuid::new_v4()));
        let state_dir = root.join("state");
        std::fs::create_dir_all(&state_dir).unwrap();
        let mut cfg = crate::config::test_config("/state");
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
        let mut cfg = crate::config::test_config("/state");
        cfg.runtime_dir = root.join("run");
        let runtime = RuntimeDir::create(&cfg, &state_dir).unwrap();
        let path = runtime.path.clone();
        std::mem::forget(runtime);
        remove_stale_runtime_dir(&cfg, &state_dir);
        assert!(!path.exists());
        std::fs::remove_dir_all(root).unwrap();
    }
}
