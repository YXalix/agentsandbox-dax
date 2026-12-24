//! Paths to the artefacts built by `scripts/`, and to the on-disk state.

use std::path::PathBuf;

use anyhow::{Context, Result};
use clap::Args;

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

fn guest_qemu_default() -> PathBuf {
    PathBuf::from(env!("CARGO_MANIFEST_DIR"))
        .join("../../build/bin")
        .join(crate::vmm::GuestArch::current().qemu_binary())
}

fn firecracker_default() -> PathBuf {
    PathBuf::from(env!("CARGO_MANIFEST_DIR")).join("../../build/bin/firecracker")
}

/// Overridable by option or by the `ASDAX_<NAME>` environment variable.
#[derive(Args, Clone, Debug)]
pub struct Artefacts {
    #[arg(long, global = true, env = "ASDAX_QEMU", default_value_os_t = guest_qemu_default())]
    pub qemu: PathBuf,
    #[arg(long, global = true, env = "ASDAX_FIRECRACKER", default_value_os_t = firecracker_default())]
    pub firecracker: PathBuf,
    #[arg(long, global = true, env = "ASDAX_KERNEL",
          default_value = concat!(env!("CARGO_MANIFEST_DIR"), "/../../build/kernel/Image"))]
    pub kernel: PathBuf,
    #[arg(long, global = true, env = "ASDAX_INITRD",
          default_value = concat!(env!("CARGO_MANIFEST_DIR"), "/../../build/initramfs.cpio.gz"))]
    pub initrd: PathBuf,
    #[arg(long, global = true, env = "ASDAX_UBLK_DAEMON",
          default_value = concat!(env!("CARGO_MANIFEST_DIR"), "/../../build/bin/asdax-ublk-daemon"))]
    pub ublk_daemon: PathBuf,
    #[arg(long, global = true, env = "ASDAX_REGCTL",
          default_value = concat!(env!("CARGO_MANIFEST_DIR"), "/../../build/bin/regctl"))]
    pub regctl: PathBuf,
    #[arg(long, global = true, env = "ASDAX_MKFS_EROFS",
          default_value = concat!(env!("CARGO_MANIFEST_DIR"), "/../../build/bin/mkfs.erofs"))]
    pub mkfs_erofs: PathBuf,
    #[arg(long, global = true, env = "ASDAX_MKDAXFS",
          default_value = concat!(env!("CARGO_MANIFEST_DIR"), "/../../build/bin/mkdaxfs"))]
    pub mkdaxfs: PathBuf,
    #[arg(long, global = true, env = "ASDAX_STATE_DIR",
          default_value = concat!(env!("CARGO_MANIFEST_DIR"), "/../../build/state"))]
    pub state_dir: PathBuf,
    #[arg(
        long,
        global = true,
        env = "ASDAX_RUNTIME_DIR",
        default_value = "/tmp/asdax"
    )]
    pub runtime_dir: PathBuf,
}

#[derive(Clone, Debug)]
pub struct Config {
    pub qemu: PathBuf,
    pub firecracker: PathBuf,
    pub kernel: PathBuf,
    pub initrd: PathBuf,
    pub ublk_daemon: PathBuf,
    pub regctl: PathBuf,
    pub mkfs_erofs: PathBuf,
    pub mkdaxfs: PathBuf,
    pub state_dir: PathBuf,
    pub runtime_dir: PathBuf,
    /// Range of host ports for the per-sandbox envd forwards.
    pub ports: (u16, u16),
}

impl Config {
    pub fn new(artefacts: &Artefacts) -> Result<Self> {
        Ok(Self {
            qemu: normalize(artefacts.qemu.clone()),
            firecracker: normalize(artefacts.firecracker.clone()),
            kernel: normalize(artefacts.kernel.clone()),
            initrd: normalize(artefacts.initrd.clone()),
            ublk_daemon: normalize(artefacts.ublk_daemon.clone()),
            regctl: normalize(artefacts.regctl.clone()),
            mkfs_erofs: normalize(artefacts.mkfs_erofs.clone()),
            mkdaxfs: normalize(artefacts.mkdaxfs.clone()),
            state_dir: normalize(artefacts.state_dir.clone()),
            runtime_dir: normalize(artefacts.runtime_dir.clone()),
            ports: (20000, 40000),
        })
    }

    /// Fail early when the ublk daemon binary has not been built.
    pub fn check_ublk(&self) -> Result<()> {
        check_paths(&[("asdax-ublk-daemon", &self.ublk_daemon)])
    }

    /// What `serve` and snapshot sandboxes need, independent of how a
    /// template was built (regctl / mkfs.erofs are only for template build).
    pub fn check_vm(&self) -> Result<()> {
        check_paths(&[
            ("guest kernel", &self.kernel),
            ("guest initramfs", &self.initrd),
            ("asdax-ublk-daemon", &self.ublk_daemon),
        ])
    }

    pub fn ublk_daemon_socket(&self) -> PathBuf {
        self.state_dir.join("ublk-daemon.sock")
    }

    /// Content-addressed OCI layouts and lower images used by template
    /// builds; plain files, safe to delete at any time.
    pub fn cache(&self) -> PathBuf {
        self.state_dir.join("cache")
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

    pub fn sandbox_logs(&self) -> PathBuf {
        self.state_dir.join("sandbox-logs")
    }
}

fn check_paths(items: &[(&str, &PathBuf)]) -> Result<()> {
    for (what, path) in items {
        anyhow::ensure!(
            path.exists(),
            "{} not found at {} (run the scripts in scripts/ or make artifacts)",
            what,
            path.display()
        );
    }
    Ok(())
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
        !matches!(name, "." | "..")
            && !name.is_empty()
            && name.len() <= 64
            && name
                .bytes()
                .all(|b| b.is_ascii_alphanumeric() || b".-_".contains(&b)),
        "invalid name '{name}' (use letters, digits, '.', '_' or '-')"
    );
    Ok(())
}

#[cfg(test)]
pub(crate) fn test_config(state_dir: &str) -> Config {
    Config {
        qemu: "/build/qemu-system-x86_64".into(),
        firecracker: "/build/firecracker".into(),
        kernel: "/build/Image".into(),
        initrd: "/build/initramfs.cpio.gz".into(),
        ublk_daemon: "/build/asdax-ublk-daemon".into(),
        regctl: "/build/regctl".into(),
        mkfs_erofs: "/build/mkfs.erofs".into(),
        mkdaxfs: "/build/mkdaxfs".into(),
        state_dir: state_dir.into(),
        runtime_dir: "/run".into(),
        ports: (20_000, 40_000),
    }
}

#[cfg(test)]
mod tests {
    use super::validate_name;

    #[test]
    fn keeps_names_inside_the_templates_directory() {
        assert!(validate_name("osworld-dax.v2_1").is_ok());
        assert!(validate_name("..v2").is_ok());

        for name in ["", ".", "..", "a/b", "a\\b"] {
            assert!(validate_name(name).is_err(), "{name:?}");
        }
        assert!(validate_name(&"a".repeat(65)).is_err());
    }
}
