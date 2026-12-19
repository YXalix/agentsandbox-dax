"""Things built for guests: helper binaries, busybox trees, image tools.

Guest helpers are the small C programs in guest/helpers/.  `helper(name)`
compiles one for the guest architecture into build/lab/helpers/<arch>/ and
rebuilds only when the source is newer.
"""

import os
import platform
import re
import shutil
import subprocess

from .arch import ROOT, Arch, arch

CROSS = {"x86_64": "x86_64-linux-gnu-gcc", "aarch64": "aarch64-linux-gnu-gcc"}


def tool(name: str) -> str:
    """Path of a repo-built tool under build/bin (may not exist yet)."""
    return os.path.join(ROOT, "build", "bin", name)


def helper(name: str, info: Arch = None) -> str:
    """A static guest binary built from guest/helpers/<name>.c."""
    info = info or arch()
    source = os.path.join(ROOT, "guest", "helpers", f"{name}.c")
    out = os.path.join(ROOT, "build", "lab", "helpers", info.name, name)
    if os.path.exists(out) and os.path.getmtime(out) >= os.path.getmtime(source):
        return out
    cc = os.environ.get("CC")
    if cc is None:
        same = re.sub(r"^amd64$", "x86_64", re.sub(r"^arm64$", "aarch64", platform.machine()))
        cc = "gcc" if info.name == same else CROSS[info.name]
    os.makedirs(os.path.dirname(out), exist_ok=True)
    # -pthread: daxfs-bench spawns writer threads; a no-op for the rest.
    subprocess.run([cc, "-static", "-O2", "-Wall", "-pthread", "-o", out + ".tmp", source], check=True)
    os.replace(out + ".tmp", out)
    return out


def busybox_tree(path: str, info: Arch = None) -> str:
    """BusyBox with every applet linked at `<path>/bin`: the root of a test image."""
    info = info or arch()
    binary = os.path.join(ROOT, info.busybox)
    os.makedirs(os.path.join(path, "bin"), exist_ok=True)
    # The explicit target name matters: copy2 would keep "busybox-<arch>"
    # and leave every applet symlink dangling.
    shutil.copy2(binary, os.path.join(path, "bin", "busybox"))
    listing = subprocess.run([binary, "--list"], capture_output=True, text=True, check=True)
    for applet in listing.stdout.split():
        os.symlink("busybox", os.path.join(path, "bin", applet))
    return path
