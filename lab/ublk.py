"""The asdax ublk daemon as a lab tool: a loop device over a file.

    with UblkDaemon() as daemon:
        device = daemon.loop("backing.img", read_only=True)   # /dev/ublkbN
        Vm(..., disks=[(device, True)])

The daemon is the one asdax serves with (`build/bin/asdax-ublk-daemon`),
spoken to over a private socket: one JSON line per connection.  Creating
ublk devices needs root.
"""

import json
import os
import signal
import socket
import subprocess
import tempfile
import time
from typing import Dict, Optional, Tuple

from .arch import ROOT

DAEMON = os.path.join(ROOT, "build", "bin", "asdax-ublk-daemon")


class UblkError(Exception):
    """The daemon refused a request, or is not there."""


class UblkDaemon:
    def __init__(self, log: Optional[str] = None):
        # Unix socket paths cap at 108 bytes; the repo path can be longer.
        handle, self.socket = tempfile.mkstemp(prefix="lab-ublk-", suffix=".sock")
        os.close(handle)
        os.remove(self.socket)
        self.log = log or os.path.join(ROOT, "build", "lab", "ublk-daemon.log")
        self._proc: Optional[subprocess.Popen] = None
        self.devices: list = []

    def call(self, request: Dict) -> Dict:
        """One request, one connection: the daemon answers a single line."""
        try:
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
                sock.settimeout(30)
                sock.connect(self.socket)
                sock.sendall(json.dumps(request).encode() + b"\n")
                sock.shutdown(socket.SHUT_WR)
                answer = b""
                while not answer.endswith(b"\n"):
                    chunk = sock.recv(65536)
                    if not chunk:
                        break
                    answer += chunk
        except OSError as error:
            raise UblkError(f"ublk daemon at {self.socket}: {error}") from error
        try:
            reply = json.loads(answer)
        except ValueError as error:
            raise UblkError(f"ublk daemon answered {answer[:120]!r}") from error
        if reply.get("result") == "error":
            raise UblkError(f"{request['op']}: {reply.get('message')}")
        return reply

    def start(self) -> "UblkDaemon":
        os.makedirs(os.path.dirname(self.log), exist_ok=True)
        with open(self.log, "ab") as log:
            self._proc = subprocess.Popen(
                [DAEMON, "--socket-path", self.socket],
                stdin=subprocess.DEVNULL,
                stdout=log,
                stderr=subprocess.STDOUT,
                start_new_session=True,
            )
        deadline = time.monotonic() + 15
        while True:
            try:
                if self.call({"op": "ping"}).get("result") == "pong":
                    return self
            except UblkError:
                pass
            if self._proc.poll() is not None or time.monotonic() > deadline:
                raise UblkError(
                    f"the ublk daemon did not start; its log is {self.log}"
                )
            time.sleep(0.1)

    def loop(self, backing: str, read_only: bool = True) -> Tuple[int, str]:
        """A read-only direct-I/O loop device over `backing`: (id, device)."""
        reply = self.call(
            {
                "op": "create_loop",
                "backing": os.path.abspath(backing),
                "direct_io": True,
                "read_only": read_only,
            }
        )
        if reply.get("result") != "created":
            raise UblkError(f"create_loop over {backing}: {reply}")
        self.devices.append(reply["dev_id"])
        return reply["dev_id"], reply["device_path"]

    def stop(self) -> None:
        """Delete the devices, shut the daemon down, make sure it is gone."""
        for dev_id in self.devices:
            try:
                self.call({"op": "delete", "dev_id": dev_id})
            except UblkError:
                pass
        self.devices = []
        if self._proc is not None:
            try:
                self.call({"op": "shutdown"})
            except UblkError:
                pass
            try:
                self._proc.wait(timeout=20)
            except subprocess.TimeoutExpired:
                self._proc.send_signal(signal.SIGKILL)
                self._proc.wait()
            self._proc = None
        try:
            os.remove(self.socket)
        except OSError:
            pass

    def __enter__(self) -> "UblkDaemon":
        return self.start()

    def __exit__(self, *_: object) -> None:
        self.stop()
