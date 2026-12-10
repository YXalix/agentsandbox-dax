//! Mount-point inspection and cleanup for template EROFS and legacy overlays.

use std::path::Path;

use anyhow::{Context, Result};
use nix::mount::{MntFlags, umount as nix_umount, umount2};

/// Unmount `merged`; a no-op when it is not a mount point.  Falls back to a
/// lazy unmount when something still holds a reference into it.
pub fn umount(merged: &Path) -> Result<()> {
    if !is_mounted(merged) {
        return Ok(());
    }
    match nix_umount(merged) {
        Ok(()) => Ok(()),
        Err(nix::errno::Errno::EBUSY) => {
            umount2(merged, MntFlags::MNT_DETACH).context("lazy unmount")
        }
        Err(error) => Err(error).with_context(|| format!("unmount {}", merged.display())),
    }
}

pub fn is_mounted(path: &Path) -> bool {
    let Ok(table) = std::fs::read_to_string("/proc/self/mountinfo") else {
        return false;
    };
    let path = path.to_string_lossy();
    table.lines().any(|line| mount_point(line) == path)
}

/// The mount point is the fifth field; spaces are written as `\040`.
fn mount_point(line: &str) -> String {
    line.split(' ')
        .nth(4)
        .unwrap_or_default()
        .replace("\\040", " ")
}
