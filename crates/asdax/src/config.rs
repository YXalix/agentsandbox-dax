//! Paths to the artefacts built by `scripts/`, and to the on-disk state.

use std::path::{Path, PathBuf};

use anyhow::{Context, Result};
use clap::Args;

/// Defaults are workspace-relative so that `asdax` works from any directory.
const PROJECT_DIR: &str = concat!(env!("CARGO_MANIFEST_DIR"), "/../..");

fn project_path(rel: &str) -> PathBuf {
    normalize(Path::new(PROJECT_DIR).join(rel))
}

fn normalize(path: PathBuf) -> PathBuf {
    let mut normalized = PathBuf::new();
    for component in path.components() {
        match component {
            std::path::Component::CurDir => {}
            std::path::Component::ParentDir => {
                normalized.pop();
            }
            _ => normalized.push(component.as_os_str()),
        }
    }
    normalized
}

/// Overridable by option or by the `ASDAX_<NAME>` environment variable.
#[derive(Args, Clone, Debug)]
pub struct Artefacts {
    #[arg(long, global = true, env = "ASDAX_QEMU",
          default_value = concat!(env!("CARGO_MANIFEST_DIR"), "/../../build/bin/qemu-system-aarch64"))]
    pub qemu: PathBuf,
    #[arg(long, global = true, env = "ASDAX_VIRTIOFSD",
          default_value = concat!(env!("CARGO_MANIFEST_DIR"), "/../../build/bin/virtiofsd"))]
    pub virtiofsd: PathBuf,
    #[arg(long, global = true, env = "ASDAX_KERNEL",
          default_value = concat!(env!("CARGO_MANIFEST_DIR"), "/../../build/kernel/Image"))]
    pub kernel: PathBuf,
    #[arg(long, global = true, env = "ASDAX_INITRD",
          default_value = concat!(env!("CARGO_MANIFEST_DIR"), "/../../build/initramfs.cpio.gz"))]
    pub initrd: PathBuf,
    #[arg(
        long,
        global = true,
        env = "ASDAX_UBLK",
        default_value = "/usr/local/sbin/ublk"
    )]
    pub ublk: PathBuf,
    #[arg(long, global = true, env = "ASDAX_UBLK_COW",
          default_value = concat!(env!("CARGO_MANIFEST_DIR"), "/../../build/bin/asdax-ublk-cow"))]
    pub ublk_cow: PathBuf,
    #[arg(long, global = true, env = "ASDAX_MKFS_EROFS",
          default_value = concat!(env!("CARGO_MANIFEST_DIR"), "/../../build/bin/mkfs.erofs"))]
    pub mkfs_erofs: PathBuf,
    #[arg(long, global = true, env = "ASDAX_STATE_DIR",
          default_value = concat!(env!("CARGO_MANIFEST_DIR"), "/../../build/state"))]
    pub state_dir: PathBuf,
}

#[derive(Clone, Debug)]
pub struct Config {
    pub qemu: PathBuf,
    pub virtiofsd: PathBuf,
    pub kernel: PathBuf,
    pub initrd: PathBuf,
    pub qemu_img: PathBuf,
    pub ublk: PathBuf,
    pub ublk_cow: PathBuf,
    pub mkfs_erofs: PathBuf,
    pub state_dir: PathBuf,
    /// Range of host ports for the per-sandbox envd forwards.
    pub ports: (u16, u16),
}

impl Config {
    pub fn new(artefacts: &Artefacts) -> Result<Self> {
        Ok(Self {
            qemu: normalize(artefacts.qemu.clone()),
            virtiofsd: normalize(artefacts.virtiofsd.clone()),
            kernel: normalize(artefacts.kernel.clone()),
            initrd: normalize(artefacts.initrd.clone()),
            qemu_img: project_path("build/bin/qemu-img"),
            ublk: normalize(artefacts.ublk.clone()),
            ublk_cow: normalize(artefacts.ublk_cow.clone()),
            mkfs_erofs: normalize(artefacts.mkfs_erofs.clone()),
            state_dir: normalize(artefacts.state_dir.clone()),
            ports: (20000, 40000),
        })
    }

    /// Fail early when the artefacts have not been built.
    pub fn check(&self) -> Result<()> {
        for (what, path) in [
            ("qemu-system-aarch64", &self.qemu),
            ("virtiofsd", &self.virtiofsd),
            ("guest kernel", &self.kernel),
            ("guest initramfs", &self.initrd),
            ("qemu-img", &self.qemu_img),
            ("ublk", &self.ublk),
            ("asdax-ublk-cow", &self.ublk_cow),
            ("mkfs.erofs", &self.mkfs_erofs),
        ] {
            anyhow::ensure!(
                path.exists(),
                "{} not found at {} (run the scripts in scripts/)",
                what,
                path.display()
            );
        }
        Ok(())
    }

    pub fn templates(&self) -> PathBuf {
        self.state_dir.join("templates")
    }

    pub fn template(&self, name: &str) -> PathBuf {
        self.templates().join(name)
    }

    pub fn sandboxes(&self) -> PathBuf {
        self.state_dir.join("sandboxes")
    }

    pub fn sandbox(&self, id: &str) -> PathBuf {
        self.sandboxes().join(id)
    }
}

/// `"20000-40000"` -> `(20000, 40000)`
pub fn parse_port_range(spec: &str) -> Result<(u16, u16)> {
    let (lo, hi) = spec
        .split_once('-')
        .with_context(|| format!("port range '{spec}', expected min-max"))?;
    let lo: u16 = lo.parse()?;
    let hi: u16 = hi.parse()?;
    anyhow::ensure!(lo >= 1024 && lo <= hi, "invalid port range '{spec}'");
    Ok((lo, hi))
}

/// `"2G"` / `"512M"` -> bytes.
pub fn parse_size(spec: &str) -> Result<u64> {
    let (number, unit) = spec
        .find(|c: char| !c.is_ascii_digit())
        .map(|i| spec.split_at(i))
        .unwrap_or((spec, ""));
    let number: u64 = number.parse().with_context(|| format!("size '{spec}'"))?;
    let factor = match unit.to_ascii_uppercase().as_str() {
        "" | "B" => 1,
        "K" => 1 << 10,
        "M" => 1 << 20,
        "G" => 1 << 30,
        "T" => 1 << 40,
        _ => anyhow::bail!("size '{spec}': unknown unit '{unit}'"),
    };
    Ok(number * factor)
}

/// Names become directory names, so keep them simple.
pub fn validate_name(name: &str) -> Result<()> {
    anyhow::ensure!(
        !name.is_empty()
            && name.len() <= 64
            && name
                .bytes()
                .all(|b| b.is_ascii_alphanumeric() || b".-_".contains(&b)),
        "invalid name '{name}' (use letters, digits, '.', '_' or '-')"
    );
    Ok(())
}
