//! QEMU and virtiofsd command lines and process life cycle.

use std::path::{Path, PathBuf};
use std::time::Duration;

use anyhow::{Result, bail};
use serde::{Deserialize, Serialize};
use serde_json::json;
use tokio::io::AsyncWriteExt;
use tokio::net::UnixStream;
use tokio::process::{Child, Command};
use tokio::time::{Instant, sleep};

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
    /// EROFS and the writable upper on separate direct-I/O ublk devices.
    Ublk,
    /// Legacy ext4 image on virtio-blk, per-sandbox qcow2 overlay.
    Blk,
}

#[derive(Clone, Copy, Debug, PartialEq, Eq, Serialize, Deserialize, clap::ValueEnum)]
#[serde(rename_all = "lowercase")]
pub enum Accel {
    Tcg,
    Kvm,
}

impl Mode {
    pub fn uses_erofs(self) -> bool {
        self != Self::Blk
    }

    pub fn uses_ublk(self) -> bool {
        matches!(self, Self::Ublk)
    }

    pub fn uses_private_memory(self) -> bool {
        matches!(self, Self::Ublk)
    }

    pub fn name(self) -> &'static str {
        match self {
            Self::Dax => "dax",
            Self::Nodax => "nodax",
            Self::Ublk => "ublk",
            Self::Blk => "blk",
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

#[derive(Clone, Debug)]
pub enum Root {
    /// Read-only EROFS share and a writable upper on /dev/vda.
    VirtioFs { shared: PathBuf, upper: PathBuf },
    /// Read-only EROFS on /dev/vda and a writable upper on /dev/vdb.
    Ublk { lower: PathBuf, upper: PathBuf },
    /// Legacy disk image on /dev/vda.
    Blk { file: PathBuf, format: &'static str },
}

fn file_uri(path: &Path) -> String {
    format!("file:{}", path.display())
}

/// One QEMU invocation.  The template VM and every sandbox of a template must
/// be built from the same arguments apart from the paths and the hostfwd port,
/// otherwise the snapshot does not restore.
fn qemu_args(
    cfg: &Config,
    meta: &TemplateMeta,
    dir: &Path,
    port: u16,
    root: &Root,
    memory: &Path,
    incoming: bool,
) -> Vec<String> {
    let private_memory = incoming && meta.mode.uses_private_memory();
    let mut args = base_args(meta, memory, private_memory);
    let mut append = "console=ttyAMA0 reboot=k panic=-1 aenv_gate=1 ip=dhcp".to_string();
    extend_root_args(&mut args, &mut append, meta, dir, root);
    extend_common_args(&mut args, cfg, dir, port, append);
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
    vec![
        "-M".into(),
        "virt".into(),
        "-accel".into(),
        meta.accel.name().into(),
        "-cpu".into(),
        meta.cpu.clone(),
        "-smp".into(),
        meta.smp.to_string(),
        "-m".into(),
        format!("{mib}M"),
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
    dir: &Path,
    root: &Root,
) {
    match root {
        Root::VirtioFs { upper, .. } => {
            append.push_str(" aenv_root=virtiofs");
            if meta.mode == Mode::Nodax {
                append.push_str(" aenv_dax=0");
            }
            args.extend([
                "-chardev".into(),
                format!("socket,id=char0,path={}", dir.join("vfsd.sock").display()),
                "-device".into(),
                match meta.mode {
                    Mode::Dax => format!(
                        "vhost-user-fs-pci,chardev=char0,tag=rootfs,addr=0x2,cache-size={}",
                        meta.window
                    ),
                    _ => "vhost-user-fs-pci,chardev=char0,tag=rootfs,addr=0x2".into(),
                },
                "-drive".into(),
                format!(
                    "file={},if=none,id=upper,format=raw,cache=none",
                    upper.display()
                ),
                "-device".into(),
                "virtio-blk-pci,drive=upper,addr=0x3".into(),
            ]);
        }
        Root::Ublk { lower, upper } => {
            append.push_str(" aenv_root=ublk");
            args.extend([
                "-drive".into(),
                format!(
                    "file={},if=none,id=lower,format=raw,cache=none,readonly=on",
                    lower.display()
                ),
                "-device".into(),
                "virtio-blk-pci,drive=lower,addr=0x2".into(),
                "-drive".into(),
                format!(
                    "file={},if=none,id=upper,format=raw,cache=none",
                    upper.display()
                ),
                "-device".into(),
                "virtio-blk-pci,drive=upper,addr=0x3".into(),
            ]);
        }
        Root::Blk { file, format } => {
            append.push_str(" aenv_root=blk");
            args.extend([
                "-drive".into(),
                format!(
                    "file={},if=virtio,format={format},cache=writeback",
                    file.display()
                ),
            ]);
        }
    }
}

fn extend_common_args(args: &mut Vec<String>, cfg: &Config, dir: &Path, port: u16, append: String) {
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
        "virtio-net-pci,netdev=n0,addr=0x1,romfile=".into(),
        "-serial".into(),
        format!("file:{}", dir.join("console.log").display()),
        "-serial".into(),
        format!(
            "unix:{},server=on,wait=off",
            dir.join("gate.sock").display()
        ),
        "-qmp".into(),
        format!("unix:{},server=on,wait=off", dir.join("qmp.sock").display()),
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
    pub incoming: bool,
}

/// A running VM together with its virtiofsd, if any.
pub struct Vm {
    pub qemu: Child,
    pub virtiofsd: Option<Child>,
    devices: Vec<ublk::Device>,
    dir: PathBuf,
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
            incoming,
        } = options;
        std::fs::create_dir_all(dir)?;

        let vfsd_sock = dir.join("vfsd.sock");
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
                remove_devices(cfg, devices).await;
                return Err(error);
            }
            virtiofsd = Some(child);
        }

        let mut command = Command::new(&cfg.qemu);
        command.args(qemu_args(cfg, meta, dir, port, root, memory, incoming));
        let mut qemu = match util::spawn(command, &dir.join("qemu.log")) {
            Ok(qemu) => qemu,
            Err(error) => {
                if let Some(virtiofsd) = virtiofsd.as_mut() {
                    let _ = virtiofsd.kill().await;
                }
                remove_devices(cfg, devices).await;
                return Err(error);
            }
        };
        let qmp_sock = dir.join("qmp.sock");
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
                remove_devices(cfg, devices).await;
                return Err(error);
            }
        };

        Ok(Self {
            qemu,
            virtiofsd,
            devices,
            dir: dir.to_path_buf(),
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
        let mut gate = UnixStream::connect(self.dir.join("gate.sock")).await?;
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
        remove_devices(cfg, self.devices).await;
    }
}

async fn remove_devices(cfg: &Config, devices: Vec<ublk::Device>) {
    for device in devices {
        let id = device.id;
        if let Err(error) = device.remove(cfg).await {
            tracing::warn!("removing ublk device {id}: {error:#}");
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
        Config {
            qemu: "/build/qemu-system-aarch64".into(),
            virtiofsd: "/build/virtiofsd".into(),
            kernel: "/build/Image".into(),
            initrd: "/build/initramfs.cpio.gz".into(),
            qemu_img: "/build/qemu-img".into(),
            ublk: "/build/ublk".into(),
            ublk_cow: "/build/asdax-ublk-cow".into(),
            mkfs_erofs: "/build/mkfs.erofs".into(),
            state_dir: "/state".into(),
            ports: (20_000, 40_000),
        }
    }

    fn blk_meta() -> TemplateMeta {
        TemplateMeta {
            name: "base".into(),
            mode: Mode::Blk,
            window: 0,
            memory_mib: 128,
            smp: 2,
            accel: Accel::Tcg,
            cpu: "max".into(),
            backing: "/state/rootfs.ext4".into(),
            rootfs_device: None,
            memory_device: None,
            disk: 20 << 30,
            image: ImageSettings::default(),
        }
    }

    #[test]
    fn builds_expected_blk_command_line() {
        let args = qemu_args(
            &config(),
            &blk_meta(),
            Path::new("/state/vm"),
            20_000,
            &Root::Blk {
                file: "/state/overlay.qcow2".into(),
                format: "qcow2",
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
            "-drive".into(),
            "file=/state/overlay.qcow2,if=virtio,format=qcow2,cache=writeback".into(),
            "-kernel".into(),
            "/build/Image".into(),
            "-initrd".into(),
            "/build/initramfs.cpio.gz".into(),
            "-append".into(),
            "console=ttyAMA0 reboot=k panic=-1 aenv_gate=1 ip=dhcp aenv_root=blk".into(),
            "-netdev".into(),
            "user,id=n0,hostfwd=tcp:127.0.0.1:20000-:49983".into(),
            "-device".into(),
            "virtio-net-pci,netdev=n0,addr=0x1,romfile=".into(),
            "-serial".into(),
            "file:/state/vm/console.log".into(),
            "-serial".into(),
            "unix:/state/vm/gate.sock,server=on,wait=off".into(),
            "-qmp".into(),
            "unix:/state/vm/qmp.sock,server=on,wait=off".into(),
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
}
