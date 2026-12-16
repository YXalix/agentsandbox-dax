use anyhow::{Context, Result, bail};
use std::collections::HashMap;
use std::path::{Path, PathBuf};
use std::sync::Arc;
use std::time::Duration;
use tokio::io::{AsyncBufReadExt, AsyncWriteExt, BufReader};
use tokio::net::{UnixListener, UnixStream};
use tokio::sync::{Mutex, Notify};
use uvm_ublk::{
    UVMUblkCtrlBuilder, UVMUblkDev, UVMUblkDevBuilder, UVMUblkTarget, delete_dev, wait_for_ublk_dev,
};

use crate::protocol::{DaemonRequest, DaemonResponse, LoopDeviceInfo};
use crate::{BasicCowConfig, BasicCowTarget, LoopConfig, LoopTarget};

const WORKER_EXIT_TIMEOUT: Duration = Duration::from_secs(5);
const LOOP_QUEUE_DEPTH: u16 = 128;
const LOOP_IO_BUF_SIZE_KB: u32 = 512;
const COW_QUEUE_DEPTH: u16 = 16;
const COW_IO_BUF_SIZE_KB: u32 = 256;
const COW_CHUNK_SIZE_KB: u32 = 64;

type ControlRing = storage_util::io_ring::IoRingHandle<io_uring::squeue::Entry128>;

enum ManagedDevice {
    Loop(UVMUblkDev<LoopTarget>),
    Cow(UVMUblkDev<BasicCowTarget>),
}

impl ManagedDevice {
    fn dev_id(&self) -> u32 {
        match self {
            Self::Loop(device) => device.dev_id(),
            Self::Cow(device) => device.dev_id(),
        }
    }
}

struct DeviceEntry {
    device: ManagedDevice,
    loop_info: Option<LoopDeviceInfo>,
}

pub struct UblkDaemonServer {
    socket_path: PathBuf,
    ctrl_ring: ControlRing,
    devices: Arc<Mutex<HashMap<u32, DeviceEntry>>>,
    shutdown: Arc<Notify>,
}

impl UblkDaemonServer {
    pub fn new(socket_path: PathBuf, ctrl_ring: ControlRing) -> Self {
        Self {
            socket_path,
            ctrl_ring,
            devices: Arc::new(Mutex::new(HashMap::new())),
            shutdown: Arc::new(Notify::new()),
        }
    }

    pub fn request_shutdown(&self) {
        self.shutdown.notify_one();
    }

    pub async fn run(&self) -> Result<()> {
        if self.socket_path.exists() {
            if UnixStream::connect(&self.socket_path).await.is_ok() {
                bail!("daemon socket {} is in use", self.socket_path.display());
            }
            std::fs::remove_file(&self.socket_path)?;
        }
        if let Some(parent) = self.socket_path.parent() {
            std::fs::create_dir_all(parent)?;
        }
        let listener = UnixListener::bind(&self.socket_path)
            .with_context(|| format!("bind {}", self.socket_path.display()))?;
        tracing::info!(path = %self.socket_path.display(), "ublk daemon listening");

        loop {
            tokio::select! {
                accepted = listener.accept() => {
                    let (stream, _) = accepted?;
                    let devices = Arc::clone(&self.devices);
                    let ctrl_ring = self.ctrl_ring.clone();
                    let shutdown = Arc::clone(&self.shutdown);
                    tokio::spawn(async move {
                        if let Err(error) = handle_connection(stream, devices, ctrl_ring, shutdown).await {
                            tracing::warn!(?error, "daemon request failed");
                        }
                    });
                }
                _ = self.shutdown.notified() => break,
            }
        }

        self.stop_all_devices().await;
        // Remove the socket only when nobody (e.g. a freshly started daemon)
        // has bound it in the meantime — an unconditional remove_file could
        // delete the new daemon's socket, the same race the startup check
        // above guards against.
        if UnixStream::connect(&self.socket_path).await.is_err() {
            let _ = std::fs::remove_file(&self.socket_path);
        }
        tracing::info!("ublk daemon stopped");
        Ok(())
    }

    async fn stop_all_devices(&self) {
        let entries = {
            let mut devices = self.devices.lock().await;
            devices.drain().map(|(_, entry)| entry).collect::<Vec<_>>()
        };
        for entry in entries {
            if let Err(error) = stop_device(self.ctrl_ring.clone(), entry.device).await {
                tracing::warn!(?error, "failed to stop device during shutdown");
            }
        }
    }
}

async fn handle_connection(
    stream: UnixStream,
    devices: Arc<Mutex<HashMap<u32, DeviceEntry>>>,
    ctrl_ring: ControlRing,
    shutdown: Arc<Notify>,
) -> Result<()> {
    let (read, mut write) = stream.into_split();
    let mut line = String::new();
    BufReader::new(read).read_line(&mut line).await?;
    if line.is_empty() {
        return Ok(());
    }
    let request: DaemonRequest = serde_json::from_str(&line)?;
    let response = match request {
        DaemonRequest::Ping => DaemonResponse::Pong,
        DaemonRequest::CreateLoop {
            backing,
            direct_io,
            read_only,
        } => match create_loop(&devices, ctrl_ring, &backing, direct_io, read_only).await {
            Ok((dev_id, device_path)) => DaemonResponse::Created {
                dev_id,
                device_path,
            },
            Err(error) => DaemonResponse::Error {
                message: format!("{error:#}"),
            },
        },
        DaemonRequest::CreateCow { origin, cow } => {
            match create_cow(&devices, ctrl_ring, &origin, &cow).await {
                Ok((dev_id, device_path)) => DaemonResponse::Created {
                    dev_id,
                    device_path,
                },
                Err(error) => DaemonResponse::Error {
                    message: format!("{error:#}"),
                },
            }
        }
        DaemonRequest::Delete { dev_id } => {
            let entry = devices.lock().await.remove(&dev_id);
            match entry {
                Some(entry) => match stop_device(ctrl_ring, entry.device).await {
                    Ok(()) => DaemonResponse::Ok,
                    Err(error) => DaemonResponse::Error {
                        message: format!("{error:#}"),
                    },
                },
                None => match delete_dev(ctrl_ring, dev_id).await {
                    Ok(()) => DaemonResponse::Ok,
                    Err(error) => DaemonResponse::Error {
                        message: format!("{error:#}"),
                    },
                },
            }
        }
        DaemonRequest::List => {
            let devices = devices.lock().await;
            let mut info = devices
                .values()
                .filter_map(|entry| entry.loop_info.clone())
                .collect::<Vec<_>>();
            info.sort_by_key(|device| device.id);
            DaemonResponse::Devices { devices: info }
        }
        DaemonRequest::Shutdown => {
            shutdown.notify_one();
            DaemonResponse::Ok
        }
    };
    let mut json = serde_json::to_vec(&response)?;
    json.push(b'\n');
    write.write_all(&json).await?;
    Ok(())
}

async fn create_loop(
    devices: &Arc<Mutex<HashMap<u32, DeviceEntry>>>,
    ctrl_ring: ControlRing,
    backing: &Path,
    direct_io: bool,
    read_only: bool,
) -> Result<(u32, PathBuf)> {
    let backing = backing.canonicalize()?;
    let target = LoopTarget::new(&LoopConfig {
        backing: backing.clone(),
        direct_io,
        read_only,
    })?;
    let device = start_device(ctrl_ring, target, LOOP_QUEUE_DEPTH, LOOP_IO_BUF_SIZE_KB).await?;
    let dev_id = device.dev_id();
    let device_path = device.device_path().to_path_buf();
    devices.lock().await.insert(
        dev_id,
        DeviceEntry {
            device: ManagedDevice::Loop(device),
            loop_info: Some(LoopDeviceInfo {
                id: dev_id,
                backing,
                direct_io,
            }),
        },
    );
    Ok((dev_id, device_path))
}

async fn create_cow(
    devices: &Arc<Mutex<HashMap<u32, DeviceEntry>>>,
    ctrl_ring: ControlRing,
    origin: &Path,
    cow: &Path,
) -> Result<(u32, PathBuf)> {
    let target = BasicCowTarget::new(&BasicCowConfig {
        origin: origin.canonicalize()?,
        cow: cow.canonicalize()?,
        origin_dio: false,
        cow_dio: false,
        chunksize_kb: COW_CHUNK_SIZE_KB,
    })?;
    let device = start_device(ctrl_ring, target, COW_QUEUE_DEPTH, COW_IO_BUF_SIZE_KB).await?;
    let dev_id = device.dev_id();
    let device_path = device.device_path().to_path_buf();
    devices.lock().await.insert(
        dev_id,
        DeviceEntry {
            device: ManagedDevice::Cow(device),
            loop_info: None,
        },
    );
    Ok((dev_id, device_path))
}

async fn start_device<T: UVMUblkTarget>(
    ctrl_ring: ControlRing,
    target: T,
    queue_depth: u16,
    io_buf_size_kb: u32,
) -> Result<UVMUblkDev<T>> {
    let ctrl = UVMUblkCtrlBuilder::new()
        .name(T::DEV_NAME)
        .depth(queue_depth)
        .max_io_buf_bytes(io_buf_size_kb * 1024)
        .build(ctrl_ring.clone())?;
    let mut device = UVMUblkDevBuilder::new(ctrl)
        .set_target(target)
        .build()
        .await?;
    let dev_id = device.dev_id();
    if let Err(error) = device.start().await {
        cleanup_failed_start(ctrl_ring, device).await;
        return Err(error);
    }
    if let Err(error) = wait_for_ublk_dev(dev_id) {
        cleanup_failed_start(ctrl_ring, device).await;
        return Err(error);
    }
    Ok(device)
}

async fn cleanup_failed_start<T: UVMUblkTarget>(ctrl_ring: ControlRing, device: UVMUblkDev<T>) {
    let dev_id = device.dev_id();
    let mut device = device;
    quiesce_device(&mut device).await;
    drop(device);
    if let Err(error) = delete_dev(ctrl_ring, dev_id).await {
        tracing::warn!(
            dev_id,
            ?error,
            "failed to clean up device after start failure"
        );
    }
}

async fn quiesce_device<T: UVMUblkTarget>(device: &mut UVMUblkDev<T>) {
    let dev_id = device.dev_id();
    if let Err(error) = device.ctrl.stop_dev().await {
        tracing::warn!(dev_id, ?error, "failed to stop device before delete");
        return;
    }
    if let Err(error) = tokio::time::timeout(WORKER_EXIT_TIMEOUT, device.wait_for_bg_tasks()).await
    {
        tracing::warn!(dev_id, ?error, "timed out waiting for queue workers");
    }
}

async fn stop_device(ctrl_ring: ControlRing, mut device: ManagedDevice) -> Result<()> {
    let dev_id = device.dev_id();
    match &mut device {
        ManagedDevice::Loop(device) => quiesce_device(device).await,
        ManagedDevice::Cow(device) => quiesce_device(device).await,
    }
    drop(device);
    delete_dev(ctrl_ring, dev_id)
        .await
        .with_context(|| format!("delete device {dev_id}"))
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::UblkDaemonClient;

    #[tokio::test]
    #[ignore = "requires root and ublk_drv"]
    async fn loop_and_cow_devices_support_io_and_delete() {
        let suffix = format!(
            "{}-{}",
            std::process::id(),
            std::time::SystemTime::now()
                .duration_since(std::time::UNIX_EPOCH)
                .unwrap()
                .as_nanos()
        );
        let socket_path = std::env::temp_dir().join(format!("asdax-ublk-test-{suffix}.sock"));
        let backing = std::env::temp_dir().join(format!("asdax-ublk-test-{suffix}.raw"));
        let cow = std::env::temp_dir().join(format!("asdax-ublk-test-{suffix}-cow.raw"));
        std::fs::File::create(&backing)
            .unwrap()
            .set_len(16 << 20)
            .unwrap();
        std::fs::File::create(&cow)
            .unwrap()
            .set_len(16 << 20)
            .unwrap();

        let (ctrl_ring, _worker) =
            storage_util::io_ring::spawn_io_ring_worker::<io_uring::squeue::Entry128>(0);
        let server = std::sync::Arc::new(UblkDaemonServer::new(socket_path.clone(), ctrl_ring));
        let server_task = {
            let server = Arc::clone(&server);
            tokio::spawn(async move { server.run().await })
        };
        let client = UblkDaemonClient::new(&socket_path);
        for _ in 0..100 {
            if client.ping().await.is_ok() {
                break;
            }
            tokio::time::sleep(Duration::from_millis(20)).await;
        }
        client.ping().await.unwrap();

        let (loop_id, loop_path) = client.create_loop(&backing, false, false).await.unwrap();
        let fd = std::fs::OpenOptions::new()
            .read(true)
            .write(true)
            .open(loop_path)
            .unwrap();
        use std::os::unix::fs::FileExt;
        let payload = [0x5a; 4096];
        fd.write_all_at(&payload, 4096).unwrap();
        let mut readback = [0; 4096];
        fd.read_exact_at(&mut readback, 4096).unwrap();
        assert_eq!(readback, payload);
        assert_eq!(client.list().await.unwrap().len(), 1);
        drop(fd);
        client.delete(loop_id).await.unwrap();

        let (cow_id, cow_path) = client.create_cow(&backing, &cow).await.unwrap();
        let fd = std::fs::OpenOptions::new()
            .read(true)
            .write(true)
            .open(cow_path)
            .unwrap();
        fd.write_all_at(&payload, 8192).unwrap();
        fd.read_exact_at(&mut readback, 8192).unwrap();
        assert_eq!(readback, payload);
        drop(fd);
        client.delete(cow_id).await.unwrap();
        assert!(client.list().await.unwrap().is_empty());

        client.shutdown().await.unwrap();
        server_task.await.unwrap().unwrap();
        let _ = std::fs::remove_file(socket_path);
        let _ = std::fs::remove_file(backing);
        let _ = std::fs::remove_file(cow);
    }
}
