//! Firecracker microVM backend: HTTP API over a Unix socket and native snapshots.
//!
//! Unlike QEMU, Firecracker has a single serial port and no slirp or
//! vhost-vsock:
//! - PID 1 waits at the gate on a vsock listener (`agent gate 1025`), which
//!   survives the vsock reset Firecracker performs across snapshot/restore.
//! - Each VM gets a TAP device with a `/30` link; a small in-process TCP
//!   forwarder stands in for QEMU's `hostfwd` from `127.0.0.1:<port>` to the
//!   guest's envd.
//! - Template RAM is written to `memory.raw` by `PUT /snapshot/create`.
//!   Sandboxes restore with `mem_backend = File` on their buffered loop over
//!   `memory.raw` (Firecracker maps it `MAP_PRIVATE`, and uses `lseek` for
//!   the size, so a ublk block device works directly), plus drive, pmem,
//!   network and vsock overrides pointing at the sandbox's own resources.

use std::net::Ipv4Addr;
use std::path::{Path, PathBuf};
use std::time::Duration;

use anyhow::{Context, Result, bail};
use bytes::Bytes;
use http_body_util::{BodyExt, Full};
use hyper::{Method, Request, StatusCode};
use hyper_util::rt::TokioIo;
use serde_json::{Value, json};
use tokio::io::{AsyncReadExt, AsyncWriteExt};
use tokio::net::{TcpListener, TcpStream, UnixStream};
use tokio::process::{Child, Command};
use tokio::task::JoinHandle;
use tokio::time::{Instant, sleep, timeout};

use crate::config::Config;
use crate::qemu::ENVD_PORT;
use crate::template::TemplateMeta;
use crate::ublk;
use crate::util;
use crate::vmm::{AgentTransport, Root, RuntimeDir, VmOptions, remove_devices};

/// Vsock port PID 1 listens on while waiting for the template gate.
pub const GATE_PORT: u16 = 1025;

/// Private `/16` carved into per-VM `/30` links (16384 concurrent VMs).
const NET_BASE: Ipv4Addr = Ipv4Addr::new(10, 211, 0, 0);
const NET_SLOTS: u32 = 1 << 14;

pub struct FirecrackerVm {
    child: Child,
    api: FcApi,
    console_log: PathBuf,
    runtime_dir: RuntimeDir,
    devices: Vec<ublk::Device>,
    shared_devices: Vec<ublk::SharedDevice>,
    link: TapLink,
    forwarder: Option<JoinHandle<()>>,
    meta: TemplateMeta,
    root: Root,
    memory: PathBuf,
    vsock_uds: PathBuf,
    tap_active: bool,
}

impl FirecrackerVm {
    pub async fn start(
        cfg: &Config,
        meta: &TemplateMeta,
        dir: &Path,
        options: VmOptions<'_>,
    ) -> Result<Self> {
        let VmOptions {
            port,
            root,
            memory,
            devices,
            shared_devices,
            incoming,
        } = options;
        anyhow::ensure!(
            cfg.firecracker.is_file(),
            "firecracker not found at {} (run make firecracker)",
            cfg.firecracker.display()
        );
        std::fs::create_dir_all(dir)?;
        let runtime_dir = RuntimeDir::create(cfg, dir)?;
        let console_log = dir.join("console.log");
        let link = match TapLink::create(port).await {
            Ok(link) => link,
            Err(error) => {
                remove_devices(cfg, devices, shared_devices).await;
                return Err(error);
            }
        };
        let forwarder = match spawn_forwarder(port, link.guest_ip) {
            Ok(forwarder) => forwarder,
            Err(error) => {
                link.remove().await;
                remove_devices(cfg, devices, shared_devices).await;
                return Err(error);
            }
        };

        let api_sock = runtime_dir.join("fc.sock");
        let vsock_uds = runtime_dir.join("vsock.sock");
        let _ = std::fs::remove_file(&api_sock);
        let _ = std::fs::remove_file(&vsock_uds);

        let mut command = Command::new(&cfg.firecracker);
        command.arg("--api-sock").arg(&api_sock);
        let child = match util::spawn(command, &dir.join("firecracker.log")) {
            Ok(child) => child,
            Err(error) => {
                forwarder.abort();
                link.remove().await;
                remove_devices(cfg, devices, shared_devices).await;
                return Err(error);
            }
        };
        std::fs::write(dir.join("tap"), &link.name)?;

        let api = FcApi { socket: api_sock };
        let mut vm = Self {
            child,
            api,
            console_log,
            runtime_dir,
            devices,
            shared_devices,
            link,
            forwarder: Some(forwarder),
            meta: meta.clone(),
            root: root.clone(),
            memory: memory.to_path_buf(),
            vsock_uds,
            tap_active: true,
        };
        let configured = async {
            vm.wait_api().await?;
            vm.api
                .put("/serial", json!({ "serial_out_path": vm.console_log }))
                .await?;
            if incoming {
                // Only logger, metrics and serial may be configured before
                // LoadSnapshot; everything else comes from the snapshot plus
                // the per-sandbox overrides in `restore`.
                return Ok(());
            }

            vm.api.put("/machine-config", machine_config(meta)).await?;
            vm.api
                .put(
                    "/boot-source",
                    boot_source(cfg, meta, root, &vm.link, guest_dns()),
                )
                .await?;
            for (path, body) in root_devices(meta, root) {
                vm.api.put(path, body).await?;
            }
            vm.api
                .put(
                    "/network-interfaces/eth0",
                    json!({
                        "iface_id": "eth0",
                        "host_dev_name": vm.link.name,
                        "guest_mac": guest_mac(port),
                    }),
                )
                .await?;
            vm.api
                .put(
                    "/vsock/vsock0",
                    json!({ "guest_cid": port, "uds_path": vm.vsock_uds }),
                )
                .await?;
            vm.api.put("/entropy", json!({})).await?;
            if meta.balloon {
                vm.api.put("/balloon", balloon_device()).await?;
            }
            vm.api
                .put("/actions", json!({ "action_type": "InstanceStart" }))
                .await?;
            Ok(())
        }
        .await;
        if let Err(error) = configured {
            vm.shutdown(cfg).await;
            return Err(error);
        }
        Ok(vm)
    }

    pub fn pid(&self) -> Option<u32> {
        self.child.id()
    }

    pub fn agent_transport(&self) -> AgentTransport {
        AgentTransport::UnixSocket(self.runtime_dir.join("vsock.sock"))
    }

    async fn wait_api(&mut self) -> Result<()> {
        let deadline = Instant::now() + Duration::from_secs(10);
        loop {
            if let Ok(status) = self.api.get("/").await
                && status.is_object()
            {
                return Ok(());
            }
            if let Some(exit) = self.child.try_wait()? {
                bail!("firecracker exited with {exit} before its API socket was ready");
            }
            if Instant::now() > deadline {
                bail!("timed out waiting for the firecracker API socket");
            }
            sleep(Duration::from_millis(20)).await;
        }
    }

    pub async fn wait_ready(&mut self, needle: &str, limit: Duration) -> Result<()> {
        util::wait_console(&self.console_log, needle, &mut self.child, limit).await
    }

    /// Pause the booted template VM and write its device state and guest RAM.
    pub async fn snapshot(&mut self, path: &Path) -> Result<()> {
        self.api.patch("/vm", json!({ "state": "Paused" })).await?;
        self.api
            .put(
                "/snapshot/create",
                json!({
                    "snapshot_type": "Full",
                    "snapshot_path": path,
                    "mem_file_path": self.memory,
                }),
            )
            .await?;
        ensure_file(path)
    }

    /// Load `path` onto this sandbox's own root, memory, TAP and vsock, resume
    /// it and release PID 1 from the vsock gate.
    pub async fn restore(&mut self, path: &Path) -> Result<()> {
        ensure_file(path)?;
        let meta = &self.meta;
        let vsock_uds = &self.vsock_uds;
        let _ = std::fs::remove_file(vsock_uds);
        self.api
            .put(
                "/snapshot/load",
                snapshot_load(path, meta, &self.root, &self.memory, &self.link, vsock_uds),
            )
            .await?;
        self.api.patch("/vm", json!({ "state": "Resumed" })).await?;
        self.open_gate(vsock_uds).await
    }

    /// Connect to the guest's vsock gate listener, hand it this sandbox's
    /// link addresses (the snapshot still carries the template VM's `ip=`)
    /// and send `go`.
    async fn open_gate(&self, vsock_uds: &Path) -> Result<()> {
        let deadline = Instant::now() + Duration::from_secs(10);
        let go = format!("go {} {}\n", self.link.guest_ip, self.link.host_ip);
        loop {
            match connect_vsock_port(vsock_uds, GATE_PORT).await {
                Ok(mut stream) => {
                    stream.write_all(go.as_bytes()).await?;
                    stream.flush().await?;
                    return Ok(());
                }
                Err(error) => {
                    if Instant::now() > deadline {
                        return Err(error).context("opening the firecracker vsock gate");
                    }
                    sleep(Duration::from_millis(20)).await;
                }
            }
        }
    }

    /// Terminate the microVM.  Like E2B's kill this is abrupt.
    pub async fn shutdown(mut self, cfg: &Config) {
        if let Some(forwarder) = self.forwarder.take() {
            forwarder.abort();
        }
        if let Some(pid) = self.child.id() {
            // SAFETY: SIGTERM to our own child; Firecracker exits its event loop.
            unsafe {
                libc::kill(pid as libc::pid_t, libc::SIGTERM);
            }
        }
        if !util::wait_exit(&mut self.child, Duration::from_secs(5)).await {
            let _ = self.child.kill().await;
        }
        self.link.remove().await;
        self.tap_active = false;
        remove_devices(
            cfg,
            std::mem::take(&mut self.devices),
            std::mem::take(&mut self.shared_devices),
        )
        .await;
    }
}

impl Drop for FirecrackerVm {
    fn drop(&mut self) {
        if self.tap_active {
            let _ = std::process::Command::new("ip")
                .args(["link", "del", &self.link.name])
                .stdout(std::process::Stdio::null())
                .stderr(std::process::Stdio::null())
                .status();
        }
    }
}

fn ensure_file(path: &Path) -> Result<()> {
    if !path.is_file() {
        bail!("snapshot {} not found", path.display());
    }
    Ok(())
}

/// Connect to Firecracker's host-side vsock muxer and ask for `port`.
/// The caller must not `shutdown(SHUT_WR)` on the returned stream before
/// reading the answer: Firecracker treats a host-side EOF as a full close.
pub async fn connect_vsock_port(uds: &Path, port: u16) -> Result<UnixStream> {
    let mut stream = timeout(Duration::from_secs(5), UnixStream::connect(uds))
        .await
        .with_context(|| format!("connecting to vsock socket {}", uds.display()))??;
    stream
        .write_all(format!("CONNECT {port}\n").as_bytes())
        .await?;
    let mut line = Vec::with_capacity(32);
    while !line.ends_with(b"\n") {
        let mut byte = [0u8; 1];
        let read = timeout(Duration::from_secs(5), stream.read(&mut byte)).await??;
        if read == 0 || line.len() >= 64 {
            bail!("vsock muxer closed before accepting CONNECT {port}");
        }
        line.push(byte[0]);
    }
    let reply = String::from_utf8_lossy(&line);
    if !reply.starts_with("OK ") {
        bail!("vsock muxer refused CONNECT {port}: {}", reply.trim());
    }
    Ok(stream)
}

fn machine_config(meta: &TemplateMeta) -> Value {
    json!({
        "vcpu_count": meta.smp,
        "mem_size_mib": meta.memory_mib,
        "smt": false,
    })
}

fn boot_source(
    cfg: &Config,
    meta: &TemplateMeta,
    root: &Root,
    link: &TapLink,
    dns: Ipv4Addr,
) -> Value {
    let root_arg = match root {
        Root::Ublk { .. } => "aenv_root=ublk",
        Root::Pmem { .. } => "aenv_root=pmem",
        Root::Daxfs { .. } => "aenv_root=daxfs",
    };
    let mut append = format!(
        "console={} reboot=k panic=-1 aenv_gate=vsock ip={}::{}:255.255.255.252::eth0:off:{} {root_arg}",
        meta.arch.console(),
        link.guest_ip,
        link.host_ip,
        dns,
    );
    if let Root::Pmem { .. } = root
        && meta.upper_pmem
    {
        append.push_str(" aenv_upper=pmem");
    }
    if let Root::Daxfs { .. } = root
        && meta.backing_pmem
    {
        append.push_str(" aenv_daxfs_backing=pmem");
    }
    if let Some(fpr_arg) = meta.fpr_kernel_arg() {
        append.push(' ');
        append.push_str(&fpr_arg);
    }
    json!({
        "kernel_image_path": cfg.kernel,
        "initrd_path": cfg.initrd,
        "boot_args": append,
    })
}

/// Balloon with FPR capability and zero target size: the guest enables
/// reporting from its kernel cmdline `page_reporting.page_reporting_order`.
/// Firecracker natively discards reported pages in the snapshot `MAP_PRIVATE`
/// RAM mapping via `remap_anonymous_range` (no host writeback).  Snapshot
/// restore brings the device back from `balloon_device` in the vmstate.
fn balloon_device() -> Value {
    json!({
        "amount_mib": 0,
        "deflate_on_oom": false,
        "stats_polling_interval_s": 0,
        "free_page_hinting": false,
        "free_page_reporting": true,
    })
}

/// Pre-boot `PUT` requests for the root devices, in guest probe order.
fn root_devices(meta: &TemplateMeta, root: &Root) -> Vec<(&'static str, Value)> {
    let mut out = Vec::new();
    match root {
        Root::Ublk { device } => out.push((
            "/drives/root",
            json!({
                "drive_id": "root",
                "path_on_host": device,
                "is_root_device": false,
                "is_read_only": false,
            }),
        )),
        Root::Pmem { lower, upper } => {
            out.push((
                "/pmem/pmem0",
                json!({
                    "id": "pmem0",
                    "path_on_host": lower,
                    "root_device": false,
                    "read_only": true,
                }),
            ));
            if meta.upper_pmem {
                out.push((
                    "/pmem/pmem1",
                    json!({
                        "id": "pmem1",
                        "path_on_host": upper,
                        "root_device": false,
                        "read_only": false,
                    }),
                ));
            } else {
                out.push((
                    "/drives/upper",
                    json!({
                        "drive_id": "upper",
                        "path_on_host": upper,
                        "is_root_device": false,
                        "is_read_only": false,
                    }),
                ));
            }
        }
        Root::Daxfs { region, backing } => {
            out.push((
                "/pmem/pmem0",
                json!({
                    "id": "pmem0",
                    "path_on_host": region,
                    "root_device": false,
                    "read_only": false,
                }),
            ));
            if meta.backing_pmem {
                out.push((
                    "/pmem/pmem1",
                    json!({
                        "id": "pmem1",
                        "path_on_host": backing,
                        "root_device": false,
                        "read_only": true,
                    }),
                ));
            } else {
                out.push((
                    "/drives/backing",
                    json!({
                        "drive_id": "backing",
                        "path_on_host": backing,
                        "is_root_device": false,
                        "is_read_only": true,
                    }),
                ));
            }
        }
    }
    out
}

/// `PUT /snapshot/load` body pointing the snapshotted devices at this VM's
/// memory loop, root devices, TAP and vsock socket.
fn snapshot_load(
    path: &Path,
    meta: &TemplateMeta,
    root: &Root,
    memory: &Path,
    link: &TapLink,
    vsock_uds: &Path,
) -> Value {
    let mut drives = Vec::new();
    let mut pmem = Vec::new();
    match root {
        Root::Ublk { device } => drives.push(json!({ "drive_id": "root", "path_on_host": device })),
        Root::Pmem { lower, upper } => {
            pmem.push(json!({ "id": "pmem0", "path_on_host": lower }));
            if meta.upper_pmem {
                pmem.push(json!({ "id": "pmem1", "path_on_host": upper }));
            } else {
                drives.push(json!({ "drive_id": "upper", "path_on_host": upper }));
            }
        }
        Root::Daxfs { region, backing } => {
            pmem.push(json!({ "id": "pmem0", "path_on_host": region }));
            if meta.backing_pmem {
                pmem.push(json!({ "id": "pmem1", "path_on_host": backing }));
            } else {
                drives.push(json!({ "drive_id": "backing", "path_on_host": backing }));
            }
        }
    }
    json!({
        "snapshot_path": path,
        "mem_backend": { "backend_type": "File", "backend_path": memory },
        "resume_vm": false,
        "drive_overrides": drives,
        "pmem_overrides": pmem,
        "network_overrides": [{ "iface_id": "eth0", "host_dev_name": link.name }],
        "vsock_override": { "uds_path": vsock_uds },
    })
}

struct TapLink {
    name: String,
    host_ip: Ipv4Addr,
    guest_ip: Ipv4Addr,
}

impl TapLink {
    /// Create a TAP device on a free `/30` from the Firecracker pool.  Both
    /// `ip tuntap add` and `ip addr add` fail with EEXIST when another VM
    /// already holds the name or address, so probing needs no shared state.
    async fn create(port: u16) -> Result<Self> {
        let start = u32::from(port) % NET_SLOTS;
        for offset in 0..NET_SLOTS {
            let slot = (start + offset) % NET_SLOTS;
            let base = u32::from(NET_BASE) + slot * 4;
            let name = format!("asdax-{slot}");
            if ip(&["tuntap", "add", "dev", &name, "mode", "tap"])
                .await
                .is_err()
            {
                continue;
            }
            let host_ip = Ipv4Addr::from(base + 1);
            let guest_ip = Ipv4Addr::from(base + 2);
            let cidr = format!("{host_ip}/30");
            if ip(&["addr", "add", &cidr, "dev", &name]).await.is_err() {
                let _ = ip(&["link", "del", &name]).await;
                continue;
            }
            ip(&["link", "set", &name, "up"]).await?;
            ensure_masquerade().await;
            return Ok(Self {
                name,
                host_ip,
                guest_ip,
            });
        }
        bail!("no free /30 link in {NET_BASE}/16 for Firecracker")
    }

    async fn remove(&self) {
        if let Err(error) = ip(&["link", "del", &self.name]).await {
            tracing::debug!("removing TAP {}: {error:#}", self.name);
        }
    }
}

async fn ip(args: &[&str]) -> Result<()> {
    let args: Vec<&std::ffi::OsStr> = args.iter().map(std::ffi::OsStr::new).collect();
    util::run(Path::new("ip"), &args).await
}

/// Best-effort outbound NAT for the Firecracker pool so guests can reach the
/// network when the host forwards IPv4; envd and agent traffic only needs the
/// point-to-point link and the TCP forwarder.
async fn ensure_masquerade() {
    let subnet = format!("{NET_BASE}/16");
    let rule = [
        "-t",
        "nat",
        "-C",
        "POSTROUTING",
        "-s",
        &subnet,
        "!",
        "-d",
        &subnet,
        "-j",
        "MASQUERADE",
    ];
    let exists = Command::new("iptables")
        .args(rule)
        .stdout(std::process::Stdio::null())
        .stderr(std::process::Stdio::null())
        .status()
        .await
        .is_ok_and(|status| status.success());
    if !exists {
        let mut add: Vec<&std::ffi::OsStr> = rule.iter().map(std::ffi::OsStr::new).collect();
        add[2] = std::ffi::OsStr::new("-A");
        if let Err(error) = util::run(Path::new("iptables"), &add).await {
            tracing::debug!("firecracker outbound NAT not installed: {error:#}");
        }
    }
}

/// First usable IPv4 resolver on the host, for the guest's `ip=` boot arg.
fn guest_dns() -> Ipv4Addr {
    std::fs::read_to_string("/etc/resolv.conf")
        .ok()
        .and_then(|text| {
            text.lines()
                .filter_map(|line| line.split_whitespace().collect::<Vec<_>>().get(1).copied())
                .filter_map(|word| word.parse::<Ipv4Addr>().ok())
                .find(|ip| !ip.is_loopback() && !ip.is_unspecified())
        })
        .unwrap_or(Ipv4Addr::new(1, 1, 1, 1))
}

/// Locally administered MAC encoding the host port, unique per VM.
fn guest_mac(port: u16) -> String {
    let [hi, lo] = port.to_be_bytes();
    format!("06:00:{hi:02x}:{lo:02x}:00:02")
}

/// Stand-in for QEMU's `hostfwd`: listen on `127.0.0.1:<port>` and relay each
/// connection to the guest's envd over the TAP link.
fn spawn_forwarder(port: u16, guest_ip: Ipv4Addr) -> Result<JoinHandle<()>> {
    let listener = std::net::TcpListener::bind(("127.0.0.1", port))
        .with_context(|| format!("binding envd forwarder on 127.0.0.1:{port}"))?;
    listener.set_nonblocking(true)?;
    let listener = TcpListener::from_std(listener)?;
    Ok(tokio::spawn(async move {
        loop {
            let Ok((mut inbound, _)) = listener.accept().await else {
                break;
            };
            tokio::spawn(async move {
                if let Ok(mut outbound) = TcpStream::connect((guest_ip, ENVD_PORT)).await {
                    let _ = tokio::io::copy_bidirectional(&mut inbound, &mut outbound).await;
                }
            });
        }
    }))
}

#[derive(Clone)]
struct FcApi {
    socket: PathBuf,
}

impl FcApi {
    async fn get(&self, path: &str) -> Result<Value> {
        self.request(Method::GET, path, None).await
    }

    async fn put(&self, path: &str, body: Value) -> Result<Value> {
        self.request(Method::PUT, path, Some(body)).await
    }

    async fn patch(&self, path: &str, body: Value) -> Result<Value> {
        self.request(Method::PATCH, path, Some(body)).await
    }

    async fn request(&self, method: Method, path: &str, body: Option<Value>) -> Result<Value> {
        let stream = timeout(Duration::from_secs(5), UnixStream::connect(&self.socket))
            .await
            .with_context(|| format!("firecracker API socket {}", self.socket.display()))??;
        let (mut sender, conn) =
            hyper::client::conn::http1::handshake(TokioIo::new(stream)).await?;
        let task = tokio::spawn(conn);
        let payload = match body {
            Some(value) => serde_json::to_vec(&value)?,
            None => Vec::new(),
        };
        let request = Request::builder()
            .method(method.clone())
            .uri(path)
            .header("content-type", "application/json")
            .body(Full::new(Bytes::from(payload)))?;
        let limit = if path.starts_with("/snapshot/") {
            Duration::from_secs(600)
        } else {
            Duration::from_secs(15)
        };
        let response = timeout(limit, sender.send_request(request))
            .await
            .with_context(|| format!("firecracker {method} {path}"))??;
        let status: StatusCode = response.status();
        let bytes = response.into_body().collect().await?.to_bytes();
        drop(sender);
        let _ = task.await;
        if !status.is_success() {
            bail!(
                "firecracker {method} {path} answered {status}: {}",
                String::from_utf8_lossy(&bytes).trim()
            );
        }
        if bytes.is_empty() {
            Ok(Value::Null)
        } else {
            serde_json::from_slice(&bytes).with_context(|| format!("firecracker {method} {path}"))
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::template::{ImageSettings, LowerFs};
    use crate::vmm::{Accel, GuestArch, Mode, Vmm};

    fn meta() -> TemplateMeta {
        TemplateMeta {
            name: "base".into(),
            vmm: Vmm::Firecracker,
            mode: Mode::Pmem,
            memory_mib: 256,
            smp: 2,
            accel: Accel::Kvm,
            cpu: "host".into(),
            arch: GuestArch::X86_64,
            backing: "/state/templates/base/rootfs.erofs".into(),
            lower_fs: LowerFs::Erofs,
            backing_size: 128 << 20,
            rootfs_device: None,
            memory_device: None,
            disk: 2 << 30,
            upper_pmem: false,
            balloon: false,
            fpr_order: 6,
            backing_pmem: false,
            daxfs_backing: None,
            daxfs_backing_size: 0,
            image: ImageSettings::default(),
            build: None,
        }
    }

    fn link() -> TapLink {
        TapLink {
            name: "asdax-20000".into(),
            host_ip: Ipv4Addr::new(10, 211, 0, 1),
            guest_ip: Ipv4Addr::new(10, 211, 0, 2),
        }
    }

    #[test]
    fn boot_args_use_the_vsock_gate_and_static_ip() {
        let cfg = crate::config::test_config("/state");
        let root = Root::Pmem {
            lower: "/state/templates/base/rootfs.erofs".into(),
            upper: "/state/upper.ext4".into(),
        };
        let body = boot_source(&cfg, &meta(), &root, &link(), Ipv4Addr::new(223, 5, 5, 5));
        assert_eq!(
            body["boot_args"],
            "console=ttyS0 reboot=k panic=-1 aenv_gate=vsock ip=10.211.0.2::10.211.0.1:255.255.255.252::eth0:off:223.5.5.5 aenv_root=pmem"
        );

        let upper_meta = TemplateMeta {
            upper_pmem: true,
            ..meta()
        };
        let body = boot_source(&cfg, &upper_meta, &root, &link(), Ipv4Addr::new(1, 1, 1, 1));
        assert!(
            body["boot_args"]
                .as_str()
                .unwrap()
                .ends_with("aenv_root=pmem aenv_upper=pmem")
        );

        let balloon_meta = TemplateMeta {
            balloon: true,
            fpr_order: 6,
            ..meta()
        };
        let body = boot_source(&cfg, &balloon_meta, &root, &link(), Ipv4Addr::new(1, 1, 1, 1));
        assert!(
            body["boot_args"]
                .as_str()
                .unwrap()
                .ends_with("aenv_root=pmem page_reporting.page_reporting_order=6")
        );
        let dev = balloon_device();
        assert_eq!(dev["amount_mib"], 0);
        assert_eq!(dev["free_page_reporting"], true);
    }

    #[test]
    fn root_devices_follow_pmem_order() {
        let root = Root::Daxfs {
            region: "/dev/ublkb5".into(),
            backing: "/dev/ublkb6".into(),
        };
        let meta = TemplateMeta {
            mode: Mode::Daxfs,
            backing_pmem: true,
            ..meta()
        };
        let devices = root_devices(&meta, &root);
        assert_eq!(devices.len(), 2);
        assert_eq!(devices[0].0, "/pmem/pmem0");
        assert_eq!(devices[0].1["path_on_host"], "/dev/ublkb5");
        assert_eq!(devices[0].1["read_only"], false);
        assert_eq!(devices[1].0, "/pmem/pmem1");
        assert_eq!(devices[1].1["path_on_host"], "/dev/ublkb6");
        assert_eq!(devices[1].1["read_only"], true);
    }

    #[test]
    fn snapshot_load_overrides_every_per_vm_resource() {
        let root = Root::Ublk {
            device: "/dev/ublkb9".into(),
        };
        let body = snapshot_load(
            Path::new("/state/templates/base/snapshot.vmstate"),
            &meta(),
            &root,
            Path::new("/dev/ublkb30"),
            &link(),
            Path::new("/run/vm/vsock.sock"),
        );
        assert_eq!(
            body["mem_backend"],
            json!({ "backend_type": "File", "backend_path": "/dev/ublkb30" })
        );
        assert_eq!(
            body["drive_overrides"],
            json!([{ "drive_id": "root", "path_on_host": "/dev/ublkb9" }])
        );
        assert_eq!(body["pmem_overrides"], json!([]));
        assert_eq!(
            body["network_overrides"],
            json!([{ "iface_id": "eth0", "host_dev_name": "asdax-20000" }])
        );
        assert_eq!(
            body["vsock_override"],
            json!({ "uds_path": "/run/vm/vsock.sock" })
        );
        assert_eq!(body["resume_vm"], false);
    }

    #[test]
    fn guest_mac_is_locally_administered_and_unique() {
        assert_eq!(guest_mac(20000), "06:00:4e:20:00:02");
        assert_ne!(guest_mac(20000), guest_mac(20001));
    }
}
