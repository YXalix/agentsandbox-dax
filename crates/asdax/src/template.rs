//! Templates: a read-only rootfs layer plus a VM snapshot taken at the gate.
//!
//! Layout of `state/templates/<name>/`:
//!   `meta.json`         what the sandbox VMs need to look like the template VM
//!   `snapshot.vmstate`  guest state with PID 1 waiting on the gate
//!   `rootfs/`           unpacked image tree (when built with `--image`)
//!   `rootfs.ext4`       shared ext4 lower of ublk templates
//!   `rootfs.erofs`      shared EROFS lower, selected with `--lower erofs`
//!   `region.raw`        daxfs templates: metadata+overlay+pcache pmem region
//!   `backing.img`       daxfs templates: shared read-only file-data backing
//!   `memory.raw`        template RAM; ublk/pmem map it through the server pool

use std::collections::BTreeMap;
use std::ffi::OsStr;
use std::os::unix::ffi::OsStrExt;
use std::path::{Path, PathBuf};
use std::time::{Duration, Instant};

use anyhow::{Context, Result, bail};
use clap::Args;
use serde::{Deserialize, Serialize};
use tracing::{error, info, warn};

use crate::config::{Config, parse_size, validate_name};
use crate::oci;
use crate::overlay;
use crate::ublk;
use crate::util;
use crate::vmm::{Accel, GuestArch, Mode, Root, Vm, VmOptions, Vmm, diagnose};

pub const SNAPSHOT: &str = "snapshot.vmstate";
pub const MEMORY: &str = "memory.raw";
const META: &str = "meta.json";
/// Printed by PID 1 while it waits for the snapshot (guest/initramfs/init).
const GATE_READY: &str = "AENV_TEMPLATE_READY";
const MIB: u64 = 1 << 20;
/// Alignment for virtio-pmem lower and upper images.  Besides the 2 MiB pmem
/// mapping alignment, the guest's shared FS-DAX vmemmap mode requires the
/// whole range to be aligned to MIN_MEMORY_BLOCK_SIZE: 128 MiB on both
/// supported arches (SECTION_SIZE_BITS=27; x86_64 only grows past that on
/// huge-RAM hosts, which asdax VMs never are).
pub(crate) const PMEM_ALIGN: u64 = 128 << 20;

/// How a template was built: the exact `template build` argument vector a
/// rebuild needs.  Recorded so a kernel or QEMU change can rebuild every
/// template from its own metadata (scripts/rebuild-templates.sh) instead of
/// rediscovering the source image and flags.
#[derive(Clone, Debug, Serialize, Deserialize)]
pub struct BuildRecord {
    /// Full argument vector (without the binary), always including --force.
    pub argv: Vec<String>,
    /// Short provenance, e.g. `image:<registry ref>` or `rootfs:<path>`.
    pub source: String,
}

#[derive(Clone, Debug, Serialize, Deserialize)]
pub struct TemplateMeta {
    pub name: String,
    pub mode: Mode,
    /// VMM that took the snapshot; `qemu` for templates predating the field.
    #[serde(default)]
    pub vmm: Vmm,
    pub memory_mib: u32,
    pub smp: u32,
    pub accel: Accel,
    /// Guest CPU model; part of the snapshot's device state.
    pub cpu: String,
    /// Guest CPU architecture; fixes the QEMU machine type of the template
    /// and its sandboxes.  aarch64 for templates predating the field.
    #[serde(default)]
    pub arch: GuestArch,
    /// Shared ext4 lower; the guest mounts it read-only.
    pub backing: PathBuf,
    /// Format the lower was built as; `ext4` for templates predating the
    /// field.
    #[serde(default)]
    pub lower_fs: LowerFs,
    /// Size of the backing image in bytes.  Pmem mode maps exactly this much
    /// of the image as the pmem device; daxfs mode maps the region.  It is
    /// recorded at build time (padded up to 2 MiB) so every sandbox maps the
    /// same amount.  Zero elsewhere.
    #[serde(default)]
    pub backing_size: u64,
    /// daxfs templates: the split image's file-data backing, shared read-only
    /// by every sandbox through a pooled ublk loop, or as a second
    /// virtio-pmem device when `backing_pmem` is set.
    #[serde(default)]
    pub daxfs_backing: Option<PathBuf>,
    /// daxfs templates: map `daxfs_backing` as a shared read-only second
    /// virtio-pmem device and mount it with `backing_phys=` in the guest, so
    /// base-file reads never allocate guest page cache.
    #[serde(default)]
    pub backing_pmem: bool,
    /// Size of the padded `daxfs_backing` image in bytes (daxfs
    /// `backing_pmem` only).
    #[serde(default)]
    pub daxfs_backing_size: u64,
    /// Legacy template-owned direct-I/O ext4 device; new builds leave this
    /// empty and the server pool creates devices from `backing` on demand.
    #[serde(default)]
    pub rootfs_device: Option<u32>,
    /// Legacy template-owned buffered memory device; new builds leave this empty.
    #[serde(default)]
    pub memory_device: Option<u32>,
    /// Capacity of each sandbox's writable upper.
    #[serde(default = "default_disk_size")]
    pub disk: u64,
    /// The upper lives in a second, writable virtio-pmem device the guest
    /// mounts with `dax=always`, instead of a virtio-blk disk (pmem only).
    #[serde(default)]
    pub upper_pmem: bool,
    /// Attach a virtio-balloon device offering free page reporting (QEMU
    /// `free-page-reporting=on`, Firecracker `free_page_reporting: true`).
    /// Guest FPR behavior is driven by kernel cmdline (`fpr_order`); balloon
    /// inflation itself is never driven by asdax.
    #[serde(default)]
    pub balloon: bool,
    /// Minimum free page reporting order passed to the guest kernel as
    /// `page_reporting.page_reporting_order` when `balloon` is set.
    #[serde(default = "default_fpr_order")]
    pub fpr_order: u32,
    /// The image's ENV, WORKDIR and USER, handed to envd when a sandbox starts.
    pub image: ImageSettings,
    /// Recorded build arguments; absent for templates built before the field
    /// existed (rebuild them once to add it).
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub build: Option<BuildRecord>,
}

#[derive(Clone, Debug, Default, Serialize, Deserialize)]
pub struct ImageSettings {
    pub env: BTreeMap<String, String>,
    pub workdir: Option<String>,
    pub user: Option<String>,
}

impl ImageSettings {
    /// Build from the raw ENV/WORKDIR/USER entries an image config carries.
    pub(crate) fn from_parts(
        env: Vec<String>,
        workdir: Option<String>,
        user: Option<String>,
    ) -> Self {
        Self {
            env: env
                .into_iter()
                .map(|entry| match entry.split_once('=') {
                    Some((key, value)) => (key.to_string(), value.to_string()),
                    None => (entry, String::new()),
                })
                .collect(),
            workdir: workdir.filter(|workdir| !workdir.is_empty()),
            user: user.filter(|user| !user.is_empty()),
        }
    }
}

/// Format of the template's read-only lower: `ext4` is the single-layer ublk
/// rootfs, `erofs` is the smaller read-only image the pmem mode maps as its
/// virtio-pmem device.
#[derive(Clone, Copy, Debug, Default, PartialEq, Eq, Serialize, Deserialize, clap::ValueEnum)]
pub enum LowerFs {
    #[default]
    Ext4,
    Erofs,
}

impl LowerFs {
    pub fn name(&self) -> &'static str {
        match self {
            Self::Ext4 => "ext4",
            Self::Erofs => "erofs",
        }
    }

    /// File name the lower takes inside the template directory.
    pub fn backing_name(&self) -> &'static str {
        match self {
            Self::Ext4 => "rootfs.ext4",
            Self::Erofs => "rootfs.erofs",
        }
    }

    /// Extra OCI lower cache scope for format options that change the image.
    pub fn cache_suffix(&self) -> &'static str {
        match self {
            Self::Ext4 => "",
            Self::Erofs => "-noinline",
        }
    }
}

const fn default_disk_size() -> u64 {
    20 << 30
}

const fn default_fpr_order() -> u32 {
    6
}

impl TemplateMeta {
    /// Guest FPR policy shared by QEMU `-append` and Firecracker `boot_args`;
    /// the VMM balloon device only needs to offer the FPR feature bit.
    pub fn fpr_kernel_arg(&self) -> Option<String> {
        self.balloon
            .then(|| format!("page_reporting.page_reporting_order={}", self.fpr_order))
    }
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

    /// Script run on the extracted image rootfs (passed as $1) before
    /// formatting the lower; its path and content key the lower cache
    #[arg(long, conflicts_with = "rootfs")]
    pub customize: Option<PathBuf>,

    /// Format of the read-only lower built from the rootfs (default: erofs
    /// for pmem/daxfs, ext4 for ublk; daxfs stages mkdaxfs input through an
    /// uncompressed erofs image, so it never produces an ext4 rootfs)
    #[arg(long, value_enum)]
    pub lower: Option<LowerFs>,

    #[arg(long, value_enum, default_value_t = Mode::Pmem)]
    pub mode: Mode,

    /// Virtual machine monitor to boot and snapshot the template with
    #[arg(long, value_enum, default_value_t = Vmm::Qemu)]
    pub vmm: Vmm,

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

    /// Writable space per sandbox; sparse, so only content costs space.  For
    /// ublk templates, whose single-layer rootfs has no separate upper disk,
    /// this capacity is reserved inside the ext4 image itself.
    #[arg(long, default_value = "20G", value_parser = parse_size)]
    pub disk: u64,

    /// Put the upper in a second, writable virtio-pmem device (pmem only);
    /// the guest mounts it with `dax=always` under its overlayfs
    #[arg(long)]
    pub upper_pmem: bool,

    /// Map the daxfs split backing image as a shared read-only second
    /// virtio-pmem device instead of a ublk-backed virtio-blk disk; the guest
    /// mounts it with `backing_phys=`, bypassing guest page cache (daxfs only)
    #[arg(long)]
    pub backing_pmem: bool,

    /// Attach a virtio-balloon device with free page reporting capability so
    /// the guest kernel cmdline (`page_reporting.page_reporting_order`) can
    /// drive free page reporting on both QEMU and Firecracker
    #[arg(long)]
    pub balloon: bool,

    /// Free page reporting order (2^order 4 KiB pages per reported block;
    /// 6 = 256 KiB; must be <= kernel MAX_PAGE_ORDER 10)
    #[arg(long, default_value_t = 6)]
    pub fpr_order: u32,

    /// Writable overlay pool inside the daxfs region (copy-up of modified
    /// base files plus new files).  mkdaxfs defaults it to 64 MiB, which a
    /// single toolchain cache fill (`go clean -cache && go build`) overflows
    /// with ENOSPC — size it to the workload's write volume (daxfs only)
    #[arg(long, default_value = "64M", value_parser = parse_size)]
    pub overlay_pool: u64,

    /// Replace an existing template with the same name
    #[arg(long)]
    pub force: bool,

    /// Reuse an existing template when its recorded build arguments match
    /// and its snapshot is newer than the kernel, VMM and customize script
    #[arg(long)]
    pub if_fresh: bool,

    /// Print the outcome as one JSON object on stdout
    #[arg(long)]
    pub json: bool,
}

impl BuildArgs {
    pub fn lower_fs(&self) -> LowerFs {
        match self.mode {
            Mode::Ublk => LowerFs::Ext4,
            Mode::Pmem | Mode::Daxfs => LowerFs::Erofs,
        }
    }
}

#[derive(Args, Debug)]
pub struct DeleteArgs {
    /// Names of the templates to delete
    #[arg(value_name = "NAME", required = true)]
    pub names: Vec<String>,
}

/// Only what this particular template build actually uses.
pub fn check_tools(cfg: &Config, args: &BuildArgs) -> Result<()> {
    let mut items: Vec<(&str, &Path)> = Vec::new();
    if args.image.is_some() {
        items.push(("regctl", cfg.regctl.as_path()));
    }
    if args.lower_fs() == LowerFs::Erofs {
        items.push(("mkfs.erofs", cfg.mkfs_erofs.as_path()));
    }
    if args.mode == Mode::Daxfs {
        items.push(("mkdaxfs", cfg.mkdaxfs.as_path()));
    }
    match args.vmm {
        Vmm::Qemu => {
            let qemu = qemu_path_for(cfg, GuestArch::current());
            anyhow::ensure!(
                qemu.is_file(),
                "QEMU not found at {} (make qemu)",
                qemu.display()
            );
        }
        Vmm::Firecracker => anyhow::ensure!(
            cfg.firecracker.is_file(),
            "firecracker not found at {} (make firecracker)",
            cfg.firecracker.display()
        ),
    }
    for (what, path) in items {
        anyhow::ensure!(
            path.is_file(),
            "{what} not found at {} (run make artifacts or the matching script)",
            path.display()
        );
    }
    Ok(())
}

pub fn qemu_path_for(cfg: &Config, arch: GuestArch) -> PathBuf {
    let name = arch.qemu_binary();
    if cfg.qemu.file_name().and_then(OsStr::to_str) == Some(name) {
        cfg.qemu.clone()
    } else {
        cfg.qemu.with_file_name(name)
    }
}

fn mtime(path: &Path) -> Option<std::time::SystemTime> {
    std::fs::metadata(path).ok()?.modified().ok()
}

/// Snapshot newer than the guest kernel, the template's own VMM binary
/// (matching its recorded guest arch) and its customize script, if any.
pub fn snapshot_fresh(cfg: &Config, meta: &TemplateMeta) -> bool {
    let Some(snap) = mtime(&cfg.template(&meta.name).join(SNAPSHOT)) else {
        return false;
    };
    let vmm_bin = match meta.vmm {
        Vmm::Qemu => qemu_path_for(cfg, meta.arch),
        Vmm::Firecracker => cfg.firecracker.clone(),
    };
    let inputs_fresh = [Some(cfg.kernel.clone()), Some(vmm_bin)]
        .into_iter()
        .flatten()
        .all(|path| mtime(&path).is_some_and(|t| snap > t));
    if !inputs_fresh {
        return false;
    }
    let Some(build) = &meta.build else {
        return true;
    };
    for pair in build.argv.windows(2) {
        if pair[0] == "--customize" {
            let script = Path::new(&pair[1]);
            if !mtime(script).is_some_and(|t| snap > t) {
                return false;
            }
        }
    }
    true
}

/// An existing template can serve this `--if-fresh` build without work.
pub fn reusable(cfg: &Config, args: &BuildArgs) -> bool {
    if !exists(cfg, &args.name) {
        return false;
    }
    let Ok(meta) = load(cfg, &args.name) else {
        return false;
    };
    meta.build.as_ref().map(|b| b.argv.as_slice()) == Some(build_record(args).argv.as_slice())
        && snapshot_fresh(cfg, &meta)
}

pub fn print_build_result(name: &str, reused: bool, build_sec: f64, json: bool) {
    if json {
        println!(
            "{}",
            serde_json::json!({"name": name, "reused": reused, "build_sec": (build_sec * 1000.0).round() / 1000.0})
        );
    }
}

pub fn validate_build(args: &BuildArgs) -> Result<()> {
    validate_name(&args.name)?;
    anyhow::ensure!(
        args.memory.is_multiple_of(MIB) && args.memory >= 64 * MIB,
        "--memory must be a whole number of MiB, at least 64M"
    );
    anyhow::ensure!(
        args.mode != Mode::Pmem || args.lower != Some(LowerFs::Ext4),
        "pmem requires --lower erofs: the image itself becomes the pmem device"
    );
    anyhow::ensure!(
        args.mode != Mode::Ublk || args.lower != Some(LowerFs::Erofs),
        "ublk mounts the single-layer rootfs read-write; it needs --lower ext4"
    );
    if args.mode == Mode::Daxfs && args.lower == Some(LowerFs::Ext4) {
        warn!(
            "--lower ext4 is ignored for daxfs: mkdaxfs input is staged from an uncompressed erofs image"
        );
    }
    anyhow::ensure!(
        !args.upper_pmem || args.mode == Mode::Pmem,
        "--upper-pmem requires --mode pmem"
    );
    anyhow::ensure!(
        !args.backing_pmem || args.mode == Mode::Daxfs,
        "--backing-pmem requires --mode daxfs"
    );
    anyhow::ensure!(
        args.fpr_order <= 10,
        "--fpr-order must be <= 10 (kernel MAX_PAGE_ORDER)"
    );
    anyhow::ensure!(
        args.mode != Mode::Daxfs || args.overlay_pool.is_multiple_of(MIB),
        "--overlay-pool must be a whole number of MiB"
    );
    if args.accel == Accel::Kvm {
        anyhow::ensure!(Path::new("/dev/kvm").exists(), "--accel kvm needs /dev/kvm");
    }
    // Firecracker is a KVM-only VMM on both architectures.
    if args.vmm == Vmm::Firecracker {
        anyhow::ensure!(
            args.accel == Accel::Kvm,
            "firecracker needs --accel kvm (no TCG backend)"
        );
    }
    // x86_64 guests are KVM-only: the x86 kernel/QEMU pair is built for KVM
    // hardware, and TCG would only make sense for the aarch64 cross builds.
    anyhow::ensure!(
        GuestArch::current() != GuestArch::X86_64 || args.accel == Accel::Kvm,
        "x86_64 guests need --accel kvm"
    );
    Ok(())
}

/// Whole-bytes to the "--memory"-style flag value ("4G", "512M", bytes).
fn size_arg(bytes: u64) -> String {
    if bytes.is_multiple_of(1024 * MIB) {
        format!("{}G", bytes / (1024 * MIB))
    } else if bytes.is_multiple_of(MIB) {
        format!("{}M", bytes / MIB)
    } else {
        bytes.to_string()
    }
}

fn build_record(args: &BuildArgs) -> BuildRecord {
    fn push(argv: &mut Vec<String>, flag: &str, value: &str) {
        argv.push(flag.to_string());
        argv.push(value.to_string());
    }
    // The full subcommand path, so replaying the argv against the binary
    // works verbatim (scripts/rebuild-templates.sh).
    let mut argv = vec![
        "template".to_string(),
        "build".to_string(),
        "--name".to_string(),
        args.name.clone(),
        "--mode".to_string(),
        args.mode.name().to_string(),
        "--vmm".to_string(),
        args.vmm.name().to_string(),
        "--memory".to_string(),
        size_arg(args.memory),
        "--smp".to_string(),
        args.smp.to_string(),
        "--disk".to_string(),
        size_arg(args.disk),
        "--accel".to_string(),
        args.accel.name().to_string(),
        "--lower".to_string(),
        args.lower_fs().name().to_string(),
    ];
    if let Some(image) = &args.image {
        push(&mut argv, "--image", image);
    }
    if let Some(rootfs) = &args.rootfs {
        push(&mut argv, "--rootfs", &rootfs.display().to_string());
    }
    if let Some(customize) = &args.customize {
        push(&mut argv, "--customize", &customize.display().to_string());
    }
    for (key, value) in &args.env {
        push(&mut argv, "--env", &format!("{key}={value}"));
    }
    if args.upper_pmem {
        argv.push("--upper-pmem".to_string());
    }
    if args.backing_pmem {
        argv.push("--backing-pmem".to_string());
    }
    if args.balloon {
        argv.push("--balloon".to_string());
        push(&mut argv, "--fpr-order", &args.fpr_order.to_string());
    }
    if args.mode == Mode::Daxfs {
        push(&mut argv, "--overlay-pool", &size_arg(args.overlay_pool));
    }
    argv.push("--force".to_string());
    let source = match (&args.image, &args.rootfs) {
        (Some(image), _) => format!("image:{image}"),
        (_, Some(rootfs)) => format!("rootfs:{}", rootfs.display()),
        _ => "unknown".to_string(),
    };
    BuildRecord { argv, source }
}

fn template_meta(
    args: &BuildArgs,
    backing: PathBuf,
    backing_size: u64,
    daxfs_backing: Option<PathBuf>,
    daxfs_backing_size: u64,
    image: ImageSettings,
) -> Result<TemplateMeta> {
    Ok(TemplateMeta {
        name: args.name.clone(),
        mode: args.mode,
        vmm: args.vmm,
        memory_mib: u32::try_from(args.memory >> 20)?,
        smp: args.smp,
        accel: args.accel,
        cpu: match args.accel {
            Accel::Tcg => "max",
            Accel::Kvm => "host",
        }
        .to_string(),
        arch: GuestArch::current(),
        backing,
        lower_fs: args.lower_fs(),
        backing_size,
        daxfs_backing,
        rootfs_device: None,
        memory_device: None,
        disk: args.disk,
        upper_pmem: args.upper_pmem,
        balloon: args.balloon,
        fpr_order: args.fpr_order,
        backing_pmem: args.backing_pmem,
        daxfs_backing_size,
        image,
        build: Some(build_record(args)),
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
        remove(cfg, &args.name).await?;
    }
    // The template VM's sockets and logs live here, separate from the result.
    let scratch = dir.join("build");
    std::fs::create_dir_all(&scratch)?;

    let started = Instant::now();
    // The daxfs "lower" is the split image: the pmem region is what QEMU
    // maps, so it takes the backing slot in the template metadata.
    let backing = if args.mode == Mode::Daxfs {
        dir.join("region.raw")
    } else {
        dir.join(args.lower_fs().backing_name())
    };
    let daxfs_backing = (args.mode == Mode::Daxfs).then(|| dir.join("backing.img"));
    // The single-layer ublk rootfs has no separate upper disk: its writable
    // `--disk` capacity is baked into the ext4 image.  Scope the OCI lower
    // cache by mode (and, for ublk, by disk size) so a lower built for one
    // mode is never reused where its size would be wrong.
    let (lower_extra, cache_scope) = match args.mode {
        Mode::Ublk => (args.disk, format!("{}-{}", args.mode.name(), args.disk)),
        // daxfs consumes the same uncompressed EROFS tree as pmem; sharing
        // its cache scope avoids storing a second multi-GiB copy of the
        // rootfs next to the split backing.
        Mode::Daxfs => (
            0,
            format!("{}{}", Mode::Pmem.name(), LowerFs::Erofs.cache_suffix()),
        ),
        Mode::Pmem => (
            0,
            format!("{}{}", args.mode.name(), args.lower_fs().cache_suffix()),
        ),
    };
    // daxfs --image builds (or reuses) an uncompressed EROFS lower and feeds
    // mkdaxfs from a read-only loop mount of it, so a multi-GiB rootfs is
    // never unpacked a second time alongside the split backing it produces.
    let daxfs_erofs =
        (args.mode == Mode::Daxfs && args.image.is_some()).then(|| scratch.join("lower.erofs"));
    let lower_dest = daxfs_erofs.as_deref().unwrap_or(&backing);
    let (rootfs, mut image) = match (&args.image, &args.rootfs) {
        (Some(image), _) => {
            // regctl pulls the image; oci.rs applies the layers, formats the
            // lower (cached by manifest digest) and links it into `lower_dest`.
            // The unpacked tree stays in the scratch, unless the cached lower
            // made the extraction unnecessary.
            let source = oci::convert_image_to_lower(
                cfg,
                image,
                &scratch,
                lower_dest,
                oci::LowerOptions {
                    format: args.lower_fs(),
                    extra: lower_extra,
                    cache_scope: &cache_scope,
                    customize: args.customize.as_deref(),
                },
            )
            .await?;
            (source.tree, source.settings)
        }
        (None, Some(rootfs)) => (Some(rootfs.canonicalize()?), ImageSettings::default()),
        (None, None) => bail!("pass --image or --rootfs"),
    };
    image.env.extend(args.env.clone());
    // The tree is absent on a lower cache hit; the cached image was built
    // from it, so there is nothing left to check.
    if let Some(rootfs) = &rootfs {
        anyhow::ensure!(
            rootfs.is_dir(),
            "rootfs {} is not a directory",
            rootfs.display()
        );
        match ["init", "sbin/init", "bin/init", "bin/sh"]
            .iter()
            .find(|init| rootfs.join(init).symlink_metadata().is_ok())
        {
            // The order guest/initramfs/pivot-init tries them.
            Some(init) => info!("image init: /{init}"),
            None => warn!("no /init, /sbin/init, /bin/init or /bin/sh in the rootfs"),
        }
    }

    // The OCI path already built and linked the lower; a `--rootfs` input is
    // formatted here, uncached.
    if args.image.is_none() && args.mode != Mode::Daxfs {
        oci::format_lower(
            cfg,
            args.lower_fs(),
            rootfs.as_deref().unwrap(),
            &backing,
            lower_extra,
        )
        .await?;
    }
    // The pmem backend maps the image as device RAM: pad it to PMEM_ALIGN and
    // record the exact size so every sandbox maps the same amount.  The daxfs
    // region is sized for PMEM_ALIGN at mkfs time.
    let backing_size = match args.mode {
        Mode::Pmem => pad_for_pmem(&backing)?,
        Mode::Daxfs => {
            let target = daxfs_backing.as_ref().unwrap();
            if let Some(erofs) = &daxfs_erofs {
                // The customized tree is already packed in `erofs`; drop the
                // staging extraction before mkdaxfs writes the split backing.
                if let Some(staging) = &rootfs {
                    std::fs::remove_dir_all(staging)?;
                }
                let mnt = scratch.join("lower");
                std::fs::create_dir_all(&mnt)?;
                mount_lower(erofs, &mnt).await?;
                let result = format_daxfs_split(
                    cfg,
                    &mnt,
                    &backing,
                    target,
                    args.backing_pmem,
                    args.overlay_pool,
                )
                .await;
                let unmounted = overlay::umount(&mnt);
                result?;
                unmounted?;
            } else {
                format_daxfs_split(
                    cfg,
                    rootfs.as_deref().unwrap(),
                    &backing,
                    target,
                    args.backing_pmem,
                    args.overlay_pool,
                )
                .await?;
            }
            pad_for_pmem(&backing)?
        }
        _ => 0,
    };
    let daxfs_backing_size = if args.mode == Mode::Daxfs && args.backing_pmem {
        pad_for_pmem(daxfs_backing.as_ref().unwrap())?
    } else {
        0
    };
    info!(
        "rootfs ready in {:.1}s ({} mode, {} lower)",
        started.elapsed().as_secs_f64(),
        args.mode.name(),
        args.lower_fs().name()
    );

    let meta = template_meta(
        args,
        backing,
        backing_size,
        daxfs_backing,
        daxfs_backing_size,
        image,
    )?;
    let snapshot = dir.join(SNAPSHOT);
    let memory = dir.join(MEMORY);
    std::fs::File::create(&memory)?.set_len(args.memory)?;
    let built = async {
        let mut devices = Vec::new();
        let root = match meta.mode {
            Mode::Ublk => {
                // The template VM carries the same single-layer COW root a
                // sandbox gets; the snapshot is taken at the gate, before
                // the guest ever mounts it.
                let device = ublk::create_rootfs_cow(cfg, &scratch, &meta.backing).await?;
                let path = device.path();
                devices.push(device);
                Root::Ublk { device: path }
            }
            Mode::Pmem => {
                let upper = if meta.upper_pmem {
                    // The template VM maps the pristine upper as its second
                    // pmem device; sandboxes get their own freshly formatted
                    // file with the same size.
                    ublk::create_pmem_upper(&scratch, meta.disk).await?
                } else {
                    let (upper, device) = ublk::create_upper(cfg, &scratch, meta.disk).await?;
                    devices.push(device);
                    upper
                };
                Root::Pmem {
                    lower: dir.join(args.lower_fs().backing_name()),
                    upper,
                }
            }
            Mode::Daxfs => {
                // The template VM maps the pristine files directly: the gate
                // snapshot is taken before the guest mounts the rootfs, so no
                // ublk device is needed here.  Sandboxes attach the shared
                // regions through the ublk pool and get a COW overlay.
                let backing = meta
                    .daxfs_backing
                    .as_ref()
                    .expect("daxfs meta has a backing");
                let path = if meta.backing_pmem {
                    backing.clone()
                } else {
                    let device = ublk::create_readonly_loop(cfg, backing).await?;
                    let path = device.path();
                    devices.push(device);
                    path
                };
                Root::Daxfs {
                    region: meta.backing.clone(),
                    backing: path,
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
                shared_devices: Vec::new(),
                incoming: false,
            },
        )
        .await?;
        let captured = async {
            vm.wait_ready(GATE_READY, Duration::from_secs(600)).await?;
            vm.snapshot(&snapshot).await
        }
        .await;
        vm.shutdown(cfg).await;
        captured?;
        std::fs::OpenOptions::new()
            .write(true)
            .open(&memory)?
            .sync_all()?;
        Ok::<_, anyhow::Error>(())
    }
    .await;
    if let Err(error) = built {
        let diagnosis = diagnose(&scratch);
        let _ = release_shared(cfg, &dir, Some(&meta)).await;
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

/// Read-only loop mount of the uncompressed EROFS lower a daxfs `--image`
/// build feeds to mkdaxfs; the image itself is never mounted for pmem.
async fn mount_lower(image: &Path, lower: &Path) -> Result<()> {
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

/// Build a daxfs split image from a rootfs tree: superblock, base metadata,
/// overlay and pcache land in `region` (the writable virtio-pmem device),
/// file data in `backing` (the shared read-only disk).  Without `-s`,
/// mkdaxfs sizes `region` to the exact metadata + overlay + pcache layout;
/// with `backing_pmem`, guest base reads bypass the pcache entirely, so a
/// modest 64 MiB pcache (for the host mount) avoids multi-GiB auto-sized
/// slot arrays on large rootfs trees.  `region` is then padded to
/// PMEM_ALIGN for shared FS-DAX vmemmap; returns its padded size.
async fn format_daxfs_split(
    cfg: &Config,
    rootfs: &Path,
    region: &Path,
    backing: &Path,
    backing_pmem: bool,
    overlay_pool: u64,
) -> Result<u64> {
    anyhow::ensure!(
        cfg.mkdaxfs.is_file(),
        "mkdaxfs not found at {} (run make daxfs or scripts/build-mkdaxfs.sh)",
        cfg.mkdaxfs.display()
    );
    std::fs::File::create(region)?;
    let pool = overlay_pool.to_string();
    let mut args = vec![
        OsStr::new("-d"),
        rootfs.as_os_str(),
        OsStr::new("-D"),
        region.as_os_str(),
    ];
    if backing_pmem {
        args.extend([OsStr::new("-C"), OsStr::new("16384")]);
    }
    if overlay_pool != 0 {
        args.extend([OsStr::new("-O"), OsStr::new(&pool)]);
    }
    args.extend([OsStr::new("-o"), backing.as_os_str()]);
    util::run(&cfg.mkdaxfs, &args).await?;
    anyhow::ensure!(
        backing.is_file() && backing.metadata()?.len() > 0,
        "mkdaxfs produced no backing file at {}",
        backing.display()
    );
    pad_for_pmem(region)
}

/// Pad the lower image up to the next [`PMEM_ALIGN`] boundary and return its
/// new size.  The pmem backend maps the image as device RAM and a read-only
/// mapping cannot be resized by QEMU afterwards; the 128 MiB alignment also
/// lets the guest register shared FS-DAX vmemmap metadata instead of
/// allocating a full struct page array per PFN.  A cache-hit lower is
/// hard-linked into the OCI cache, so padding always works on a private copy
/// when the inode is shared.
fn pad_for_pmem(backing: &Path) -> Result<u64> {
    use std::os::unix::fs::MetadataExt;
    let metadata = std::fs::metadata(backing)?;
    let len = metadata.len();
    let rounded = len.div_ceil(PMEM_ALIGN) * PMEM_ALIGN;
    if rounded != len {
        if metadata.nlink() > 1 {
            let copy = backing.with_extension("pad");
            std::fs::copy(backing, &copy)
                .with_context(|| format!("copy {} for padding", backing.display()))?;
            std::fs::rename(&copy, backing)?;
        }
        let file = std::fs::OpenOptions::new()
            .write(true)
            .open(backing)
            .with_context(|| format!("open {} for padding", backing.display()))?;
        file.set_len(rounded)?;
        file.sync_all()?;
    }
    Ok(rounded)
}

/// Delete legacy template-owned ublk devices and unmount its ext4 lower.
async fn release_shared(cfg: &Config, dir: &Path, meta: Option<&TemplateMeta>) -> Result<()> {
    for id in meta
        .into_iter()
        .flat_map(|meta| [meta.rootfs_device, meta.memory_device])
        .flatten()
    {
        ublk::delete(cfg, id).await?;
    }
    overlay::umount(&dir.join("lower"))?;
    // An interrupted daxfs --image build may still hold its read-only
    // scratch loop mount; release it so --force can remove the directory.
    overlay::umount(&dir.join("build/lower"))?;
    Ok(())
}

/// `K=V`
pub(crate) fn parse_env(spec: &str) -> Result<(String, String)> {
    let (key, value) = spec
        .split_once('=')
        .with_context(|| format!("environment variable '{spec}', expected K=V"))?;
    anyhow::ensure!(!key.is_empty(), "invalid environment variable '{spec}'");
    Ok((key.to_string(), value.to_string()))
}

pub fn list(cfg: &Config, json: bool) -> Result<()> {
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
    let mut rows = Vec::new();
    let mut table_rows = Vec::new();
    let mut listed = 0;
    for name in &names {
        // A leftover of an interrupted or ancient build must not hide the
        // rest; it stays deletable.
        let meta = match load(cfg, name) {
            Ok(meta) => meta,
            Err(error) => {
                warn!("skipping template '{name}': {error:#}");
                continue;
            }
        };
        let snapshot = match std::fs::metadata(cfg.template(name).join(SNAPSHOT)) {
            Ok(metadata) => metadata.len(),
            Err(_) => {
                warn!("skipping template '{name}': has no {SNAPSHOT}");
                continue;
            }
        };
        if json {
            rows.push(serde_json::json!({
                "name": meta.name,
                "mode": meta.mode.name(),
                "vmm": meta.vmm.name(),
                "arch": meta.arch,
                "lower_fs": meta.lower_fs.name(),
                "memory_mib": meta.memory_mib,
                "smp": meta.smp,
                "disk": meta.disk,
                "accel": meta.accel.name(),
                "backing_pmem": meta.backing_pmem,
                "upper_pmem": meta.upper_pmem,
                "balloon": meta.balloon,
                "fpr_order": meta.fpr_order,
                "snapshot_bytes": snapshot,
                "fresh": snapshot_fresh(cfg, &meta),
                "has_build_record": meta.build.is_some(),
                "build": &meta.build,
            }));
        } else {
            table_rows.push(vec![
                meta.name.clone(),
                meta.mode.name().to_string(),
                match meta.vmm {
                    Vmm::Firecracker => "fc",
                    other => other.name(),
                }
                .to_string(),
                meta.memory_mib.to_string(),
                meta.smp.to_string(),
                meta.accel.name().to_string(),
                if meta.balloon {
                    meta.fpr_order.to_string()
                } else {
                    "-".to_string()
                },
                (snapshot >> 20).to_string(),
                if snapshot_fresh(cfg, &meta) {
                    "yes"
                } else {
                    "no"
                }
                .to_string(),
            ]);
        }
        listed += 1;
    }
    if json {
        println!("{}", serde_json::to_string_pretty(&rows)?);
    } else if names.is_empty() {
        println!("no templates in {}", cfg.templates().display());
    } else if listed == 0 {
        println!(
            "no usable templates in {} (see warnings above)",
            cfg.templates().display()
        );
    } else {
        print!(
            "{}",
            table(
                &[
                    "NAME", "MODE", "VMM", "MEM", "SMP", "ACCEL", "FPR", "SNAP", "FRESH",
                ],
                &table_rows,
                &[3, 4, 6, 7],
            )
        );
    }
    Ok(())
}

/// Fixed-width table sized to its widest cell; `right` lists 0-based columns
/// aligned right (numeric). Lines have no trailing blanks.
fn table(headers: &[&str], rows: &[Vec<String>], right: &[usize]) -> String {
    let mut widths: Vec<usize> = headers.iter().map(|h| h.len()).collect();
    for row in rows {
        for (i, cell) in row.iter().enumerate().take(widths.len()) {
            widths[i] = widths[i].max(cell.len());
        }
    }
    let mut out = String::new();
    let format_row = |cells: Vec<String>| -> String {
        let mut line = String::new();
        for (i, cell) in cells.iter().enumerate() {
            if i > 0 {
                line.push_str("  ");
            }
            if right.contains(&i) {
                line.push_str(&format!("{:>w$}", cell, w = widths[i]));
            } else {
                line.push_str(&format!("{:<w$}", cell, w = widths[i]));
            }
        }
        while line.ends_with(' ') {
            line.pop();
        }
        line.push('\n');
        line
    };
    out.push_str(&format_row(headers.iter().map(|h| h.to_string()).collect()));
    for row in rows {
        out.push_str(&format_row(row.clone()));
    }
    out
}

/// Delete templates together with what they hold: the ublk devices they share
/// with their sandboxes, their ext4 mount, then the directory.
pub async fn delete(cfg: &Config, names: &[String]) -> Result<()> {
    let mut failed = 0;
    for name in names {
        if let Err(error) = remove(cfg, name).await {
            error!("deleting template '{name}': {error:#}");
            failed += 1;
        }
    }
    anyhow::ensure!(
        failed == 0,
        "failed to delete {failed} of {} templates",
        names.len()
    );
    Ok(())
}

async fn remove(cfg: &Config, name: &str) -> Result<()> {
    validate_name(name)?;
    let dir = cfg.template(name);
    anyhow::ensure!(dir.is_dir(), "not found in {}", cfg.templates().display());
    // meta.json is written last, so an interrupted build leaves a directory without it.
    let meta = match load(cfg, name) {
        Ok(meta) => Some(meta),
        Err(_) => {
            warn!(
                "template '{name}' has no readable {META}; a device of an interrupted build may remain, see `ublk list`"
            );
            None
        }
    };
    let runtime_devices = match meta.as_ref() {
        Some(meta)
            if meta.vmm == Vmm::Firecracker || meta.mode == Mode::Ublk || meta.backing_pmem =>
        {
            runtime_device_ids(cfg, &dir, meta).await?
        }
        _ => Vec::new(),
    };
    if let Some(meta) = &meta {
        let users = users_with_devices(&dir, meta, &runtime_devices);
        anyhow::ensure!(
            users.is_empty(),
            "in use by {}; delete its sandboxes first (asdax sandbox list --template {name})",
            users
                .iter()
                .map(|(pid, program)| format!("{program} ({pid})"))
                .collect::<Vec<_>>()
                .join(", ")
        );
    }
    release_shared(cfg, &dir, meta.as_ref())
        .await
        .with_context(|| format!("release what template '{name}' holds"))?;
    for id in runtime_devices {
        ublk::delete(cfg, id).await?;
    }
    std::fs::remove_dir_all(&dir).with_context(|| format!("remove {}", dir.display()))?;
    info!("template '{name}' deleted");
    Ok(())
}

async fn runtime_device_ids(cfg: &Config, dir: &Path, meta: &TemplateMeta) -> Result<Vec<u32>> {
    let backing = meta.backing.canonicalize().unwrap_or(meta.backing.clone());
    let memory = dir.join(MEMORY);
    let memory = memory.canonicalize().unwrap_or(memory);
    let daxfs_backing = meta
        .daxfs_backing
        .as_ref()
        .and_then(|path| path.canonicalize().ok());
    Ok(ublk::loop_devices(cfg)
        .await?
        .into_iter()
        .filter(|device| {
            device.backing == backing
                || device.backing == memory
                || daxfs_backing.as_ref() == Some(&device.backing)
        })
        .map(|device| device.id)
        .collect())
}

/// The processes that still use the template, as PID and program.  Deleting
/// it under them takes the root filesystem or the memory of their sandboxes
/// away.
#[cfg(test)]
fn users(dir: &Path, meta: &TemplateMeta) -> Vec<(u32, String)> {
    users_with_devices(dir, meta, &[])
}

fn users_with_devices(
    dir: &Path,
    meta: &TemplateMeta,
    runtime_devices: &[u32],
) -> Vec<(u32, String)> {
    let Ok(dir) = dir.canonicalize() else {
        return Vec::new();
    };
    let mut devices: Vec<PathBuf> = [meta.rootfs_device, meta.memory_device]
        .into_iter()
        .flatten()
        .chain(runtime_devices.iter().copied())
        .map(ublk::device_path)
        .collect();
    // A pmem sandbox names the shared image as the mem-path of its pmem
    // backend. Ublk sandboxes are found through the pool's device paths;
    // daxfs sandboxes only see their region copy.  A daxfs template with
    // --backing-pmem has its backing image mapped by every sandbox VMM.
    if meta.mode == Mode::Pmem {
        devices.push(meta.backing.clone());
    }
    if meta.backing_pmem
        && let Some(daxfs_backing) = &meta.daxfs_backing
    {
        devices.push(daxfs_backing.clone());
    }
    // Firecracker receives device paths over its API socket rather than on
    // its command line, so it is matched by its open files and mappings.
    let memory = dir.join(MEMORY);
    let mut users = Vec::new();
    for entry in std::fs::read_dir("/proc").into_iter().flatten().flatten() {
        let Some(pid) = entry
            .file_name()
            .to_str()
            .and_then(|name| name.parse().ok())
        else {
            continue;
        };
        let cmdline = std::fs::read(entry.path().join("cmdline")).unwrap_or_default();
        let used = uses(&cmdline, &entry.path(), &dir, &devices)
            || (meta.vmm == Vmm::Firecracker
                && opens_files(&entry.path(), &dir, &memory, &devices));
        if used {
            users.push((pid, program(&cmdline)));
        }
    }
    users.sort_unstable();
    users
}

/// Whether a process holds an open descriptor or mapping of the template's
/// memory, backing images, or runtime ublk devices.
fn opens_files(proc: &Path, dir: &Path, memory: &Path, devices: &[PathBuf]) -> bool {
    let matches = |path: &Path| {
        let path = path.canonicalize().unwrap_or_else(|_| path.to_path_buf());
        path.starts_with(dir) || path == memory || devices.iter().any(|device| path == *device)
    };
    for entry in std::fs::read_dir(proc.join("fd"))
        .into_iter()
        .flatten()
        .flatten()
    {
        if let Ok(target) = std::fs::read_link(entry.path())
            && matches(&target)
        {
            return true;
        }
    }
    if let Ok(maps) = std::fs::read_to_string(proc.join("maps")) {
        for line in maps.lines() {
            if let Some(path) = line.split_whitespace().nth(5)
                && !path.starts_with('[')
                && matches(Path::new(path.strip_suffix(" (deleted)").unwrap_or(path)))
            {
                return true;
            }
        }
    }
    false
}

/// How a process calls itself: the last component of its first argument.
fn program(cmdline: &[u8]) -> String {
    let first = cmdline.split(|byte| *byte == 0).next().unwrap_or_default();
    Path::new(OsStr::from_bytes(first))
        .file_name()
        .map(|name| name.to_string_lossy().into_owned())
        .unwrap_or_default()
}

/// Whether the process in `/proc/<pid>` names the template on its command
/// line: a sandbox's QEMU opens the devices a ublk template shares, while the
/// central ublk daemon reads `memory.raw` from the template directory.
fn uses(cmdline: &[u8], proc: &Path, dir: &Path, devices: &[PathBuf]) -> bool {
    let args: Vec<&[u8]> = cmdline.split(|byte| *byte == 0).collect();
    args.iter().enumerate().any(|(i, arg)| {
        devices.iter().any(|device| opens(arg, device))
            || *arg == b"--origin"
                && args[i + 1..]
                    .first()
                    .and_then(|path| argument(proc, path))
                    .is_some_and(|path| path.starts_with(dir))
    })
}

/// Whether one of QEMU's options names `device`:
/// `-drive file=/dev/ublkb7,...` or `memory-backend-file,...,mem-path=/dev/ublkb7,...`.
fn opens(arg: &[u8], device: &Path) -> bool {
    let device = device.as_os_str().as_bytes();
    arg.windows(device.len()).enumerate().any(|(i, window)| {
        window == device
            && arg[i + device.len()..]
                .first()
                .is_none_or(|next| *next == b',')
    })
}

/// What the process names with `path`, resolved the way the kernel would:
/// relative to its working directory.
fn argument(proc: &Path, path: &[u8]) -> Option<PathBuf> {
    std::fs::canonicalize(proc.join("cwd").join(OsStr::from_bytes(path))).ok()
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::process::Stdio;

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
    fn converts_image_config_settings() {
        let image = ImageSettings::from_parts(
            vec!["PATH=/usr/bin".into(), "EMPTY".into()],
            String::new().into(),
            Some("root".into()),
        );

        assert_eq!(image.env.get("PATH").map(String::as_str), Some("/usr/bin"));
        assert_eq!(image.env.get("EMPTY").map(String::as_str), Some(""));
        assert_eq!(image.workdir, None);
        assert_eq!(image.user.as_deref(), Some("root"));
    }

    #[test]
    fn pads_pmem_lower_to_shared_vmemmap_alignment() {
        let root = temp_root("pmem-pad");
        let backing = root.join("rootfs.erofs");
        std::fs::write(&backing, vec![0u8; (3 << 20) + 1]).unwrap();
        assert_eq!(pad_for_pmem(&backing).unwrap(), PMEM_ALIGN);
        assert_eq!(std::fs::metadata(&backing).unwrap().len(), PMEM_ALIGN);

        std::fs::write(&backing, vec![0u8; PMEM_ALIGN as usize + 1]).unwrap();
        assert_eq!(pad_for_pmem(&backing).unwrap(), 2 * PMEM_ALIGN);

        std::fs::remove_dir_all(root).unwrap();
    }

    #[test]
    fn scopes_erofs_lower_cache_apart_from_ext4() {
        assert_eq!(LowerFs::Ext4.cache_suffix(), "");
        assert_ne!(LowerFs::Erofs.cache_suffix(), "");
    }

    fn build_args(mode: Mode, lower: Option<LowerFs>) -> BuildArgs {
        BuildArgs {
            balloon: false,
            fpr_order: 6,
            name: "test-lower".into(),
            image: Some("registry.example/osworld:latest".into()),
            rootfs: None,
            customize: None,
            lower,
            mode,
            vmm: Vmm::Qemu,
            memory: 4 << 30,
            smp: 2,
            accel: if GuestArch::current() == GuestArch::X86_64 {
                Accel::Kvm
            } else {
                Accel::Tcg
            },
            env: Vec::new(),
            disk: 8 << 30,
            upper_pmem: false,
            backing_pmem: mode == Mode::Daxfs,
            overlay_pool: 64 << 20,
            force: false,
            if_fresh: false,
            json: false,
        }
    }

    #[test]
    fn daxfs_accepts_oci_image_with_backing_pmem() {
        let args = build_args(Mode::Daxfs, Some(LowerFs::Ext4));
        validate_build(&args).unwrap();
        assert_eq!(args.lower_fs(), LowerFs::Erofs);
        let record = build_record(&args);
        let pos = record.argv.iter().position(|a| a == "--lower").unwrap();
        assert_eq!(record.argv[pos + 1], "erofs");
    }

    #[test]
    fn lower_defaults_and_validation_follow_mode() {
        assert_eq!(build_args(Mode::Pmem, None).lower_fs(), LowerFs::Erofs);
        assert_eq!(build_args(Mode::Daxfs, None).lower_fs(), LowerFs::Erofs);
        assert_eq!(build_args(Mode::Ublk, None).lower_fs(), LowerFs::Ext4);
        assert!(validate_build(&build_args(Mode::Pmem, Some(LowerFs::Ext4))).is_err());
        assert!(validate_build(&build_args(Mode::Ublk, Some(LowerFs::Erofs))).is_err());
        assert!(validate_build(&build_args(Mode::Pmem, None)).is_ok());
        assert!(validate_build(&build_args(Mode::Ublk, None)).is_ok());
    }

    /// x86_64 guests refuse TCG: that combination is reserved for the
    /// aarch64 cross-TCG flow.
    #[test]
    fn x86_64_guests_reject_tcg() {
        if GuestArch::current() != GuestArch::X86_64 {
            return;
        }
        let args = BuildArgs {
            name: "no-tcg".into(),
            image: None,
            rootfs: Some("/tmp/rootfs".into()),
            customize: None,
            lower: None,
            mode: Mode::Ublk,
            vmm: Vmm::Qemu,
            memory: 1 << 30,
            smp: 2,
            accel: Accel::Tcg,
            env: Vec::new(),
            disk: 8 << 30,
            upper_pmem: false,
            balloon: false,
            fpr_order: 6,
            backing_pmem: false,
            overlay_pool: 64 << 20,
            force: false,
            if_fresh: false,
            json: false,
        };
        let err = validate_build(&args).unwrap_err();
        assert!(err.to_string().contains("--accel kvm"));
    }

    /// Templates built before `lower_fs` existed keep loading as ext4.
    #[test]
    fn old_template_meta_defaults_to_ext4() {
        let meta: TemplateMeta = serde_json::from_str(
            r#"{"name":"base","mode":"ublk","window":0,"memory_mib":1024,"smp":2,
                "accel":"tcg","cpu":"max","backing":"/state/templates/base/rootfs.ext4",
                "disk":21474836480,"image":{"env":{}}}"#,
        )
        .unwrap();
        assert_eq!(meta.lower_fs, LowerFs::Ext4);
        assert_eq!(meta.vmm, Vmm::Qemu);
    }

    /// Firecracker has no TCG backend on either architecture.
    #[test]
    fn firecracker_rejects_tcg() {
        let args = BuildArgs {
            name: "fc-no-tcg".into(),
            image: None,
            rootfs: Some("/tmp/rootfs".into()),
            customize: None,
            lower: None,
            mode: Mode::Pmem,
            vmm: Vmm::Firecracker,
            memory: 1 << 30,
            smp: 2,
            accel: Accel::Tcg,
            env: Vec::new(),
            disk: 8 << 30,
            upper_pmem: false,
            balloon: false,
            fpr_order: 6,
            backing_pmem: false,
            overlay_pool: 64 << 20,
            force: false,
            if_fresh: false,
            json: false,
        };
        let err = validate_build(&args).unwrap_err();
        assert!(err.to_string().contains("firecracker needs --accel kvm"));
    }

    /// A Firecracker process names its devices through the API socket, so
    /// template users are found through open file descriptors instead.
    #[test]
    fn finds_firecracker_users_by_open_descriptors() {
        let root = temp_root("fc-users").canonicalize().unwrap();
        let dir = root.join("base");
        std::fs::create_dir_all(&dir).unwrap();
        let image = dir.join("rootfs.erofs");
        std::fs::write(&image, b"erofs").unwrap();
        let mut child = std::process::Command::new("sh")
            .args(["-c", "exec 9<\"$1\"; read never", "sh"])
            .arg(&image)
            .stdin(Stdio::piped())
            .spawn()
            .unwrap();
        let proc = PathBuf::from(format!("/proc/{}", child.id()));
        let mut users = false;
        for _ in 0..100 {
            if opens_files(&proc, &dir, &dir.join(MEMORY), &[]) {
                users = true;
                break;
            }
            std::thread::sleep(Duration::from_millis(10));
        }
        let _ = child.kill();
        let _ = child.wait();
        assert!(users);
        std::fs::remove_dir_all(root).unwrap();
    }

    #[test]
    fn reuse_requires_matching_argv_and_fresh_inputs() {
        let root = temp_root("reuse");
        let mut cfg = crate::config::test_config(root.to_str().unwrap());
        cfg.kernel = root.join("Image");
        cfg.firecracker = root.join("firecracker");
        std::fs::create_dir_all(root.join("bin")).unwrap();
        cfg.qemu = root.join("bin").join("qemu-system-x86_64");
        for p in [&cfg.kernel, &cfg.qemu] {
            std::fs::write(p, b"bin").unwrap();
            let old = std::time::SystemTime::UNIX_EPOCH + Duration::from_secs(100);
            std::fs::File::options()
                .write(true)
                .open(p)
                .unwrap()
                .set_times(std::fs::FileTimes::new().set_modified(old))
                .unwrap();
        }

        let mut args = build_args(Mode::Pmem, None);
        args.accel = Accel::Kvm;
        args.name = "base".into();
        let tdir = cfg.template("base");
        std::fs::create_dir_all(&tdir).unwrap();
        std::fs::write(tdir.join(MEMORY), b"").unwrap();
        std::fs::write(tdir.join(SNAPSHOT), b"snap").unwrap();
        let meta = template_meta(
            &args,
            tdir.join("rootfs.erofs"),
            0,
            None,
            0,
            ImageSettings::default(),
        )
        .unwrap();
        std::fs::write(tdir.join(META), serde_json::to_vec(&meta).unwrap()).unwrap();

        assert!(reusable(&cfg, &args));

        // Same name, different parameter (upper_pmem) must not be reused.
        let mut other = build_args(Mode::Pmem, None);
        other.accel = Accel::Kvm;
        other.name = "base".into();
        other.upper_pmem = true;
        assert!(!reusable(&cfg, &other));

        // Kernel newer than snapshot -> stale.
        let now = std::time::SystemTime::now();
        std::fs::File::options()
            .write(true)
            .open(&cfg.kernel)
            .unwrap()
            .set_times(std::fs::FileTimes::new().set_modified(now))
            .unwrap();
        assert!(!snapshot_fresh(&cfg, &meta));
        assert!(!reusable(&cfg, &args));

        // Correct arch QEMU binary is resolved from cfg.qemu's directory.
        assert_eq!(
            qemu_path_for(&cfg, GuestArch::Aarch64),
            root.join("bin/qemu-system-aarch64")
        );
        std::fs::remove_dir_all(root).unwrap();
    }

    /// A template with an unreadable meta or no snapshot is skipped with a
    /// warning; the rest of the list still shows.
    #[test]
    fn lists_broken_templates_without_failing() {
        let root = temp_root("list");
        let cfg = crate::config::test_config(root.to_str().unwrap());
        std::fs::create_dir_all(cfg.template("broken")).unwrap();
        std::fs::write(cfg.template("broken").join(META), b"{not json").unwrap();
        std::fs::create_dir_all(cfg.template("no-snapshot")).unwrap();
        std::fs::write(cfg.template("no-snapshot").join(META), b"{}").unwrap();

        list(&cfg, false).unwrap();
        list(&cfg, true).unwrap();

        std::fs::remove_dir_all(root).unwrap();
    }

    #[test]
    fn table_aligns_long_names_and_right_aligns_numbers() {
        let headers = ["NAME", "MODE", "MEM (MIB)"];
        let rows = vec![
            vec!["short".to_string(), "pmem".to_string(), "1024".to_string()],
            vec![
                "a-very-long-template-name-0123456789".to_string(),
                "daxfs".to_string(),
                "4096".to_string(),
            ],
        ];
        let expected = [
            "NAME                                  MODE   MEM (MIB)",
            "short                                 pmem        1024",
            "a-very-long-template-name-0123456789  daxfs       4096",
        ]
        .join("\n")
            + "\n";
        assert_eq!(table(&headers, &rows, &[2]), expected);
    }

    /// A shell blocked on stdin with `flag path` on its command line, stopped
    /// when dropped.
    struct Running(std::process::Child);

    impl Running {
        fn spawn(flag: &str, path: impl AsRef<std::ffi::OsStr>) -> Self {
            let child = std::process::Command::new("sh")
                .args(["-c", "read never", flag])
                .arg(path)
                .stdin(Stdio::piped())
                .spawn()
                .unwrap();
            Self(child)
        }
    }

    impl Drop for Running {
        fn drop(&mut self) {
            let _ = self.0.kill();
            let _ = self.0.wait();
        }
    }

    fn temp_root(tag: &str) -> PathBuf {
        let root = std::env::temp_dir().join(format!("asdax-{tag}-test-{}", uuid::Uuid::new_v4()));
        std::fs::create_dir_all(&root).unwrap();
        root
    }

    fn meta() -> TemplateMeta {
        TemplateMeta {
            name: "base".into(),
            mode: Mode::Pmem,
            vmm: Vmm::Qemu,
            memory_mib: 1024,
            smp: 2,
            accel: Accel::Tcg,
            cpu: "max".into(),
            arch: GuestArch::Aarch64,
            backing: "/state/templates/base/rootfs.ext4".into(),
            lower_fs: LowerFs::Ext4,
            backing_size: 0,
            rootfs_device: None,
            memory_device: None,
            disk: 20 << 30,
            upper_pmem: false,
            balloon: false,
            fpr_order: 6,
            backing_pmem: false,
            daxfs_backing: None,
            daxfs_backing_size: 0,
            image: ImageSettings::default(),
            build: None,
        }
    }

    fn cmdline(args: &[&str]) -> Vec<u8> {
        args.iter()
            .flat_map(|arg| [arg.as_bytes(), &[0]].concat())
            .collect()
    }

    /// The backing image only counts as a user hint for pmem templates;
    /// ublk sandboxes are identified by their runtime device paths.
    #[test]
    fn counts_the_backing_image_as_a_user_only_for_pmem() {
        let root = temp_root("pmem-users").canonicalize().unwrap();
        let dir = root.join("base");
        std::fs::create_dir_all(&dir).unwrap();

        let mut meta = meta();
        meta.mode = Mode::Pmem;
        meta.backing = dir.join("rootfs.erofs");
        let image = dir.join("rootfs.erofs").display().to_string();

        // A pmem sandbox's QEMU maps the image as its pmem backend; the
        // template itself holds nothing of the sort.
        let sandbox = Running::spawn(
            "-object",
            format!("memory-backend-file,id=pmem,size=8192,mem-path={image},share=on,readonly=on"),
        );
        assert_eq!(users(&dir, &meta).len(), 1);
        drop(sandbox);

        // A loop daemon holding the backing alone is not a sandbox user.
        meta.mode = Mode::Ublk;
        let daemon = Running::spawn("-f", &image);
        assert_eq!(users(&dir, &meta), vec![]);

        drop(daemon);
        std::fs::remove_dir_all(root).unwrap();
    }

    #[test]
    fn matches_template_users_on_their_command_lines() {
        let root = temp_root("users").canonicalize().unwrap();
        for name in ["base", "base-v1"] {
            std::fs::create_dir_all(root.join(name)).unwrap();
        }
        std::fs::write(root.join("base").join(MEMORY), b"").unwrap();
        let dir = root.join("base");
        let path = |path: &Path| path.display().to_string();
        let here = Path::new("/proc/self");
        let no_devices = [];

        // The ublk daemon reading the template's memory.
        assert!(uses(
            &cmdline(&["asdax-ublk-daemon", "--origin", &path(&dir.join(MEMORY))]),
            here,
            &dir,
            &no_devices
        ));
        // Another template whose name extends this one's, and another flag.
        assert!(!uses(
            &cmdline(&[
                "asdax-ublk-daemon",
                "--origin",
                &path(&root.join("base-v1").join(MEMORY))
            ]),
            here,
            &dir,
            &no_devices
        ));
        assert!(!uses(
            &cmdline(&["asdax-ublk-daemon", "--cow", &path(&dir.join(MEMORY))]),
            here,
            &dir,
            &no_devices
        ));
        // Relative to the working directory of the process, as the kernel sees it.
        assert!(uses(
            &cmdline(&["--origin", "Cargo.toml"]),
            here,
            &std::env::current_dir().unwrap().canonicalize().unwrap(),
            &no_devices
        ));

        // The QEMU of a sandbox of a ublk template opens the shared devices.
        let devices = [ublk::device_path(7), ublk::device_path(30)];
        assert!(uses(
            &cmdline(&[
                "-drive",
                "file=/dev/ublkb7,if=none,id=lower,format=raw,cache=none,readonly=on"
            ]),
            here,
            &dir,
            &devices
        ));
        assert!(uses(
            &cmdline(&[
                "memory-backend-file,id=mem,size=1024M,mem-path=/dev/ublkb30,share=off,readonly=on,rom=off,discard-data=off"
            ]),
            here,
            &dir,
            &devices
        ));
        assert!(!uses(
            &cmdline(&["-drive", "file=/dev/ublkb70,if=none,id=lower"]),
            here,
            &dir,
            &devices
        ));
        std::fs::remove_dir_all(root).unwrap();
    }

    #[test]
    fn finds_the_processes_of_a_template() {
        let root = temp_root("proc");
        std::fs::create_dir_all(root.join("base")).unwrap();
        std::fs::create_dir_all(root.join("other")).unwrap();
        std::fs::write(root.join("base").join(MEMORY), b"").unwrap();
        std::fs::write(root.join("other").join(MEMORY), b"").unwrap();
        let dir = root.join("base");

        let user = Running::spawn("--origin", dir.join(MEMORY));
        let _other = Running::spawn("--origin", root.join("other").join(MEMORY));
        assert_eq!(users(&dir, &meta()), vec![(user.0.id(), "sh".into())]);

        drop((user, _other));
        std::fs::remove_dir_all(root).unwrap();
    }

    #[tokio::test]
    async fn delete_refuses_a_template_in_use() {
        let root = temp_root("delete");
        let cfg = crate::config::test_config(root.to_str().unwrap());
        let dir = cfg.template("base");
        std::fs::create_dir_all(&dir).unwrap();
        std::fs::write(dir.join(MEMORY), b"").unwrap();
        std::fs::write(dir.join(META), serde_json::to_vec(&meta()).unwrap()).unwrap();

        let user = Running::spawn("--origin", dir.join(MEMORY));
        let error = remove(&cfg, "base").await.unwrap_err().to_string();
        assert_eq!(
            error,
            format!(
                "in use by sh ({}); delete its sandboxes first (asdax sandbox list --template base)",
                user.0.id()
            )
        );
        assert!(dir.join(META).is_file());

        drop(user);
        remove(&cfg, "base").await.unwrap();
        assert!(!dir.exists());
        std::fs::remove_dir_all(root).unwrap();
    }

    #[tokio::test]
    async fn delete_removes_what_an_interrupted_build_left() {
        let root = temp_root("delete");
        let cfg = crate::config::test_config(root.to_str().unwrap());
        let half_built = cfg.template("half-built");
        std::fs::create_dir_all(half_built.join("build")).unwrap();

        let error = delete(&cfg, &["half-built".into(), "..".into(), "missing".into()])
            .await
            .unwrap_err();
        assert_eq!(error.to_string(), "failed to delete 2 of 3 templates");
        assert!(!half_built.exists());
        // `..` is the directory of all templates; `missing` is not one.
        assert_eq!(std::fs::read_dir(cfg.templates()).unwrap().count(), 0);
        std::fs::remove_dir_all(root).unwrap();
    }
}
