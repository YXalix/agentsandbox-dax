//! Templates: a read-only rootfs layer plus a VM snapshot taken at the gate.
//!
//! Layout of `state/templates/<name>/`:
//!   `meta.json`         what the sandbox VMs need to look like the template VM
//!   `snapshot.vmstate`  guest state with PID 1 waiting on the gate
//!   `rootfs/`           docker export (when built with `--image`)
//!   `rootfs.erofs`      read-only lower of ublk and virtiofs templates
//!   `rootfs.ext4`       base image of a legacy blk template
//!   `memory.raw`        template RAM, shared through per-sandbox COW devices

use std::collections::BTreeMap;
use std::ffi::OsStr;
use std::path::{Path, PathBuf};
use std::process::Stdio;
use std::time::{Duration, Instant};

use anyhow::{Context, Result, bail};
use clap::Args;
use serde::{Deserialize, Serialize};
use tokio::io::copy;
use tokio::process::Command;
use tracing::{info, warn};

use crate::config::{Config, parse_size, validate_name};
use crate::overlay;
use crate::qemu::{Accel, Mode, Root, Vm, VmOptions, diagnose};
use crate::ublk;
use crate::util;

pub const SNAPSHOT: &str = "snapshot.vmstate";
pub const MEMORY: &str = "memory.raw";
const META: &str = "meta.json";
/// Printed by PID 1 while it waits for the snapshot (tools-image/init).
const GATE_READY: &str = "AENV_TEMPLATE_READY";
const MIB: u64 = 1 << 20;

#[derive(Clone, Debug, Serialize, Deserialize)]
pub struct TemplateMeta {
    pub name: String,
    pub mode: Mode,
    /// DAX window size in bytes; zero unless the mode is dax.
    pub window: u64,
    pub memory_mib: u32,
    pub smp: u32,
    pub accel: Accel,
    /// Guest CPU model; part of the snapshot's device state.
    pub cpu: String,
    /// Read-only EROFS lower, or the legacy ext4 image for blk.
    pub backing: PathBuf,
    /// Shared direct-I/O EROFS device in ublk mode.
    #[serde(default)]
    pub rootfs_device: Option<u32>,
    /// Shared buffered memory device mapped privately by each ublk sandbox.
    #[serde(default)]
    pub memory_device: Option<u32>,
    /// Capacity of each sandbox's writable upper.
    #[serde(default = "default_disk_size")]
    pub disk: u64,
    /// The image's ENV, WORKDIR and USER, handed to envd when a sandbox starts.
    pub image: ImageSettings,
}

#[derive(Clone, Debug, Default, Serialize, Deserialize)]
pub struct ImageSettings {
    pub env: BTreeMap<String, String>,
    pub workdir: Option<String>,
    pub user: Option<String>,
}

#[derive(Deserialize)]
struct DockerConfig {
    env: Vec<String>,
    workdir: Option<String>,
    user: Option<String>,
}

impl From<DockerConfig> for ImageSettings {
    fn from(config: DockerConfig) -> Self {
        Self {
            env: config
                .env
                .into_iter()
                .map(|entry| match entry.split_once('=') {
                    Some((key, value)) => (key.to_string(), value.to_string()),
                    None => (entry, String::new()),
                })
                .collect(),
            workdir: config.workdir.filter(|workdir| !workdir.is_empty()),
            user: config.user.filter(|user| !user.is_empty()),
        }
    }
}

const fn default_disk_size() -> u64 {
    20 << 30
}

pub fn load(cfg: &Config, name: &str) -> Result<TemplateMeta> {
    let dir = cfg.template(name);
    let text = std::fs::read_to_string(dir.join(META)).with_context(|| {
        format!(
            "template '{name}' not found in {}",
            cfg.templates().display()
        )
    })?;
    serde_json::from_str(&text).with_context(|| format!("broken template '{name}'"))
}

pub fn exists(cfg: &Config, name: &str) -> bool {
    cfg.template(name).join(SNAPSHOT).is_file()
        && cfg.template(name).join(MEMORY).is_file()
        && cfg.template(name).join(META).is_file()
}

#[derive(Args, Debug)]
pub struct BuildArgs {
    /// Name of the template
    #[arg(long)]
    pub name: String,

    /// Docker image to import, pulled if needed: PATH[:TAG][@DIGEST]
    #[arg(long, conflicts_with = "rootfs")]
    pub image: Option<String>,

    /// Use this directory as the rootfs layer, in place (it is not copied)
    #[arg(long, conflicts_with = "image")]
    pub rootfs: Option<PathBuf>,

    #[arg(long, value_enum, default_value_t = Mode::Dax)]
    pub mode: Mode,

    /// DAX window size, a multiple of 2M (dax mode only)
    #[arg(long, default_value = "2G", value_parser = parse_size)]
    pub window: u64,

    /// Guest memory, a whole number of MiB
    #[arg(long, default_value = "1G", value_parser = parse_size)]
    pub memory: u64,

    #[arg(long, default_value_t = 2)]
    pub smp: u32,

    /// A snapshot only restores under the accelerator that took it
    #[arg(long, value_enum, default_value_t = Accel::Tcg)]
    pub accel: Accel,

    /// Environment variable for sandboxes of this template, on top of the image's: K=V
    #[arg(long = "env", value_parser = parse_env)]
    pub env: Vec<(String, String)>,

    /// Disk size of each sandbox's writable ext4 upper; sparse, so only content costs space
    #[arg(long, default_value = "20G", value_parser = parse_size)]
    pub disk: u64,

    /// Replace an existing template with the same name
    #[arg(long)]
    pub force: bool,
}

fn validate_build(args: &BuildArgs) -> Result<()> {
    validate_name(&args.name)?;
    anyhow::ensure!(
        args.memory.is_multiple_of(MIB) && args.memory >= 64 * MIB,
        "--memory must be a whole number of MiB, at least 64M"
    );
    anyhow::ensure!(
        args.mode != Mode::Dax || args.window.is_multiple_of(2 * MIB),
        "--window must be a multiple of 2M"
    );
    if args.accel == Accel::Kvm {
        anyhow::ensure!(Path::new("/dev/kvm").exists(), "--accel kvm needs /dev/kvm");
    }
    anyhow::ensure!(
        args.mode != Mode::Nodax || args.accel != Accel::Tcg,
        "nodax is not supported with TCG; use --mode blk for a TCG control, or --accel kvm for nodax"
    );
    Ok(())
}

fn template_meta(
    args: &BuildArgs,
    backing: PathBuf,
    rootfs_device: Option<u32>,
    image: ImageSettings,
) -> Result<TemplateMeta> {
    Ok(TemplateMeta {
        name: args.name.clone(),
        mode: args.mode,
        window: if args.mode == Mode::Dax {
            args.window
        } else {
            0
        },
        memory_mib: u32::try_from(args.memory >> 20)?,
        smp: args.smp,
        accel: args.accel,
        cpu: match args.accel {
            Accel::Tcg => "max",
            Accel::Kvm => "host",
        }
        .to_string(),
        backing,
        rootfs_device,
        memory_device: None,
        disk: args.disk,
        image,
    })
}

pub async fn build(cfg: &Config, args: &BuildArgs) -> Result<()> {
    validate_build(args)?;

    let dir = cfg.template(&args.name);
    if dir.exists() {
        anyhow::ensure!(
            args.force,
            "template '{}' already exists, pass --force to rebuild",
            args.name
        );
        if let Ok(meta) = load(cfg, &args.name) {
            release_shared(cfg, &dir, &meta).await?;
        }
        std::fs::remove_dir_all(&dir)
            .with_context(|| format!("remove old template in {}", dir.display()))?;
    }
    // The template VM's sockets and logs live here, separate from the result.
    let scratch = dir.join("build");
    std::fs::create_dir_all(&scratch)?;

    let started = Instant::now();
    let (rootfs, mut image) = match (&args.image, &args.rootfs) {
        (Some(image), _) => (
            dir.join("rootfs"),
            docker_export(image, &dir.join("rootfs")).await?,
        ),
        (None, Some(rootfs)) => (rootfs.canonicalize()?, ImageSettings::default()),
        (None, None) => bail!("pass --image or --rootfs"),
    };
    image.env.extend(args.env.clone());
    anyhow::ensure!(
        rootfs.is_dir(),
        "rootfs {} is not a directory",
        rootfs.display()
    );
    match ["init", "sbin/init", "bin/init", "bin/sh"]
        .iter()
        .find(|init| rootfs.join(init).symlink_metadata().is_ok())
    {
        // The order tools-image/pivot-init tries them.
        Some(init) => info!("image init: /{init}"),
        None => warn!("no /init, /sbin/init, /bin/init or /bin/sh in the rootfs"),
    }

    let backing = if args.mode == Mode::Blk {
        let disk = dir.join("rootfs.ext4");
        std::fs::File::create(&disk)?.set_len(args.disk)?;
        ublk::make_ext4(&disk, Some(&rootfs)).await?;
        disk
    } else {
        let image = dir.join("rootfs.erofs");
        util::run(&cfg.mkfs_erofs, &[image.as_os_str(), rootfs.as_os_str()]).await?;
        if !args.mode.uses_ublk() {
            let lower = dir.join("lower");
            std::fs::create_dir_all(&lower)?;
            mount_erofs(&image, &lower).await?;
        }
        image
    };
    info!(
        "rootfs ready in {:.1}s ({} mode)",
        started.elapsed().as_secs_f64(),
        args.mode.name()
    );

    let rootfs_device = if args.mode.uses_ublk() {
        Some(ublk::add_loop(cfg, &backing).await?.into_id())
    } else {
        None
    };
    let mut meta = template_meta(args, backing, rootfs_device, image)?;
    let snapshot = dir.join(SNAPSHOT);
    let memory = dir.join(MEMORY);
    std::fs::File::create(&memory)?.set_len(args.memory)?;
    let built = async {
        let mut devices = Vec::new();
        let root = match meta.mode {
            Mode::Blk => Root::Blk {
                file: meta.backing.clone(),
                format: "raw",
            },
            Mode::Ublk => {
                let (upper, device) = ublk::create_upper(cfg, &scratch, meta.disk).await?;
                devices.push(device);
                Root::Ublk {
                    lower: ublk::device_path(meta.rootfs_device.unwrap()),
                    upper,
                }
            }
            _ => {
                let empty = scratch.join("empty");
                std::fs::create_dir_all(&empty)?;
                let (upper, device) = ublk::create_upper(cfg, &scratch, meta.disk).await?;
                devices.push(device);
                Root::VirtioFs {
                    shared: empty,
                    upper,
                }
            }
        };
        let mut vm = Vm::start(
            cfg,
            &meta,
            &scratch,
            VmOptions {
                port: util::free_port()?,
                root: &root,
                memory: &memory,
                devices,
                incoming: false,
            },
        )
        .await?;
        let captured = async {
            util::wait_console(
                &scratch.join("console.log"),
                GATE_READY,
                &mut vm.qemu,
                Duration::from_secs(600),
            )
            .await?;
            vm.snapshot(&snapshot).await
        }
        .await;
        vm.shutdown(cfg).await;
        captured?;
        std::fs::OpenOptions::new()
            .write(true)
            .open(&memory)?
            .sync_all()?;
        if meta.mode.uses_private_memory() {
            meta.memory_device = Some(ublk::add_loop_buffered(cfg, &memory).await?.into_id());
        }
        Ok::<_, anyhow::Error>(())
    }
    .await;
    if let Err(error) = built {
        let diagnosis = diagnose(&scratch);
        let _ = release_shared(cfg, &dir, &meta).await;
        let _ = std::fs::remove_dir_all(&dir);
        bail!("{error:#}\n{diagnosis}");
    }
    std::fs::remove_dir_all(&scratch)?;
    std::fs::write(dir.join(META), serde_json::to_vec_pretty(&meta)?)?;
    info!(
        "template '{}' ready in {:.1}s: snapshot {:.1} MiB",
        args.name,
        started.elapsed().as_secs_f64(),
        std::fs::metadata(&snapshot)?.len() as f64 / MIB as f64,
    );
    Ok(())
}

async fn mount_erofs(image: &Path, lower: &Path) -> Result<()> {
    util::run(
        Path::new("mount"),
        &[
            OsStr::new("-t"),
            OsStr::new("erofs"),
            OsStr::new("-o"),
            OsStr::new("loop,ro"),
            image.as_os_str(),
            lower.as_os_str(),
        ],
    )
    .await
}

async fn release_shared(cfg: &Config, dir: &Path, meta: &TemplateMeta) -> Result<()> {
    for id in [meta.rootfs_device, meta.memory_device]
        .into_iter()
        .flatten()
    {
        ublk::delete(cfg, id).await?;
    }
    overlay::umount(&dir.join("lower"))?;
    Ok(())
}

/// `docker export` of `image` unpacked into `rootfs`, plus the image's
/// environment.
async fn docker_export(image: &str, rootfs: &Path) -> Result<ImageSettings> {
    let container = format!("asdax-tpl-{}", uuid::Uuid::new_v4());
    let created = Command::new("docker")
        .args(["create", "--name", &container, image])
        .output()
        .await?;
    anyhow::ensure!(
        created.status.success(),
        "docker create {image}: {}",
        String::from_utf8_lossy(&created.stderr).trim()
    );
    let id = String::from_utf8_lossy(&created.stdout).trim().to_string();
    let imported = import(&id, rootfs).await;
    let removed = Command::new("docker")
        .args(["rm", "-f", &id])
        .output()
        .await;
    if let Ok(removed) = &removed
        && !removed.status.success()
    {
        warn!(
            "docker rm {id}: {}",
            String::from_utf8_lossy(&removed.stderr).trim()
        );
    }
    imported
}

async fn import(id: &str, rootfs: &Path) -> Result<ImageSettings> {
    // The container's config, as far as a running sandbox needs it.
    let inspected = Command::new("docker")
        .args([
            "inspect",
            "--format",
            r#"{"env":{{json .Config.Env}},"workdir":{{json .Config.WorkingDir}},"user":{{json .Config.User}}}"#,
            id,
        ])
        .output()
        .await?;
    anyhow::ensure!(inspected.status.success(), "docker inspect {id} failed");
    let config: DockerConfig = serde_json::from_slice(&inspected.stdout)?;
    let image = ImageSettings::from(config);

    std::fs::create_dir_all(rootfs)?;
    let mut export = Command::new("docker")
        .args(["export", id])
        .stdout(Stdio::piped())
        .spawn()?;
    let mut tar = Command::new("tar")
        .args(["--xattrs", "--xattrs-include=*", "-xpf", "-", "-C"])
        .arg(rootfs)
        .stdin(Stdio::piped())
        .spawn()?;
    let mut stream = export.stdout.take().context("docker export stdout")?;
    let mut stdin = tar.stdin.take().context("tar stdin")?;
    let piped = copy(&mut stream, &mut stdin).await;
    drop(stdin);
    let (packed, exported) = tokio::join!(tar.wait(), export.wait());
    anyhow::ensure!(
        exported.as_ref().is_ok_and(|status| status.success())
            && packed.as_ref().is_ok_and(|status| status.success()),
        "docker export {id} failed (docker {exported:?}, tar {packed:?}, pipe {piped:?})"
    );
    Ok(image)
}

/// `K=V`
fn parse_env(spec: &str) -> Result<(String, String)> {
    let (key, value) = spec
        .split_once('=')
        .with_context(|| format!("environment variable '{spec}', expected K=V"))?;
    anyhow::ensure!(!key.is_empty(), "invalid environment variable '{spec}'");
    Ok((key.to_string(), value.to_string()))
}

pub fn list(cfg: &Config) -> Result<()> {
    let mut names: Vec<String> = std::fs::read_dir(cfg.templates())
        .map(|entries| {
            entries
                .flatten()
                .filter(|entry| entry.path().is_dir())
                .map(|entry| entry.file_name().to_string_lossy().into_owned())
                .collect()
        })
        .unwrap_or_default();
    names.sort();
    for name in &names {
        let meta = load(cfg, name)?;
        let snapshot = std::fs::metadata(cfg.template(name).join(SNAPSHOT))
            .with_context(|| format!("template '{name}' has no {SNAPSHOT}"))?
            .len();
        println!(
            "{:<24} {:<6} window {:>5} MiB  mem {:>5} MiB  smp {}  {:<3}  snapshot {:>6} MiB",
            name,
            meta.mode.name(),
            meta.window >> 20,
            meta.memory_mib,
            meta.smp,
            meta.accel.name(),
            snapshot >> 20,
        );
    }
    if names.is_empty() {
        println!("no templates in {}", cfg.templates().display());
    }
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn parses_environment_variable() {
        assert_eq!(
            parse_env("KEY=value=with=equals").unwrap(),
            ("KEY".into(), "value=with=equals".into())
        );
        assert!(parse_env("missing-separator").is_err());
        assert!(parse_env("=empty-key").is_err());
    }

    #[test]
    fn converts_docker_image_settings() {
        let config: DockerConfig =
            serde_json::from_str(r#"{"env":["PATH=/usr/bin","EMPTY"],"workdir":"","user":"root"}"#)
                .unwrap();
        let image = ImageSettings::from(config);

        assert_eq!(image.env.get("PATH").map(String::as_str), Some("/usr/bin"));
        assert_eq!(image.env.get("EMPTY").map(String::as_str), Some(""));
        assert_eq!(image.workdir, None);
        assert_eq!(image.user.as_deref(), Some("root"));
    }
}
