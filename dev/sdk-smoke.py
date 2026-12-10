#!/usr/bin/env python3
import argparse
import os
from pathlib import Path
import time
import uuid

from e2b import Sandbox
from e2b.sandbox.sandbox_api import SandboxQuery

API_URL = os.environ.get("ASDAX_API_URL", "http://127.0.0.1:8000")
OPTS = {"api_key": "local", "api_url": API_URL, "sandbox_url": API_URL}
ROOT = Path(__file__).resolve().parents[1]


def listed(token):
    paginator = Sandbox.list(
        query=SandboxQuery(metadata={"asdax-smoke": token}), limit=100, **OPTS
    )
    assert paginator.has_next
    items = paginator.next_items()
    assert not paginator.has_next
    return items


def assert_no_residue():
    state = ROOT / "build/state/sandboxes"
    leftovers = list(state.iterdir()) if state.exists() else []
    assert not leftovers, f"sandbox directories left: {leftovers}"
    mounts = Path("/proc/mounts").read_text()
    assert str(state) not in mounts, "sandbox overlay still mounted"
    processes = []
    for entry in Path("/proc").iterdir():
        if not entry.name.isdigit():
            continue
        try:
            cmdline = (entry / "cmdline").read_bytes().replace(b"\0", b" ")
        except (FileNotFoundError, PermissionError, ProcessLookupError):
            continue
        if str(state).encode() in cmdline and (
            b"qemu-system-aarch64" in cmdline or b"virtiofsd" in cmdline
        ):
            processes.append((entry.name, cmdline.decode(errors="replace")))
    assert not processes, f"sandbox processes left: {processes}"


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("template", nargs="?", default="test-dax")
    args = parser.parse_args()
    token = uuid.uuid4().hex
    sandboxes = []
    started = time.monotonic()
    try:
        assert not listed(token)
        sandbox = Sandbox.create(
            template=args.template,
            timeout=120,
            metadata={"asdax-smoke": token},
            envs={"ASDAX_SMOKE": "ok"},
            **OPTS,
        )
        sandboxes.append(sandbox)
        create_seconds = time.monotonic() - started

        command_started = time.monotonic()
        result = sandbox.commands.run(
            "printf 'command-ok:%s\\n' \"$ASDAX_SMOKE\"", user="root", timeout=30
        )
        command_seconds = time.monotonic() - command_started
        assert result.exit_code == 0, result
        assert result.stdout.strip() == "command-ok:ok", result.stdout

        handle = sandbox.commands.run(
            "sleep 1; printf background-ok", background=True, user="root", timeout=30
        )
        background = handle.wait()
        assert background.exit_code == 0, background
        assert background.stdout.strip() == "background-ok", background.stdout

        sandbox.files.write("/tmp/asdax-smoke.txt", "file-ok", user="root")
        assert sandbox.files.read("/tmp/asdax-smoke.txt", user="root") == "file-ok"

        for _ in range(2):
            sandboxes.append(
                Sandbox.create(
                    template=args.template,
                    timeout=120,
                    metadata={"asdax-smoke": token},
                    **OPTS,
                )
            )
        paginator = Sandbox.list(
            query=SandboxQuery(metadata={"asdax-smoke": token}), limit=2, **OPTS
        )
        first = paginator.next_items()
        assert len(first) == 2 and paginator.has_next
        second = paginator.next_items()
        assert len(second) == 1 and not paginator.has_next
        assert {item.sandbox_id for item in first + second} == {
            item.sandbox_id for item in sandboxes
        }

        expired = sandboxes[1]
        expired.set_timeout(2)
        deadline = time.monotonic() + 20
        while time.monotonic() < deadline:
            if expired.sandbox_id not in {item.sandbox_id for item in listed(token)}:
                break
            time.sleep(0.5)
        else:
            raise AssertionError("sandbox was not reaped after set_timeout(2)")

        assert sandbox.kill()
        sandboxes.remove(sandbox)
        assert sandboxes[-1].kill()
        sandboxes.pop()
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline and listed(token):
            time.sleep(0.2)
        assert not listed(token)
        assert_no_residue()
        print(
            f"PASS {args.template}: create={create_seconds:.3f}s "
            f"first_command={command_seconds:.3f}s; commands/background/files/"
            "pagination/TTL/kill/residue"
        )
    finally:
        for sandbox in reversed(sandboxes):
            try:
                sandbox.kill()
            except Exception as error:
                print(f"cleanup {sandbox.sandbox_id}: {error}")
        time.sleep(0.5)


if __name__ == "__main__":
    main()
