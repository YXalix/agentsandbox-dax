"""Pure-stdlib client for the guest agent over asdax's HTTP relay.

`asdax serve` relays `POST /sandboxes/{id}/agent` straight to the guest's
`guest/agent.c` over vsock (or Firecracker's vsock UDS).  Framing is the agent's
own length-prefixed protocol, so no `e2b` package and no worker subprocess are
needed to run trace steps in asdax sandboxes.
"""

from __future__ import annotations

import http.client
import urllib.error
import urllib.request

NO_PROXY_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))

# Non-interactive /bin/sh: Pager and git pagers stay non-interactive without
# touching pipefail (dash rejects `set -o pipefail`).
SWRAP = "export PAGER=cat MANPAGER=cat GIT_PAGER=cat LESS=-FRX; "


class AgentHttpError(RuntimeError):
    pass


class StreamReader:
    """Buffered reader over any object with `.read1(n)` (HTTPResponse, BytesIO)."""

    def __init__(self, stream):
        self.stream = stream
        self.buf = b""

    def read_exact(self, n: int) -> bytes:
        while len(self.buf) < n:
            chunk = self.stream.read1(max(65536, n - len(self.buf)))
            if not chunk:
                raise AgentHttpError(f"agent stream ended early ({len(self.buf)}/{n} bytes buffered)")
            self.buf += chunk
        out, self.buf = self.buf[:n], self.buf[n:]
        return out

    def read_line(self, limit: int = 4096) -> bytes:
        while b"\n" not in self.buf:
            if len(self.buf) >= limit:
                raise AgentHttpError(f"agent line too long: {self.buf[:80]!r}")
            chunk = self.stream.read1(65536)
            if not chunk:
                raise AgentHttpError("agent stream closed in the middle of a header line")
            self.buf += chunk
        line, self.buf = self.buf.split(b"\n", 1)
        return line


def exec_request(command: str, cwd: str | None = None, root: str | None = None,
                 timeout: float | None = None, stdin: bytes = b"") -> bytes:
    root_b = (root or "").encode()
    cwd_b = (cwd or "").encode()
    cmd_b = command.encode()
    limit_ms = int(timeout * 1000) if timeout else 0
    head = f"EXEC {len(root_b)} {len(cwd_b)} {len(cmd_b)} {len(stdin)} {limit_ms}\n".encode()
    return head + root_b + cwd_b + cmd_b + stdin


def read_exec_reply(stream) -> tuple[int, bytes, bytes]:
    """Read `(O n| E n)* RC code` frames until the terminal RC frame."""
    r = StreamReader(stream) if not isinstance(stream, StreamReader) else stream
    out = bytearray()
    err = bytearray()
    while True:
        fields = r.read_line().split(b" ")
        op = fields[0]
        if op == b"RC":
            return int(fields[1]), bytes(out), bytes(err)
        if op in (b"O", b"E"):
            (length,) = (int(x) for x in fields[1:2])
            data = r.read_exact(length)
            (out if op == b"O" else err).extend(data)
        elif op == b"ERR":
            (length,) = (int(x) for x in fields[1:2])
            raise AgentHttpError(f"guest agent: {r.read_exact(length).decode(errors='replace')}")
        else:
            raise AgentHttpError(f"unexpected agent frame: {b' '.join(fields)[:120]!r}")


class AgentHttp:
    def __init__(self, base_url: str, sandbox_id: str):
        self.base_url = base_url.rstrip("/")
        self.sandbox_id = sandbox_id

    def _post_stream(self, body: bytes, timeout: float) -> http.client.HTTPResponse:
        req = urllib.request.Request(
            f"{self.base_url}/sandboxes/{self.sandbox_id}/agent",
            data=body, method="POST",
            headers={"Content-Type": "application/octet-stream"},
        )
        try:
            return NO_PROXY_OPENER.open(req, timeout=timeout)
        except urllib.error.HTTPError as exc:
            detail = exc.read(4096).decode(errors="replace")
            raise AgentHttpError(f"agent relay HTTP {exc.code}: {detail}") from exc
        except (urllib.error.URLError, OSError, http.client.HTTPException) as exc:
            raise AgentHttpError(f"agent relay unreachable: {exc}") from exc

    def exec(self, command: str, timeout: float, cwd: str | None = None) -> dict:
        body = exec_request(command, cwd=cwd, timeout=timeout)
        resp = self._post_stream(body, timeout=float(timeout) + 60.0)
        try:
            rc, out, err = read_exec_reply(resp)
        except AgentHttpError:
            raise
        except (OSError, http.client.HTTPException) as exc:
            raise AgentHttpError(f"agent stream failed: {exc}") from exc
        finally:
            resp.close()
        return {"rc": rc, "out": out, "err": err, "timed_out": rc == 124}

    def ping(self) -> bool:
        resp = self._post_stream(b"PING\n", timeout=10.0)
        try:
            line = StreamReader(resp).read_line()
            return line.startswith(b"PONG")
        finally:
            resp.close()
