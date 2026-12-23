"""Pluggable sandbox backends (decoupled from trace replay and reporting).

Supported specs:
  daxfs | pmem | ublk                     preset asdax modes (QEMU KVM)
  asdax:<mode>?k=v&...                    custom asdax mode/vmm/flags
  agentenv                                AgentENV server (/sandboxes-cold)
  picobox                                 picobox CLI (`pbox run` / `pbox exec`)
"""

from __future__ import annotations

from dataclasses import dataclass
import hashlib
import json
import os
from pathlib import Path
import platform
import re
import shutil
import socket
import struct
import subprocess
import time
import tomllib
import urllib.error
import urllib.parse
import urllib.request
import uuid

from .e2b_worker import E2BWorker, find_e2b_python
from .proc import Monitor, parse_size, read_cpu, round_huge

SWRAP = (
    "set +o pipefail; export PAGER=cat; export MANPAGER=cat; "
    "export GIT_PAGER=cat; export LESS=-FRX; "
)

NO_PROXY_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))

ASDAX_PRESETS = {
    "daxfs": dict(mode="daxfs", vmm="qemu", lower="erofs", backing_pmem=True, upper_pmem=False, balloon=False, fpr_order=6, label="daxfs"),
    "pmem": dict(mode="pmem", vmm="qemu", lower="erofs", backing_pmem=False, upper_pmem=True, balloon=False, fpr_order=6, label="pmem"),
    "ublk": dict(mode="ublk", vmm="qemu", lower="ext4", backing_pmem=False, upper_pmem=False, balloon=False, fpr_order=6, label="ublk"),
}

TRACE_TYPES = {
    "moov-io__customers-275": "Go HTTP microservice",
    "alangpierce__sucrase-800": "TypeScript compiler / Node build",
    "hipparchus-math__hipparchus-266": "Java / Maven math library",
    "aquasecurity__tfsec-969": "Go IaC security static analysis",
    "ceph__go-ceph-889": "CGO / Ceph C-library bindings",
    "formidablelabs__urql-410": "GraphQL React client (Jest tests)",
    "aftership__clickhouse-sql-parser-128": "SQL parser (Go parser tests)",
}


def _bool_param(val, name):
    s = str(val).strip().lower()
    if s in ("1", "true", "yes", "on"):
        return True
    if s in ("0", "false", "no", "off"):
        return False
    raise ValueError(f"invalid boolean for {name}: {val!r}")


@dataclass(frozen=True)
class BackendSpec:
    label: str
    kind: str
    params: dict

    def public_dict(self):
        return {"label": self.label, "kind": self.kind, "params": dict(self.params)}


def parse_backend_spec(text: str) -> BackendSpec:
    raw = text.strip()
    if raw in ("agentenv", "picobox"):
        return BackendSpec(raw, raw, {})

    rest = raw[len("asdax:"):] if raw.startswith("asdax:") else (raw[len("asdax"):] if raw.startswith("asdax?") else raw)
    mode_part, _, qs = rest.partition("?")
    qmap = dict(urllib.parse.parse_qsl(qs, keep_blank_values=True))
    mode = qmap.get("mode") or mode_part.strip() or "daxfs"
    if mode not in ASDAX_PRESETS:
        raise ValueError(f"unknown backend spec {raw!r}; use daxfs, pmem, ublk, asdax:<mode>?k=v, agentenv, picobox")

    params = dict(ASDAX_PRESETS[mode])
    params["mode"] = mode
    known_keys = {"label", "mode", "vmm", "lower", "backing_pmem", "upper_pmem", "balloon", "fpr_order"}
    for k, v in qmap.items():
        if k == "mode":
            continue
        if k not in known_keys:
            raise ValueError(f"unsupported asdax backend option {k!r} in {raw!r}")
        if k in ("backing_pmem", "upper_pmem", "balloon"):
            params[k] = _bool_param(v, k)
        elif k == "fpr_order":
            params[k] = int(v)
        else:
            params[k] = v

    if params["vmm"] not in ("qemu", "firecracker"):
        raise ValueError(f"invalid asdax vmm {params['vmm']}")
    if params["lower"] not in ("ext4", "erofs"):
        raise ValueError(f"invalid asdax lower {params['lower']}")
    if params["upper_pmem"] and params["mode"] != "pmem":
        raise ValueError("upper_pmem is only valid for pmem mode")

    label = qmap.get("label")
    if not label:
        label = params["mode"]
        if params["vmm"] != "qemu":
            label += "-fc"
        if params["mode"] == "daxfs" and not params["backing_pmem"]:
            label += "-nobp"
        if params["mode"] == "pmem" and not params["upper_pmem"]:
            label += "-no-up"
        if params["balloon"]:
            label += "-bln"
    if not re.fullmatch(r"[A-Za-z0-9_.-]{1,40}", label):
        raise ValueError(f"invalid backend label {label!r} (letters/digits/._-, max 40 chars)")
    params.pop("label", None)
    return BackendSpec(label, "asdax", params)


def http_json(method: str, base_url: str, path: str, body=None, api_key: str = "local", timeout: float = 60):
    data = json.dumps(body).encode() if body is not None else None
    headers = {"Content-Type": "application/json"}
    if api_key:
        headers["X-API-Key"] = api_key
    req = urllib.request.Request(base_url + path, data=data, method=method, headers=headers)
    try:
        with NO_PROXY_OPENER.open(req, timeout=timeout) as r:
            raw = r.read()
            return r.status, json.loads(raw) if raw else {}
    except urllib.error.HTTPError as e:
        snippet = e.read()[:600].decode(errors="replace")
        raise RuntimeError(f"HTTP {method} {base_url}{path} -> {e.code}: {snippet}")


def http_health_ok(base_url: str, timeout: float = 3.0) -> bool:
    try:
        with NO_PROXY_OPENER.open(base_url + "/health", timeout=timeout) as r:
            return r.status == 200
    except Exception:
        return False


def toml_credentials(path: Path) -> dict:
    if not path.is_file():
        return {}
    try:
        return tomllib.loads(path.read_text())
    except Exception:
        return {}


def resolve_aenv_auth(args):
    cred = toml_credentials(Path(args.aenv_credentials).expanduser())
    url = (
        args.aenv_url or os.environ.get("E2B_API_URL") or os.environ.get("AENV_URL")
        or cred.get("url") or "http://127.0.0.1:8000"
    ).rstrip("/")
    key = (
        args.aenv_api_key or os.environ.get("AENV_API_KEY") or os.environ.get("E2B_API_KEY")
        or cred.get("api_key")
    )
    if not key:
        raise RuntimeError("no AgentENV API key found; pass --aenv-api-key or set AENV_API_KEY")
    return url, key


def find_vmm_pid_by_name(pbox: str, name: str, timeout: float = 20.0) -> int:
    exe = os.path.realpath(pbox)
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        for entry in os.listdir("/proc"):
            if not entry.isdigit():
                continue
            d = f"/proc/{entry}"
            try:
                argv = Path(d, "cmdline").read_bytes().split(b"\0")
                if b"--name" not in argv:
                    continue
                i = argv.index(b"--name")
                if i + 1 >= len(argv) or argv[i + 1] != name.encode():
                    continue
                if os.path.realpath(f"{d}/exe") == exe:
                    return int(entry)
            except (OSError, ValueError, IndexError):
                continue
        time.sleep(0.05)
    raise RuntimeError(f"cannot find VMM process for picobox {name}")


def picobox_image_in_store(ref: str) -> bool:
    data_home = Path(os.environ.get("XDG_DATA_HOME") or (Path.home() / ".local/share"))
    names = data_home / "picobox/oci/names"
    if not names.is_file():
        return False
    refs = {line.split()[0] for line in names.read_text().splitlines() if line.strip()}
    return ref in refs


def load_picobox_image(regctl: str, pbox: str, ref: str):
    p1 = subprocess.Popen([regctl, "image", "export", "-p", "linux/amd64", "--name", ref, ref], stdout=subprocess.PIPE)
    p2 = subprocess.Popen([pbox, "load", ref], stdin=p1.stdout)
    p1.stdout.close()
    rc2 = p2.wait()
    rc1 = p1.wait()
    if rc1 != 0 or rc2 != 0:
        raise RuntimeError(f"picobox image import failed for {ref} (regctl={rc1}, pbox load={rc2})")


def firecracker_pids() -> set[int]:
    out = set()
    for d in os.listdir("/proc"):
        if not d.isdigit():
            continue
        try:
            if "firecracker" in Path("/proc", d, "comm").read_text():
                out.add(int(d))
        except OSError:
            pass
    return out


def fc_api_socket(pid: int):
    try:
        argv = Path(f"/proc/{pid}/cmdline").read_bytes().split(b"\0")
        if b"--api-sock" not in argv:
            return None
        return argv[argv.index(b"--api-sock") + 1].decode()
    except (OSError, IndexError):
        return None


def fc_mmds_has_sandbox(sock_path: str, sid: str) -> bool:
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:
            s.settimeout(2.0)
            s.connect(sock_path)
            s.sendall(
                b"GET /mmds HTTP/1.1\r\nHost: localhost\r\n"
                b"Accept: application/json\r\nConnection: close\r\n\r\n"
            )
            buf = b""
            while b"\r\n\r\n" not in buf:
                chunk = s.recv(65536)
                if not chunk:
                    return False
                buf += chunk
            hdr, body = buf.split(b"\r\n\r\n", 1)
            length = 0
            for h in hdr.decode(errors="replace").split("\r\n"):
                if h.lower().startswith("content-length:"):
                    length = int(h.split(":", 1)[1].strip())
            while len(body) < length:
                chunk = s.recv(65536)
                if not chunk:
                    break
                body += chunk
        try:
            data = json.loads(body[:length] if length else body)
            if isinstance(data, dict) and data.get("instanceID") == sid:
                return True
        except Exception:
            pass
        return (b'"' + sid.encode() + b'"') in body
    except (OSError, ValueError):
        return False


def find_fc_pid_for_sandbox(sid: str, ram_bytes: int, timeout: float = 20.0):
    from .proc import read_smaps_local

    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        for pid in firecracker_pids():
            sock = fc_api_socket(pid)
            if not sock or not Path(sock).exists():
                continue
            try:
                has_ram = any(
                    not b["path"] and b["perms"].startswith("rw") and b["b"] - b["a"] == ram_bytes
                    for b in read_smaps_local(pid)
                )
            except OSError:
                has_ram = False
            if has_ram and fc_mmds_has_sandbox(sock, sid):
                return pid, "mmds_sandbox_id"
        time.sleep(0.1)
    raise RuntimeError(f"no Firecracker VMM found for AgentENV sandbox {sid}")


def find_daemon_pids(state_dir: Path, kind: str):
    target_comm = "asdax-ublk-daemon" if kind == "asdax" else "uvm-ublk-daemon"
    matches = []
    for entry in os.listdir("/proc"):
        if not entry.isdigit():
            continue
        try:
            if Path(f"/proc/{entry}/comm").read_text().strip() != target_comm:
                continue
            if kind == "asdax":
                argv = Path(f"/proc/{entry}/cmdline").read_bytes().decode(errors="replace")
                sock = str(state_dir / "ublk-daemon.sock")
                if sock in argv or "asdax-ublk-daemon" in argv:
                    matches.append(int(entry))
            else:
                matches.append(int(entry))
        except OSError:
            continue
    return sorted(set(matches))


def build_asdax_role_rules(state_dir: Path, sandbox_dir: Path, template_dir: Path, mode: str, pid: int):
    ram, shared_file, priv_pmem = set(), set(), set()
    pool_dir = state_dir / "ublk-pool"
    if pool_dir.is_dir():
        for rec in pool_dir.iterdir():
            if not rec.name.isdigit():
                continue
            try:
                backing = rec.read_text().split()[0]
            except (OSError, IndexError):
                continue
            dev = f"/dev/ublkb{rec.name}"
            base = Path(backing).name
            if base == "memory.raw":
                ram.add(dev)
            elif base in ("backing.img", "rootfs.erofs"):
                shared_file.add(dev)

    for fname, target in (("region-ublk.id", priv_pmem),):
        try:
            dev_id = (sandbox_dir / fname).read_text().strip()
            if dev_id.isdigit():
                target.add(f"/dev/ublkb{int(dev_id)}")
        except OSError:
            pass

    shared_file.add(str(Path(template_dir) / "rootfs.erofs"))

    try:
        argv = Path(f"/proc/{pid}/cmdline").read_bytes().split(b"\0")
        argv = [a.decode(errors="replace") for a in argv if a]
        for i, a in enumerate(argv):
            if a == "-object" and i + 1 < len(argv) and argv[i + 1].startswith("memory-backend-file,"):
                kv = {}
                for part in argv[i + 1].split(","):
                    if "=" in part:
                        k, v = part.split("=", 1)
                        kv[k] = v
                mp = kv.get("mem-path")
                if not mp:
                    continue
                oid = kv.get("id")
                if oid == "mem":
                    ram.add(mp)
                elif oid == "daxdata":
                    shared_file.add(mp)
                elif oid == "upmem":
                    priv_pmem.add(mp)
                elif oid == "pmem":
                    if Path(mp).name == "rootfs.erofs" or mp.endswith(".erofs"):
                        shared_file.add(mp)
                    else:
                        priv_pmem.add(mp)
    except OSError:
        pass

    shared_file -= ram
    priv_pmem -= ram
    priv_pmem -= shared_file
    return {"ram": ram, "shared_file": shared_file, "priv_pmem": priv_pmem}


# ---------------------------------------------------------------------------
# Sessions (one per replica)
# ---------------------------------------------------------------------------


class AsdaxSession:
    def __init__(self, args, service, spec: BackendSpec, template_name: str, ram_bytes: int):
        self.args = args
        self.service = service
        self.spec = spec
        self.template_name = template_name
        self.ram_bytes = ram_bytes
        self.e2b_python = find_e2b_python(args.e2b_python)
        self.sid = None
        self.pid = None
        self.worker = None
        self.sandbox_dir = None
        self.template_dir = service.state_dir / "templates" / template_name

    def start(self, image: str, memory: str, stem: str, run_dir: Path):
        self.worker = E2BWorker(
            self.e2b_python, self.service.api_url, self.service.api_key,
            run_dir / "e2b-helper.stderr.log",
        )
        resp = self.worker.call({
            "op": "create",
            "template": self.template_name,
            "timeout": self.args.sandbox_timeout,
            "request_timeout": int(self.args.aenv_create_timeout),
            "metadata": {"runner": "tracebench", "trace": stem, "backend": self.spec.label},
        }, timeout=self.args.aenv_create_timeout + 60)
        if not resp.get("ok"):
            raise RuntimeError(f"asdax Sandbox.create failed: {resp.get('error')}\n{resp.get('trace', '')}")
        self.sid = resp["sandbox_id"]
        self.sandbox_dir = self.service.state_dir / "sandboxes" / self.sid
        pid_file = self.sandbox_dir / ("firecracker.pid" if self.spec.params["vmm"] == "firecracker" else "qemu.pid")
        deadline = time.monotonic() + 20.0
        while time.monotonic() < deadline:
            try:
                self.pid = int(pid_file.read_text().strip())
                if Path(f"/proc/{self.pid}").is_dir():
                    break
            except (OSError, ValueError):
                pass
            time.sleep(0.1)
        if self.pid is None or not Path(f"/proc/{self.pid}").is_dir():
            raise RuntimeError(f"cannot read live VMM pid from {pid_file}")

    def make_monitor(self, run_dir: Path, sampler):
        init = sampler.sample([self.pid]).get(self.pid)
        if not init:
            raise RuntimeError(f"cannot sample initial smaps for asdax pid {self.pid}")
        roles = build_asdax_role_rules(
            self.service.state_dir, self.sandbox_dir, self.template_dir,
            self.spec.params["mode"], self.pid,
        )
        # Fallback if pool records were unreadable: group rw VMA spans per path.
        ram_rss = sum(b["Rss"] for b in init["blocks"] if b["path"] in roles["ram"])
        if ram_rss == 0:
            by_path = {}
            for b in init["blocks"]:
                if b["perms"].startswith("rw") and b["path"].startswith("/dev/"):
                    p = b["path"].replace(" (deleted)", "")
                    by_path[p] = by_path.get(p, 0) + (b["b"] - b["a"])
            for p, total in by_path.items():
                if abs(total - self.ram_bytes) < max(1 << 20, self.ram_bytes * 0.01):
                    roles["ram"].add(p)
        return Monitor("asdax", self.spec.label, self.pid, self.ram_bytes, init["blocks"], role_rules=roles)

    def exec_command(self, action: str, timeout: float, run_dir: Path, index: int):
        wrapped = SWRAP + action.strip()
        try:
            resp = self.worker.call({
                "op": "exec", "cmd": wrapped, "user": self.args.user,
                "timeout": timeout, "cwd": self.args.cwd or None,
            }, timeout=timeout + 45.0)
        except Exception as exc:
            return {"rc": None, "out": b"", "err": b"", "timed_out": False, "infra_error": repr(exc)}
        if not resp.get("ok"):
            return {
                "rc": None, "out": b"", "err": b"", "timed_out": False,
                "infra_error": f"{resp.get('error')}\n{resp.get('trace', '')}",
            }
        import base64
        out = base64.b64decode(resp.get("out") or "")
        err = base64.b64decode(resp.get("err") or "")
        timed_out = bool(resp.get("timed_out"))
        rc = resp.get("rc")
        if timed_out and rc is None:
            rc = -1
        (run_dir / "steps" / f"{index:03d}.stdout").write_bytes(out)
        (run_dir / "steps" / f"{index:03d}.stderr").write_bytes(err)
        return {"rc": rc, "out": out, "err": err, "timed_out": timed_out, "infra_error": None}

    def alive(self) -> bool:
        if self.pid is None or not Path(f"/proc/{self.pid}").is_dir():
            return False
        try:
            st, _ = http_json("GET", self.service.api_url, f"/sandboxes/{self.sid}", api_key=self.service.api_key, timeout=10)
            return st == 200
        except Exception:
            return False

    def cleanup(self):
        if self.sid is not None:
            try:
                http_json("DELETE", self.service.api_url, f"/sandboxes/{self.sid}", api_key=self.service.api_key, timeout=60)
            except Exception:
                pass
            self.sid = None
        if self.worker is not None:
            self.worker.close()
            self.worker = None


class AgentenvSession:
    def __init__(self, args, spec: BackendSpec):
        self.args = args
        self.spec = spec
        self.api_url, self.api_key = resolve_aenv_auth(args)
        self.e2b_python = find_e2b_python(args.e2b_python)
        self.sid = None
        self.pid = None
        self.worker = None
        self.ram_bytes = None

    def start(self, image: str, memory: str, stem: str, run_dir: Path):
        self.ram_bytes = round_huge(parse_size(memory))
        ram_mb = self.ram_bytes // (1 << 20)
        body = {
            "image": image,
            "timeout": self.args.sandbox_timeout,
            "autoPause": False,
            "cpuCount": self.args.vcpus,
            "memoryMB": ram_mb,
            "secure": True,
            "metadata": {"runner": "tracebench", "trace": stem},
        }
        if self.args.aenv_disk_size_mb is not None:
            if self.args.aenv_disk_size_mb % 1024 != 0:
                raise RuntimeError("--aenv-disk-size-mb must be divisible by 1024")
            body["diskSizeMB"] = self.args.aenv_disk_size_mb
        _, sb = http_json("POST", self.api_url, "/sandboxes-cold", body, api_key=self.api_key, timeout=self.args.aenv_create_timeout)
        self.sid = sb["sandboxID"]
        self.pid, _ = find_fc_pid_for_sandbox(self.sid, self.ram_bytes, timeout=30.0)
        self.worker = E2BWorker(self.e2b_python, self.api_url, self.api_key, run_dir / "e2b-helper.stderr.log")
        resp = self.worker.call({"op": "connect", "sandbox_id": self.sid}, timeout=90)
        if not resp.get("ok"):
            raise RuntimeError(f"AgentENV E2B connect failed: {resp.get('error')}\n{resp.get('trace', '')}")

    def make_monitor(self, run_dir: Path, sampler):
        init = sampler.sample([self.pid]).get(self.pid)
        if not init:
            raise RuntimeError(f"cannot sample initial smaps for AgentENV pid {self.pid}")
        return Monitor("agentenv", self.spec.label, self.pid, self.ram_bytes, init["blocks"])

    def exec_command(self, action: str, timeout: float, run_dir: Path, index: int):
        import base64
        wrapped = SWRAP + action.strip()
        try:
            resp = self.worker.call({
                "op": "exec", "cmd": wrapped, "user": self.args.user,
                "timeout": timeout, "cwd": self.args.cwd or None,
            }, timeout=timeout + 45.0)
        except Exception as exc:
            return {"rc": None, "out": b"", "err": b"", "timed_out": False, "infra_error": repr(exc)}
        if not resp.get("ok"):
            return {
                "rc": None, "out": b"", "err": b"", "timed_out": False,
                "infra_error": f"{resp.get('error')}\n{resp.get('trace', '')}",
            }
        out = base64.b64decode(resp.get("out") or "")
        err = base64.b64decode(resp.get("err") or "")
        timed_out = bool(resp.get("timed_out"))
        rc = resp.get("rc")
        if timed_out and rc is None:
            rc = -1
        (run_dir / "steps" / f"{index:03d}.stdout").write_bytes(out)
        (run_dir / "steps" / f"{index:03d}.stderr").write_bytes(err)
        return {"rc": rc, "out": out, "err": err, "timed_out": timed_out, "infra_error": None}

    def alive(self) -> bool:
        if self.pid is None or not Path(f"/proc/{self.pid}").is_dir():
            return False
        try:
            st, det = http_json("GET", self.api_url, f"/sandboxes/{self.sid}", api_key=self.api_key, timeout=10)
            return st == 200 and det.get("state", "running") == "running"
        except Exception:
            return False

    def cleanup(self):
        if self.worker is not None:
            self.worker.close()
            self.worker = None
        if self.sid is not None:
            try:
                http_json("DELETE", self.api_url, f"/sandboxes/{self.sid}", api_key=self.api_key, timeout=60)
            except Exception:
                pass
            self.sid = None


class PicoboxSession:
    def __init__(self, args, spec: BackendSpec):
        self.args = args
        self.spec = spec
        self.name = None
        self.pid = None
        self.ram_bytes = None

    def start(self, image: str, memory: str, stem: str, run_dir: Path):
        self.ram_bytes = round_huge(parse_size(memory))
        self.name = f"pbox-tb-{os.getpid()}-{uuid.uuid4().hex[:10]}"
        cmd = [self.args.pbox, "run", "-d", "--name", self.name, "--entrypoint", "", "-m", memory]
        if not self.args.no_console:
            cmd.append("--console")
        if self.args.journal:
            cmd += ["--journal", str(run_dir / "journal.pbox")]
        cmd.append(image)
        p = subprocess.run(cmd, capture_output=True, text=True)
        if p.returncode != 0:
            raise RuntimeError(f"pbox run failed ({p.returncode}): {p.stderr.strip()}")
        self.pid = find_vmm_pid_by_name(self.args.pbox, self.name)

    def make_monitor(self, run_dir: Path, sampler):
        init = sampler.sample([self.pid]).get(self.pid)
        if not init:
            raise RuntimeError(f"cannot sample initial smaps for picobox pid {self.pid}")
        return Monitor("picobox", self.spec.label, self.pid, self.ram_bytes, init["blocks"],
                       want_alloc=(self.args.sudo_huge_pages != "never"))

    def exec_command(self, action: str, timeout: float, run_dir: Path, index: int):
        wrapped = SWRAP + action.strip()
        cmd = [self.args.pbox, "exec"]
        if self.args.cwd:
            cmd += ["-w", self.args.cwd]
        cmd += ["-u", self.args.user, self.name, "/bin/bash", "-lc", wrapped]
        proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        timed_out = False
        try:
            out, err = proc.communicate(timeout=timeout)
            rc = proc.returncode
        except subprocess.TimeoutExpired:
            timed_out = True
            proc.kill()
            out, err = proc.communicate(timeout=10)
            rc = proc.returncode if proc.returncode is not None else -1
        (run_dir / "steps" / f"{index:03d}.stdout").write_bytes(out)
        (run_dir / "steps" / f"{index:03d}.stderr").write_bytes(err)
        return {"rc": rc, "out": out, "err": err, "timed_out": timed_out, "infra_error": None}

    def alive(self) -> bool:
        return self.pid is not None and Path(f"/proc/{self.pid}").is_dir()

    def cleanup(self):
        if self.name:
            try:
                subprocess.run([self.args.pbox, "stop", self.name], capture_output=True, timeout=30)
            except Exception:
                pass


# ---------------------------------------------------------------------------
# Backend adapters: preflight/prewarm + session factory + reference daemons
# ---------------------------------------------------------------------------


def template_name_for(spec: BackendSpec, args, image: str, disk: str, stem: str,
                      overlay_pool: str | None = None, customize: str | None = None) -> str:
    customize = customize if customize is not None else getattr(args, "customize", None)
    cfg = {
        "mode": spec.params["mode"], "vmm": spec.params["vmm"], "lower": spec.params["lower"],
        "backing_pmem": spec.params["backing_pmem"], "upper_pmem": spec.params["upper_pmem"],
        "balloon": spec.params["balloon"], "fpr_order": spec.params["fpr_order"],
        "memory": args.memory, "vcpus": args.vcpus, "disk": disk, "image": image,
        "overlay_pool": overlay_pool, "customize": customize,
    }
    tag = hashlib.sha1(json.dumps(cfg, sort_keys=True).encode()).hexdigest()[:8]
    prefix = re.sub(r"[^A-Za-z0-9_.-]+", "-", f"stb-{spec.label}-{stem}")[:50].strip("-")
    return f"{prefix}-{tag}"[:64]


class AsdaxServiceManager:
    """Owns one asdax serve instance for the batch (root via sudo -n)."""

    def __init__(self, args, batch_dir: Path):
        self.args = args
        self.batch_dir = batch_dir
        self.asdax_bin = str(Path(args.asdax_bin).resolve())
        self.state_dir = Path(args.asdax_state_dir).resolve()
        self.port = args.asdax_port or self._pick_free_port()
        self.api_url = f"http://127.0.0.1:{self.port}"
        self.api_key = "local"
        self.log_path = batch_dir / "asdax-serve.log"
        self.pid_file = batch_dir / "asdax-serve.pid"
        self.log_f = None
        self.proc = None
        self.serve_real_pid = None

    @staticmethod
    def _pick_free_port() -> int:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            s.bind(("127.0.0.1", 0))
            return s.getsockname()[1]

    def template_argv(self, spec: BackendSpec, image: str, stem: str, overlay_pool: str, disk: str,
                      force: bool, customize: str | None = None) -> list[str]:
        customize = customize if customize is not None else getattr(self.args, "customize", None)
        name = template_name_for(spec, self.args, image, disk, stem, overlay_pool, customize)
        p = spec.params
        argv = [
            self.asdax_bin, "template", "build",
            "--name", name,
            "--state-dir", str(self.state_dir),
            "--mode", p["mode"],
            "--vmm", p["vmm"],
            "--memory", self.args.memory,
            "--smp", str(self.args.vcpus),
            "--disk", disk,
            "--accel", "kvm",
            "--lower", p["lower"],
            "--image", image,
            "--fpr-order", str(p["fpr_order"]),
        ]
        if p["mode"] == "daxfs":
            argv += ["--overlay-pool", overlay_pool]
            if p["backing_pmem"]:
                argv.append("--backing-pmem")
        if p["mode"] == "pmem" and p["upper_pmem"]:
            argv.append("--upper-pmem")
        if p["balloon"]:
            argv.append("--balloon")
        if customize:
            argv += ["--customize", customize]
        if force:
            argv.append("--force")
        return argv

    def template_is_fresh(self, name: str, spec: BackendSpec, image: str, stem: str, disk: str,
                          overlay_pool: str | None = None, customize: str | None = None) -> bool:
        tdir = self.state_dir / "templates" / name
        meta_path = tdir / "meta.json"
        snap = tdir / "snapshot.vmstate"
        if not meta_path.is_file() or not snap.is_file():
            return False
        try:
            meta = json.loads(meta_path.read_text())
        except Exception:
            return False
        p = spec.params
        customize = customize if customize is not None else getattr(self.args, "customize", None)
        expected_mib = parse_size(self.args.memory) >> 20
        expected_disk = parse_size(disk)
        checks = [
            meta.get("mode") == p["mode"],
            (meta.get("vmm") or "qemu") == p["vmm"],
            meta.get("memory_mib") == expected_mib,
            meta.get("smp") == self.args.vcpus,
            meta.get("accel") == "kvm",
            bool(meta.get("backing_pmem")) == bool(p["backing_pmem"]),
            bool(meta.get("upper_pmem")) == bool(p["upper_pmem"]),
            bool(meta.get("balloon")) == bool(p["balloon"]),
            int(meta.get("fpr_order") if meta.get("fpr_order") is not None else p["fpr_order"]) == p["fpr_order"],
            str(meta.get("lower_fs") or "").lower() == p["lower"],
            int(meta.get("disk") or 0) == expected_disk,
            (meta.get("build") or {}).get("source") == f"image:{image}",
        ]
        argv_rec = (meta.get("build") or {}).get("argv") or []
        if customize:
            checks.append("--customize" in argv_rec and argv_rec[argv_rec.index("--customize") + 1:][:1] == [customize])
        else:
            checks.append("--customize" not in argv_rec)
        if p["mode"] == "daxfs" and overlay_pool and "--overlay-pool" in argv_rec:
            i = argv_rec.index("--overlay-pool")
            checks.append(argv_rec[i + 1:i + 2] == [str(overlay_pool)])
        if not all(checks):
            return False
        try:
            repo = Path(self.args.asdax_repo).resolve()
            vmm_bin = repo / "build/bin" / ("firecracker" if p["vmm"] == "firecracker" else "qemu-system-x86_64")
            mtime_snap = snap.stat().st_mtime
            for f in (repo / "build/kernel/Image", vmm_bin):
                if f.exists() and mtime_snap <= f.stat().st_mtime:
                    return False
        except OSError:
            pass
        return True

    def build_template(self, spec: BackendSpec, image: str, stem: str, overlay_pool: str, disk: str,
                       rebuild: bool, customize: str | None = None) -> dict:
        customize = customize if customize is not None else getattr(self.args, "customize", None)
        name = template_name_for(spec, self.args, image, disk, stem, overlay_pool, customize)
        if not rebuild and self.template_is_fresh(name, spec, image, stem, disk, overlay_pool, customize):
            print(f"[asdax template] reuse fresh {name}", flush=True)
            return {"template": name, "reused": True, "build_sec": 0.0}
        log_dir = self.batch_dir / "template-build-logs"
        log_dir.mkdir(parents=True, exist_ok=True)
        log_path = log_dir / f"{name}.log"
        argv = self.template_argv(spec, image, stem, overlay_pool, disk, force=True, customize=customize)
        full = ["sudo", "-n", "env", f"PATH={os.environ.get('PATH', '')}", f"HOME={os.environ.get('HOME', '')}", *argv]
        t0 = time.monotonic()
        print(f"[asdax template] building {name} (mode={spec.params['mode']} vmm={spec.params['vmm']} smp={self.args.vcpus})...", flush=True)
        with open(log_path, "wb") as lf:
            p = subprocess.run(full, stdout=lf, stderr=subprocess.STDOUT)
        dt = round(time.monotonic() - t0, 3)
        if p.returncode != 0:
            tail = log_path.read_bytes()[-2000:].decode(errors="replace")
            raise RuntimeError(f"asdax template build failed for {name} (rc={p.returncode}): {tail}")
        print(f"[asdax template] built {name} in {dt:.1f}s", flush=True)
        return {"template": name, "reused": False, "build_sec": dt, "log": str(log_path)}

    def start(self):
        self.state_dir.mkdir(parents=True, exist_ok=True)
        self.log_f = open(self.log_path, "wb")
        inner = f'echo $$ > "{self.pid_file}"; shift; exec "$@"'
        cmd = [
            "sudo", "-n", "sh", "-c", inner, "sh", str(self.pid_file),
            self.asdax_bin, "--state-dir", str(self.state_dir),
            "serve", "--listen", f"127.0.0.1:{self.port}", "--port-range", self.args.asdax_port_range,
        ]
        self.proc = subprocess.Popen(cmd, stdout=self.log_f, stderr=subprocess.STDOUT, start_new_session=True)
        deadline = time.monotonic() + 60.0
        while time.monotonic() < deadline:
            if self.proc.poll() is not None:
                tail = self.log_path.read_bytes()[-2000:].decode(errors="replace")
                raise RuntimeError(f"asdax serve exited early: {tail}")
            if http_health_ok(self.api_url):
                try:
                    self.serve_real_pid = int(self.pid_file.read_text().strip())
                except (OSError, ValueError):
                    self.serve_real_pid = None
                print(f"[asdax serve] ready at {self.api_url} (pid={self.serve_real_pid})", flush=True)
                return
            time.sleep(0.5)
        raise RuntimeError(f"asdax serve did not become healthy within 60s; see {self.log_path}")

    def stop(self):
        if self.serve_real_pid and Path(f"/proc/{self.serve_real_pid}").exists():
            subprocess.run(["sudo", "-n", "kill", "-TERM", str(self.serve_real_pid)], capture_output=True)
        if self.proc is not None:
            try:
                self.proc.wait(timeout=35)
            except subprocess.TimeoutExpired:
                if self.serve_real_pid:
                    subprocess.run(["sudo", "-n", "kill", "-KILL", str(self.serve_real_pid)], capture_output=True)
                try:
                    self.proc.kill()
                    self.proc.wait(timeout=10)
                except Exception:
                    pass
            self.proc = None
        if self.log_f is not None:
            self.log_f.close()
            self.log_f = None
        try:
            if self.pid_file.exists():
                self.pid_file.unlink()
        except OSError:
            pass

    def helper_pids(self):
        ublk_pids = find_daemon_pids(self.state_dir, "asdax")
        return ublk_pids, ([self.serve_real_pid] if self.serve_real_pid else [])


class BackendDriver:
    """Creates sessions, runs preflight/prewarm, and exposes helper process counters."""

    def __init__(self, spec: BackendSpec, args, repo_root: Path, batch_dir: Path, asdax_service: AsdaxServiceManager | None):
        self.spec = spec
        self.args = args
        self.repo_root = repo_root
        self.batch_dir = batch_dir
        self.asdax_service = asdax_service
        self.template_names: dict[str, str] = {}
        self._prepared_template_keys: dict[str, str] = {}

    def preflight_global(self, resolved_traces, manifest):
        args = self.args
        kind = self.spec.kind
        if kind == "asdax":
            if not Path(args.asdax_bin).is_file():
                raise RuntimeError(f"asdax binary missing: {args.asdax_bin}; run `make release`")
            if getattr(args, "dataset", "swe-bench") == "swe-bench" and platform.machine() != "x86_64":
                raise RuntimeError("SWE-bench trace pool in this repo is x86_64-only")
            subprocess.run(["sudo", "-n", "true"], check=True)
        elif kind == "agentenv":
            url, key = resolve_aenv_auth(args)
            if not http_health_ok(url):
                raise RuntimeError(f"AgentENV server at {url} is not healthy; start AgentENV server first (or omit agentenv from --backends)")
            self.e2b_python = find_e2b_python(args.e2b_python)
        elif kind == "picobox":
            if not Path(args.pbox).is_file():
                raise RuntimeError(f"pbox binary missing: {args.pbox}; pass --pbox")
            if args.load_missing_image:
                regctl = args.regctl or str(self.repo_root / "build/bin/regctl")
                for r in resolved_traces:
                    image = r["image"]
                    if not picobox_image_in_store(image):
                        print(f"[picobox prewarm] importing {image} via regctl...", flush=True)
                        load_picobox_image(regctl, args.pbox, image)

    def ensure_templates_for_trace(self, stem: str, manifest_entry: dict,
                                   key_stem: str | None = None, template_key: str | None = None):
        if self.spec.kind != "asdax":
            return
        key_stem = key_stem or stem
        dedupe_key = template_key or f"stem:{key_stem}"
        if dedupe_key in self._prepared_template_keys:
            tname = self._prepared_template_keys[dedupe_key]
            self.template_names[stem] = tname
            self.template_names[key_stem] = tname
            return
        image = manifest_entry["image"]
        overlay_pool = manifest_entry.get("overlay_pool") or "4G"
        disk = self.args.disk or manifest_entry.get("disk") or "20G"
        info = self.asdax_service.build_template(
            self.spec, image, key_stem, overlay_pool, disk, rebuild=self.args.rebuild_templates,
        )
        tname = info["template"]
        self._prepared_template_keys[dedupe_key] = tname
        self.template_names[stem] = tname
        self.template_names[key_stem] = tname

    def prewarm_trace(self, stem: str, image: str, manifest_entry: dict, batch_dir: Path, trace_idx: int) -> float | None:
        if self.args.skip_prewarm:
            return None
        kind = self.spec.kind
        wdir = batch_dir / f"prewarm-{self.spec.label}-{stem}"
        wdir.mkdir(parents=True, exist_ok=True)
        t0 = time.monotonic()
        try:
            if kind == "asdax":
                s = self._new_session(stem)
                s.start(image, self.args.memory, stem, wdir)
                time.sleep(1.0)
                s.cleanup()
            elif kind == "agentenv":
                s = AgentenvSession(self.args, self.spec)
                s.start(image, self.args.memory, stem, wdir)
                time.sleep(2.0)
                s.cleanup()
            else:
                return None
        finally:
            try:
                if 's' in locals():
                    s.cleanup()
            except Exception:
                pass
        dt = round(time.monotonic() - t0, 3)
        print(f"[prewarm] {self.spec.label} {stem}: {dt:.2f}s", flush=True)
        return dt

    def _new_session(self, stem: str | None = None):
        if self.spec.kind == "asdax":
            if not stem or stem not in self.template_names:
                raise RuntimeError(f"template for {stem} was not prepared")
            tname = self.template_names[stem]
            ram_bytes = round_huge(parse_size(self.args.memory))
            return AsdaxSession(self.args, self.asdax_service, self.spec, tname, ram_bytes)
        if self.spec.kind == "agentenv":
            return AgentenvSession(self.args, self.spec)
        return PicoboxSession(self.args, self.spec)

    def make_session(self, stem: str):
        return self._new_session(stem)

    def make_monitor(self, session, run_dir: Path, sampler):
        return session.make_monitor(run_dir, sampler)

    def reference_pids(self) -> tuple[list[int], list[int]]:
        """Returns (ublk_daemon_pids, serve_pids) for supplementary host CPU/RSS counters."""
        if self.spec.kind == "asdax" and self.asdax_service is not None:
            return self.asdax_service.helper_pids()
        return find_daemon_pids(Path(self.args.asdax_state_dir), "other"), []
