//! The guest agent: the small program in the initramfs (`guest/agent.c`) that
//! runs commands and moves files for `asdax sandbox exec|pull|push`.
//!
//! Every VM owns one virtio-vsock cid, the same number as its envd port, and
//! its agent listens on [`PORT`].  The service carries one request per HTTP
//! call through to the agent and streams the answer back.  A request is a
//! text line announcing the raw bytes that follow it; an answer is a run of
//! such frames, so file contents and command output never need escaping and
//! nothing has to be held whole to be sized first.

use std::io;
use std::os::fd::{FromRawFd, OwnedFd};
use std::os::unix::net::UnixStream as StdUnixStream;
use std::path::Path;
use std::pin::Pin;
use std::task::{Context as TaskContext, Poll};
use std::time::Duration;

use anyhow::{Context, Result, bail};
use axum::body::Body;
use bytes::{Bytes, BytesMut};
use futures::{Stream, TryStreamExt};
use tokio::io::{AsyncRead, AsyncReadExt, AsyncWrite, AsyncWriteExt, ReadBuf};
use tokio::net::UnixStream;
use tokio::time::timeout;

use crate::sandbox::{App, NotFound};
use crate::vmm::AgentTransport;

/// Port the agent listens on inside the guest.
pub const PORT: u16 = 1024;

/// The longest line the agent accepts or sends.
const LINE_MAX: usize = 512;

/// The host side of every guest's vsock: QEMU hands the guest's virtqueues to
/// the `vhost_vsock` module through this device.
const VHOST_VSOCK: &str = "/dev/vhost-vsock";

/// A guest that is up refuses a connection at once when nobody listens; one
/// that is wedged would hold connect(2) far longer than anyone wants to wait.
const CONNECT_LIMIT: Duration = Duration::from_secs(10);

/// Whether VMs can get their vsock device on this host.
pub fn available() -> bool {
    Path::new(VHOST_VSOCK).exists()
}

pub fn require() -> Result<()> {
    anyhow::ensure!(
        available(),
        "{VHOST_VSOCK} is missing: the guest agent needs the vhost_vsock module (modprobe vhost_vsock)"
    );
    Ok(())
}

/// One command for the guest's `/bin/sh -c`.
pub struct Exec<'a> {
    /// Directory to chroot into inside the guest first.
    pub root: Option<&'a str>,
    /// Working directory inside the guest.
    pub cwd: Option<&'a str>,
    pub command: &'a str,
    pub stdin: &'a [u8],
    /// How long the command may run before the agent kills it.
    pub limit: Option<Duration>,
}

pub fn exec_request(exec: &Exec<'_>) -> Vec<u8> {
    let root = exec.root.unwrap_or_default();
    let cwd = exec.cwd.unwrap_or_default();
    let limit = exec.limit.map_or(0, |limit| limit.as_millis() as u64);
    let mut out = format!(
        "EXEC {} {} {} {} {limit}\n",
        root.len(),
        cwd.len(),
        exec.command.len(),
        exec.stdin.len()
    )
    .into_bytes();
    out.extend_from_slice(root.as_bytes());
    out.extend_from_slice(cwd.as_bytes());
    out.extend_from_slice(exec.command.as_bytes());
    out.extend_from_slice(exec.stdin);
    out
}

pub fn get_request(path: &str) -> Vec<u8> {
    let mut out = format!("GET {}\n", path.len()).into_bytes();
    out.extend_from_slice(path.as_bytes());
    out
}

pub fn put_request(path: &str, mode: u32, data: &[u8]) -> Vec<u8> {
    let mut out = format!("PUT {} {} {mode:o}\n", path.len(), data.len()).into_bytes();
    out.extend_from_slice(path.as_bytes());
    out.extend_from_slice(data);
    out
}

/// One line of an agent answer.
struct Head(String);

impl Head {
    fn op(&self) -> &str {
        self.0.split(' ').next().unwrap_or(&self.0)
    }

    /// The words after the first one, as numbers.
    fn numbers<const N: usize>(&self) -> Result<[u64; N]> {
        let words: Vec<&str> = self.0.split(' ').skip(1).collect();
        let mut numbers = [0u64; N];
        anyhow::ensure!(
            words.len() == N,
            "agent answer '{}' does not carry {N} numbers",
            self.0
        );
        for (number, word) in numbers.iter_mut().zip(words) {
            *number = word
                .parse()
                .with_context(|| format!("agent answer '{}'", self.0))?;
        }
        Ok(numbers)
    }
}

/// Read a line of at most [`LINE_MAX`] bytes, newline stripped.
async fn read_line<R: AsyncRead + Unpin>(reader: &mut R) -> Result<String> {
    let mut line = BytesMut::with_capacity(128);
    loop {
        let mut byte = [0u8; 1];
        let read = reader.read(&mut byte).await?;
        if read == 0 || byte[0] == b'\n' {
            break;
        }
        line.extend_from_slice(&byte);
        anyhow::ensure!(line.len() < LINE_MAX, "agent answer line too long");
    }
    Ok(String::from_utf8_lossy(&line).into_owned())
}

/// `ERR <len>\n<message>`: the agent refused the request.
async fn read_message<R: AsyncRead + Unpin>(reader: &mut R, head: Head) -> Result<String> {
    let [len] = head.numbers()?;
    let mut message = vec![0u8; usize::try_from(len)?];
    reader.read_exact(&mut message).await?;
    Ok(String::from_utf8_lossy(&message).into_owned())
}

/// Copy exactly `len` bytes of the agent's answer to `sink`.
async fn take_to<R: AsyncRead + Unpin, W: AsyncWrite + Unpin>(
    reader: &mut R,
    len: u64,
    sink: &mut W,
) -> Result<()> {
    let copied = tokio::io::copy(&mut reader.take(len), sink).await?;
    anyhow::ensure!(copied == len, "agent answer ended early");
    sink.flush().await?;
    Ok(())
}

/// Read the outcome of an [`Exec`], writing what the command prints to
/// `stdout` and `stderr` as it arrives; the command's exit code.
pub async fn read_exec<R: AsyncRead + Unpin, O: AsyncWrite + Unpin, E: AsyncWrite + Unpin>(
    reader: &mut R,
    stdout: &mut O,
    stderr: &mut E,
) -> Result<i32> {
    loop {
        let head = Head(read_line(reader).await?);
        match head.op() {
            "RC" => return Ok(i32::try_from(head.numbers::<1>()?[0])?),
            "O" => take_to(reader, head.numbers::<1>()?[0], stdout).await?,
            "E" => take_to(reader, head.numbers::<1>()?[0], stderr).await?,
            "ERR" => bail!("guest agent: {}", read_message(reader, head).await?),
            op => bail!("guest agent answered '{op}'"),
        }
    }
}

/// Read a `GET` answer into `sink`; the number of bytes written.
pub async fn read_file<R: AsyncRead + Unpin, W: AsyncWrite + Unpin>(
    reader: &mut R,
    sink: &mut W,
) -> Result<u64> {
    let head = Head(read_line(reader).await?);
    match head.op() {
        "FILE" => {}
        "ERR" => bail!("guest agent: {}", read_message(reader, head).await?),
        op => bail!("guest agent answered '{op}'"),
    }
    let mut total = 0;
    loop {
        let head = Head(read_line(reader).await?);
        match head.op() {
            "CHUNK" => {
                let [len] = head.numbers()?;
                take_to(reader, len, sink).await?;
                total += len;
            }
            "END" => return Ok(total),
            op => bail!("guest agent answered '{op}'"),
        }
    }
}

/// Read the `OK` of a `PUT`.
pub async fn read_ok<R: AsyncRead + Unpin>(reader: &mut R) -> Result<()> {
    let head = Head(read_line(reader).await?);
    match head.op() {
        "OK" => Ok(()),
        "ERR" => bail!("guest agent: {}", read_message(reader, head).await?),
        op => bail!("guest agent answered '{op}'"),
    }
}

/// Connect to `cid`:`port` with a blocking connect(2).
fn connect_vsock(cid: u32, port: u16) -> io::Result<OwnedFd> {
    // SAFETY: every call takes only the values filled in here, and the
    // descriptor is closed or returned on each path.
    unsafe {
        let fd = libc::socket(libc::AF_VSOCK, libc::SOCK_STREAM | libc::SOCK_CLOEXEC, 0);
        if fd < 0 {
            return Err(io::Error::last_os_error());
        }
        let address = libc::sockaddr_vm {
            svm_family: libc::AF_VSOCK as libc::sa_family_t,
            svm_reserved1: 0,
            // The kernel takes svm_port in host byte order.
            svm_port: u32::from(port),
            svm_cid: cid,
            svm_zero: [0; 4],
        };
        let length = std::mem::size_of::<libc::sockaddr_vm>() as libc::socklen_t;
        if libc::connect(fd, (&address as *const libc::sockaddr_vm).cast(), length) < 0 {
            let error = io::Error::last_os_error();
            libc::close(fd);
            return Err(error);
        }
        Ok(OwnedFd::from_raw_fd(fd))
    }
}

/// The agent's end of a VM's vsock.
pub async fn connect(transport: &AgentTransport) -> Result<UnixStream> {
    match transport {
        AgentTransport::VsockCid(cid) => connect_cid(*cid).await,
        AgentTransport::UnixSocket(uds) => crate::firecracker::connect_vsock_port(uds, PORT).await,
    }
}

async fn connect_cid(cid: u16) -> Result<UnixStream> {
    let stream = timeout(
        CONNECT_LIMIT,
        tokio::task::spawn_blocking(move || connect_vsock(u32::from(cid), PORT)),
    )
    .await;
    let stream = match stream {
        Ok(Ok(Ok(stream))) => stream,
        Ok(Ok(Err(error))) => {
            return Err(error).with_context(|| format!("connecting to vsock cid {cid}"));
        }
        Ok(Err(error)) => return Err(error).context("connecting to the guest agent"),
        Err(_) => bail!("connecting to the guest agent of vsock cid {cid} timed out"),
    };
    let stream = StdUnixStream::from(stream);
    stream.set_nonblocking(true)?;
    Ok(UnixStream::from_std(stream)?)
}

/// Carry one agent request into a sandbox and stream its answer back.  The
/// request is written whole before the answer is read: the agent only starts
/// working once it has all of it, so the two never block each other.
pub async fn relay(app: &App, id: &str, request: Body) -> Result<Body> {
    let transport = app
        .agent_transport(id)
        .await
        .ok_or_else(|| NotFound(format!("sandbox {id} not found")))?;
    let mut agent = connect(&transport).await?;
    let mut request = body_reader(request.into_data_stream());
    tokio::io::copy(&mut request, &mut agent).await?;
    // Every request announces its byte length in the header, so the agent
    // never waits for EOF.  On Firecracker, shutting down the host UDS write
    // side would close the receive direction too, so only half-close AF_VSOCK.
    if matches!(transport, AgentTransport::VsockCid(_)) {
        agent.shutdown().await?;
    }
    Ok(Body::from_stream(answer_of(agent)))
}

/// An HTTP body read as a byte stream, the way the agent's answers come back.
pub struct BodyReader {
    body: Box<dyn Stream<Item = io::Result<Bytes>> + Send + Unpin>,
    /// What the body handed over beyond the room the last read had.
    rest: Bytes,
}

pub fn body_reader<S, E>(body: S) -> BodyReader
where
    S: Stream<Item = Result<Bytes, E>> + Send + Unpin + 'static,
    E: Into<Box<dyn std::error::Error + Send + Sync>> + 'static,
{
    BodyReader {
        body: Box::new(body.map_err(io::Error::other)),
        rest: Bytes::new(),
    }
}

impl AsyncRead for BodyReader {
    fn poll_read(
        self: Pin<&mut Self>,
        cx: &mut TaskContext<'_>,
        buf: &mut ReadBuf<'_>,
    ) -> Poll<io::Result<()>> {
        let this = self.get_mut();
        loop {
            // The readers above take one byte per call; a body chunk is
            // bigger, so the rest waits for the next call.
            if !this.rest.is_empty() {
                let take = this.rest.len().min(buf.remaining());
                buf.put_slice(&this.rest[..take]);
                this.rest = this.rest.slice(take..);
                return Poll::Ready(Ok(()));
            }
            match futures::ready!(Pin::new(&mut this.body).poll_next(cx)) {
                None => return Poll::Ready(Ok(())),
                Some(Err(error)) => return Poll::Ready(Err(error)),
                Some(Ok(bytes)) => this.rest = bytes,
            }
        }
    }
}

/// Tracks frame boundaries in an agent answer so the relay can finish the
/// HTTP body at the terminal frame (`RC`, `END`, `OK`, `PONG`, `BYE`, `ERR`).
/// Firecracker's vsock UDS has no half-close: the guest agent would otherwise
/// wait for another request forever instead of closing the stream.
#[derive(Default)]
struct AnswerFraming {
    head: Vec<u8>,
    payload_left: usize,
    done_after_payload: bool,
    done: bool,
}

impl AnswerFraming {
    /// Number of bytes of `buf` that belong to this answer.
    fn take(&mut self, buf: &[u8]) -> usize {
        if self.done {
            return 0;
        }
        let mut used = 0;
        while used < buf.len() {
            if self.payload_left > 0 {
                let take = self.payload_left.min(buf.len() - used);
                self.payload_left -= take;
                used += take;
                if self.payload_left == 0 && self.done_after_payload {
                    self.done = true;
                    break;
                }
                continue;
            }
            let byte = buf[used];
            used += 1;
            if byte != b'\n' {
                if self.head.len() >= LINE_MAX {
                    self.done = true;
                    break;
                }
                self.head.push(byte);
                continue;
            }
            let (op, len) = {
                let line = String::from_utf8_lossy(&self.head);
                let mut words = line.split_whitespace();
                let op = words.next().unwrap_or("").to_string();
                let len = words
                    .next()
                    .and_then(|word| word.parse::<usize>().ok())
                    .unwrap_or(0);
                (op, len)
            };
            self.head.clear();
            match op.as_str() {
                "FILE" => {}
                "O" | "E" | "CHUNK" => self.payload_left = len,
                "ERR" => {
                    self.payload_left = len;
                    self.done_after_payload = true;
                    self.done = len == 0;
                }
                _ => {
                    self.done = true;
                    break;
                }
            }
        }
        used
    }
}

fn answer_of(agent: UnixStream) -> impl futures::Stream<Item = io::Result<Bytes>> + Send + 'static {
    futures::stream::try_unfold(
        (agent, AnswerFraming::default()),
        |(mut agent, mut framing)| async move {
            if framing.done {
                return Ok(None);
            }
            let mut chunk = vec![0u8; 64 << 10];
            let read = agent.read(&mut chunk).await?;
            if read == 0 {
                return Ok(None);
            }
            chunk.truncate(read);
            let used = framing.take(&chunk);
            chunk.truncate(used);
            Ok(Some((Bytes::from(chunk), (agent, framing))))
        },
    )
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn announces_the_lengths_of_what_follows() {
        let request = exec_request(&Exec {
            root: Some("/mnt/user"),
            cwd: None,
            command: "echo hi; cat",
            stdin: b"a\nbinary\xff",
            limit: Some(Duration::from_millis(1500)),
        });
        assert_eq!(
            request,
            b"EXEC 9 0 12 9 1500\n/mnt/userecho hi; cata\nbinary\xff".to_vec()
        );
        assert_eq!(get_request("/tmp/a b"), b"GET 8\n/tmp/a b".to_vec());
        assert_eq!(
            put_request("/x", 0o755, b"hi"),
            b"PUT 2 2 755\n/xhi".to_vec()
        );
    }

    #[tokio::test]
    async fn reads_exec_answers_and_file_chunks() {
        let mut answer = &b"O 3\noutE 1\neE 1\nrO 2\npuE 1\nrRC 7\n"[..];
        let (mut out, mut err) = (Vec::new(), Vec::new());
        assert_eq!(read_exec(&mut answer, &mut out, &mut err).await.unwrap(), 7);
        assert_eq!((out, err), (b"outpu".to_vec(), b"err".to_vec()));

        let mut answer = &b"ERR 10\nno /bin/sh"[..];
        let (mut out, mut err) = (Vec::new(), Vec::new());
        let error = read_exec(&mut answer, &mut out, &mut err)
            .await
            .unwrap_err()
            .to_string();
        assert_eq!(error, "guest agent: no /bin/sh");

        let mut answer = &b"FILE\nCHUNK 4\nwxyzCHUNK 1\n=END\n"[..];
        let mut file = Vec::new();
        assert_eq!(read_file(&mut answer, &mut file).await.unwrap(), 5);
        assert_eq!(file, b"wxyz=".to_vec());

        let mut answer = &b"ERR 16\nx is a directory"[..];
        let error = read_file(&mut answer, &mut Vec::new())
            .await
            .unwrap_err()
            .to_string();
        assert_eq!(error, "guest agent: x is a directory");
        assert!(read_ok(&mut &b"OK\n"[..]).await.is_ok());
    }

    #[tokio::test]
    async fn a_body_chunk_outlives_the_read_it_came_with() {
        let body = futures::stream::iter(vec![Ok::<_, io::Error>(Bytes::from_static(
            b"O 2\no\nE 2\ne\nRC 42\n",
        ))]);
        let mut answer = body_reader(body);
        let (mut out, mut err) = (Vec::new(), Vec::new());
        assert_eq!(
            read_exec(&mut answer, &mut out, &mut err).await.unwrap(),
            42
        );
        assert_eq!((out, err), (b"o\n".to_vec(), b"e\n".to_vec()));
    }

    #[test]
    fn framing_stops_at_the_terminal_frame_across_chunks() {
        let mut framing = AnswerFraming::default();
        let wire = b"O 3\noutE 1\neRC 7\nEXTRA";
        let mut fed = 0;
        let mut out = Vec::new();
        for &byte in wire {
            let used = framing.take(&[byte]);
            if used == 1 {
                out.push(byte);
                fed += 1;
            } else {
                assert!(framing.done);
                break;
            }
        }
        assert!(framing.done);
        assert_eq!(fed, wire.len() - b"EXTRA".len());
        assert_eq!(out, b"O 3\noutE 1\neRC 7\n");

        let mut framing = AnswerFraming::default();
        let err = b"ERR 10\nno /bin/shNEXT";
        assert_eq!(framing.take(err), err.len() - 4);
        assert!(framing.done);

        let mut framing = AnswerFraming::default();
        assert_eq!(framing.take(b"FILE\nCHUNK 4\nwxyzCHUNK 1\n=END\n"), 30);
        assert!(framing.done);
    }

    #[test]
    fn a_head_is_its_word_and_its_numbers() {
        let head = Head("RC 7".into());
        assert_eq!(head.op(), "RC");
        assert_eq!(head.numbers::<1>().unwrap(), [7]);
        assert!(head.numbers::<2>().is_err());
        assert_eq!(Head("END".into()).op(), "END");
        assert!(Head("END".into()).numbers::<1>().is_err());
    }
}
