"""Minimal E2B SDK 2.46 worker subprocess wrapper (parent side is pure stdlib)."""

from __future__ import annotations

import json
import os
from pathlib import Path
import select
import shutil
import subprocess
import sys
import time

E2B_WORKER_CODE = r"""
import base64, json, sys, traceback
from e2b import Sandbox, CommandExitException, TimeoutException

api_url = None
sandbox_url = None
api_key = None
import os
api_url = os.environ.get("E2B_HELPER_API_URL")
sandbox_url = os.environ.get("E2B_HELPER_SANDBOX_URL") or api_url
api_key = os.environ.get("E2B_HELPER_API_KEY") or "local"
sandbox = None

def b64(s):
    if s is None:
        return ""
    raw = s if isinstance(s, bytes) else str(s).encode("utf-8", errors="replace")
    return base64.b64encode(raw).decode("ascii")

proto_out = sys.stdout
sys.stdout = sys.stderr

for line in sys.stdin:
    line = line.strip()
    if not line:
        continue
    try:
        req = json.loads(line)
    except Exception:
        continue
    op = req.get("op")
    resp = {"seq": req.get("seq"), "ok": True}
    try:
        if op == "create":
            kw = {
                "template": req["template"],
                "timeout": req.get("timeout") or 3600,
                "api_url": api_url, "sandbox_url": sandbox_url, "api_key": api_key,
                "request_timeout": req.get("request_timeout") or 300,
            }
            if req.get("metadata"):
                kw["metadata"] = req["metadata"]
            sandbox = Sandbox.create(**kw)
            resp["sandbox_id"] = sandbox.sandbox_id
        elif op == "connect":
            sandbox = Sandbox.connect(
                req["sandbox_id"], api_url=api_url, sandbox_url=sandbox_url,
                api_key=api_key, request_timeout=60,
            )
            resp["sandbox_id"] = sandbox.sandbox_id
        elif op == "exec":
            if sandbox is None:
                raise RuntimeError("worker has no sandbox")
            handle = sandbox.commands.run(
                req["cmd"], background=True, timeout=req["timeout"],
                request_timeout=req["timeout"] + 30, user=req["user"], cwd=req["cwd"],
            )
            try:
                r = handle.wait()
                resp.update({"rc": r.exit_code, "out": b64(r.stdout), "err": b64(r.stderr), "timed_out": False})
            except CommandExitException as e:
                resp.update({"rc": e.exit_code, "out": b64(e.stdout), "err": b64(e.stderr), "timed_out": False})
            except TimeoutException as e:
                resp.update({
                    "rc": None, "out": b64(getattr(e, "stdout", None)),
                    "err": b64(getattr(e, "stderr", None)), "timed_out": True,
                })
        else:
            resp.update({"ok": False, "error": "unknown op"})
    except Exception as e:
        resp.update({"ok": False, "error": f"{type(e).__name__}: {e}", "trace": traceback.format_exc()[-1500:]})
    proto_out.write(json.dumps(resp) + "\n")
    proto_out.flush()
"""


def find_e2b_python(requested: str | None) -> str:
    candidates = [requested] if requested else [
        sys.executable,
        "/home/nashzhou/code/agent-workload-benchmark-suite/benchmark/agent_replay/.venv/bin/python",
        shutil.which("python3"),
    ]
    seen = set()
    for c in candidates:
        if not c or c in seen:
            continue
        seen.add(c)
        resolved = shutil.which(c) or c
        if not Path(resolved).is_file():
            continue
        p = subprocess.run([resolved, "-c", "import e2b"], capture_output=True, timeout=15)
        if p.returncode == 0:
            return resolved
    raise RuntimeError("no Python with `e2b` package found; pass --e2b-python /path/to/python")


class E2BWorker:
    def __init__(self, python_exe: str, api_url: str, api_key: str, stderr_path: Path, sandbox_url: str | None = None):
        self.stderr_path = stderr_path
        self.err_file = open(stderr_path, "wb")
        env = dict(os.environ)
        env.update({
            "E2B_HELPER_API_URL": api_url,
            "E2B_HELPER_SANDBOX_URL": sandbox_url or api_url,
            "E2B_HELPER_API_KEY": api_key or "local",
        })
        self.proc = subprocess.Popen(
            [python_exe, "-u", "-c", E2B_WORKER_CODE],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=self.err_file, env=env, bufsize=0,
        )
        self.buf = b""
        self.seq = 0

    def call(self, payload: dict, timeout: float):
        self.seq += 1
        seq = self.seq
        data = (json.dumps(dict(payload, seq=seq)) + "\n").encode()
        self.proc.stdin.write(data)
        self.proc.stdin.flush()
        deadline = time.monotonic() + timeout
        while True:
            if b"\n" in self.buf:
                line, self.buf = self.buf.split(b"\n", 1)
                resp = json.loads(line.decode())
                if resp.get("seq") != seq:
                    raise RuntimeError(f"E2B worker response seq mismatch: {resp.get('seq')} != {seq}")
                return resp
            rem = deadline - time.monotonic()
            if rem <= 0:
                raise TimeoutError(f"E2B helper did not respond within {timeout}s")
            ready, _, _ = select.select([self.proc.stdout], [], [], rem)
            if not ready:
                raise TimeoutError(f"E2B helper did not respond within {timeout}s")
            chunk = os.read(self.proc.stdout.fileno(), 1 << 20)
            if not chunk:
                tail = self.stderr_path.read_bytes()[-1000:].decode(errors="replace")
                raise RuntimeError(f"E2B helper exited (rc={self.proc.poll()}): {tail}")
            self.buf += chunk

    def close(self):
        try:
            if self.proc.stdin:
                self.proc.stdin.close()
        except Exception:
            pass
        try:
            self.proc.wait(timeout=5)
        except Exception:
            try:
                self.proc.kill()
                self.proc.wait(timeout=3)
            except Exception:
                pass
        try:
            self.err_file.close()
        except Exception:
            pass
