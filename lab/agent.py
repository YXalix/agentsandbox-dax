"""Client for the guest agent (`guest/agent.c`).

The agent speaks a line of text that announces the raw bytes that follow it,
so nothing needs escaping.  Every request is answered on the same stream:

    EXEC <root> <cwd> <cmd> <stdin> <ms>\\n<blobs>  -> (O <n>\\n<stdout> | E <n>\\n<stderr>)* RC <exit>\\n
    GET <path>\\n<path>                              -> FILE\\n(CHUNK <n>\\n<data>)*END\\n
    PUT <path> <len> <mode>\\n<path><data>           -> OK\\n
    PING\\n                                        -> PONG <version>\\n

Anything the agent refuses comes back as `ERR <len>\\n<message>`.

`Agent.vsock(cid)` and `Agent.serial(path)` open a transport;
`Agent.connect(...)` polls one until the guest answers, which is how a test
waits for its guest to boot.
"""

import io
import os
import shlex
import socket
import time
from dataclasses import dataclass
from typing import BinaryIO, Callable, Optional

PORT = 1024
PROTOCOL = 2
"""The longest line either side writes; the agent refuses longer ones."""
LINE_MAX = 512
CHUNK = 65536


class AgentError(Exception):
    """The agent refused a request, or answered something else."""


class ProcessError(AgentError):
    """A command run through the agent exited with a status of your choosing."""

    def __init__(self, code: int, stdout: bytes, stderr: bytes, command: str):
        said = (stderr or stdout).decode(errors="replace").strip()[-200:]
        super().__init__(f"{command!r} exited with {code}" + (f": {said}" if said else ""))
        self.code = code
        self.stdout = stdout
        self.stderr = stderr
        self.command = command


@dataclass
class ExecResult:
    code: int
    stdout: bytes
    stderr: bytes

    def text(self) -> str:
        return self.stdout.decode(errors="replace")


def shell_command(args, env=None) -> str:
    """The line /bin/sh -c runs: each argument quoted to stay one word."""
    words = [f"{key}={shlex.quote(value)}" for key, value in (env or {}).items()]
    words += [shlex.quote(arg) for arg in args]
    return " ".join(words)


class Agent:
    def __init__(self, sock: socket.socket):
        self._sock = sock
        self._f = sock.makefile("rwb", buffering=0)

    def settimeout(self, seconds: Optional[float]) -> None:
        """Per-send/receive limit; None waits for as long as it takes."""
        self._sock.settimeout(seconds)

    # ---- transports -------------------------------------------------------
    @classmethod
    def vsock(cls, cid: int, port: int = PORT, timeout: float = 5.0) -> "Agent":
        """Connect to the agent of the guest that owns vsock `cid`."""
        if not hasattr(socket, "AF_VSOCK"):
            raise AgentError("this Python has no socket.AF_VSOCK")
        sock = socket.socket(socket.AF_VSOCK, socket.SOCK_STREAM)
        sock.settimeout(timeout)
        try:
            sock.connect((cid, port))
        except OSError:
            sock.close()
            raise
        return cls(sock)

    @classmethod
    def fc_vsock(cls, uds_path: str, port: int = PORT, timeout: float = 5.0) -> "Agent":
        """Connect to the agent through Firecracker's host-side vsock UDS."""
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        sock.settimeout(timeout)
        try:
            sock.connect(uds_path)
            sock.sendall(f"CONNECT {port}\n".encode())
            reply = bytearray()
            while not reply.endswith(b"\n"):
                chunk = sock.recv(1)
                if not chunk or len(reply) >= 64:
                    raise AgentError("firecracker vsock muxer closed during CONNECT")
                reply += chunk
            if not reply.startswith(b"OK "):
                raise AgentError(f"firecracker vsock muxer refused CONNECT {port}: {bytes(reply)!r}")
        except (OSError, AgentError):
            sock.close()
            raise
        return cls(sock)

    @classmethod
    def serial(cls, path: str, timeout: float = 5.0) -> "Agent":
        """Connect to the agent through a virtio-serial chardev socket."""
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        sock.settimeout(timeout)
        try:
            sock.connect(path)
        except OSError:
            sock.close()
            raise
        return cls(sock)

    @classmethod
    def connect(
        cls,
        transport: str,
        target,
        timeout: float = 60.0,
        exited: Callable[[], bool] = lambda: False,
    ) -> "Agent":
        """Poll a transport until the agent answers a ping.

        `exited` lets the caller fail fast when the guest died.  With the
        serial transport the host socket accepts connections before the guest
        has opened its port, so only the ping proves the agent is there.
        """
        deadline = time.monotonic() + timeout
        last: Optional[BaseException] = None
        while True:
            try:
                if transport == "vsock":
                    # An int target is a host AF_VSOCK cid (QEMU vhost-vsock);
                    # a str target is Firecracker's vsock Unix socket path.
                    agent = cls.vsock(target) if isinstance(target, int) else cls.fc_vsock(target)
                else:
                    agent = cls.serial(target)
            except (OSError, AgentError) as error:
                last = error
                agent = None
            if agent is not None:
                try:
                    version = agent.ping()
                    if version != PROTOCOL:
                        raise AgentError(
                            f"the guest agent speaks protocol {version}, this client {PROTOCOL}: "
                            "rebuild the initramfs (make initramfs) and the templates"
                        )
                    # From here on a command may run for as long as it likes.
                    agent.settimeout(None)
                    return agent
                except (OSError, AgentError) as error:
                    last = error
                    agent.close()
            if exited():
                raise AgentError("the guest exited before its agent answered") from last
            if time.monotonic() > deadline:
                raise AgentError(f"the guest agent did not answer within {timeout:.0f}s") from last
            time.sleep(0.2)

    def close(self) -> None:
        try:
            self._f.close()
        except OSError:
            pass

    def __enter__(self) -> "Agent":
        return self

    def __exit__(self, *_: object) -> None:
        self.close()

    # ---- wire helpers -----------------------------------------------------
    def _write(self, data: bytes) -> None:
        # sendall: a plain write() may send part of a large buffer and report
        # the rest as written.
        self._sock.sendall(data)

    def _read(self, count: int) -> bytes:
        data = b""
        while len(data) < count:
            chunk = self._f.read(count - len(data))
            if not chunk:
                raise AgentError("the guest agent closed the connection")
            data += chunk
        return data

    def _line(self) -> bytes:
        line = bytearray()
        while True:
            byte = self._read(1)
            if byte == b"\n":
                return bytes(line)
            line += byte
            if len(line) >= LINE_MAX:
                raise AgentError(f"agent line too long: {line[:80]!r}")

    def _frame(self, *ops: str):
        """The next frame: its op and the words after it, only among `ops`."""
        fields = self._line().split(b" ")
        op = fields[0].decode()
        if op == "ERR":
            (length,) = [int(part) for part in fields[1:]]
            raise AgentError(self._read(length).decode(errors="replace"))
        if op not in ops:
            raise AgentError(f"agent answered {b' '.join(fields)[:120]!r}")
        return op, fields[1:]

    def _head(self, *ops: str) -> list[bytes]:
        return self._frame(*ops)[1]

    def _copy_to(self, count: int, sink: BinaryIO) -> None:
        remaining = count
        while remaining:
            chunk = self._read(min(remaining, CHUNK))
            sink.write(chunk)
            remaining -= len(chunk)

    # ---- requests ---------------------------------------------------------
    def ping(self) -> int:
        self._write(b"PING\n")
        (version,) = self._head("PONG")
        return int(version)

    def poweroff(self) -> None:
        self._write(b"POWEROFF\n")
        self._head("BYE")

    def exec(
        self,
        *args,
        cwd: Optional[str] = None,
        root: Optional[str] = None,
        stdin: bytes = b"",
        timeout: Optional[float] = None,
        env: Optional[dict] = None,
    ) -> ExecResult:
        """Run a command through /bin/sh -c; `timeout` in seconds."""
        if len(args) == 1 and not isinstance(args[0], str):
            args = tuple(args[0])
        out, err = io.BytesIO(), io.BytesIO()
        code = self.exec_sinks(
            args, out, err, cwd=cwd, root=root, stdin=stdin, timeout=timeout, env=env
        )
        return ExecResult(code, out.getvalue(), err.getvalue())

    def check(self, *args, **kwargs) -> ExecResult:
        """`exec`, raising `ProcessError` unless the command exited with 0."""
        result = self.exec(*args, **kwargs)
        if result.code != 0:
            raise ProcessError(result.code, result.stdout, result.stderr, " ".join(map(str, args)))
        return result

    def exec_sinks(
        self,
        args,
        stdout: BinaryIO,
        stderr: BinaryIO,
        cwd: Optional[str] = None,
        root: Optional[str] = None,
        stdin: bytes = b"",
        timeout: Optional[float] = None,
        env: Optional[dict] = None,
    ) -> int:
        """Run a command, streaming what it prints into `stdout`/`stderr`."""
        root_b = (root or "").encode()
        cwd_b = (cwd or "").encode()
        command_b = shell_command(args, env).encode()
        limit_ms = int(timeout * 1000) if timeout else 0
        self._write(
            f"EXEC {len(root_b)} {len(cwd_b)} {len(command_b)} {len(stdin)} {limit_ms}\n".encode()
        )
        self._write(root_b + cwd_b + command_b + stdin)
        # Frames arrive as the command produces them: O for stdout, E for
        # stderr, RC last.
        while True:
            op, fields = self._frame("O", "E", "RC")
            if op == "RC":
                return int(fields[0])
            self._copy_to(int(fields[0]), stdout if op == "O" else stderr)

    def get_to(self, path: str, sink: BinaryIO) -> int:
        """Copy a guest file into `sink`; the number of bytes written."""
        path_b = path.encode()
        self._write(f"GET {len(path_b)}\n".encode() + path_b)
        self._head("FILE")
        total = 0
        while True:
            head = self._line()
            if head == b"END":
                return total
            op, length = head.split(b" ")
            if op != b"CHUNK":
                raise AgentError(f"agent answered {head[:120]!r}")
            self._copy_to(int(length), sink)
            total += int(length)

    def get(self, path: str) -> bytes:
        sink = io.BytesIO()
        self.get_to(path, sink)
        return sink.getvalue()

    def put(self, path: str, data: bytes, mode: int = 0o755) -> None:
        path_b = path.encode()
        self._write(
            f"PUT {len(path_b)} {len(data)} {mode:o}\n".encode() + path_b + data
        )
        self._head("OK")

    def put_file(self, source, path: str, mode: Optional[int] = None) -> None:
        with open(source, "rb") as f:
            data = f.read()
        if mode is None:
            mode = os.stat(source).st_mode & 0o7777
        self.put(path, data, mode)
