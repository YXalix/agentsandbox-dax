use anyhow::{Context, Result, bail};
use std::path::{Path, PathBuf};
use tokio::io::{AsyncBufReadExt, AsyncWriteExt, BufReader};
use tokio::net::UnixStream;

use crate::protocol::{DaemonRequest, DaemonResponse, LoopDeviceInfo};

pub struct UblkDaemonClient {
    socket_path: PathBuf,
}

impl UblkDaemonClient {
    pub fn new(socket_path: impl Into<PathBuf>) -> Self {
        Self {
            socket_path: socket_path.into(),
        }
    }

    pub fn socket_path(&self) -> &Path {
        &self.socket_path
    }

    async fn call(&self, request: &DaemonRequest) -> Result<DaemonResponse> {
        let stream = UnixStream::connect(&self.socket_path)
            .await
            .with_context(|| format!("connect {}", self.socket_path.display()))?;
        let (read, mut write) = stream.into_split();
        let mut request_json = serde_json::to_vec(request)?;
        request_json.push(b'\n');
        write.write_all(&request_json).await?;
        write.shutdown().await?;

        let mut response = String::new();
        BufReader::new(read).read_line(&mut response).await?;
        let response: DaemonResponse = serde_json::from_str(&response)?;
        if let DaemonResponse::Error { message } = response {
            bail!(message);
        }
        Ok(response)
    }

    pub async fn ping(&self) -> Result<()> {
        match self.call(&DaemonRequest::Ping).await? {
            DaemonResponse::Pong => Ok(()),
            _ => bail!("unexpected ping response"),
        }
    }

    pub async fn create_loop(
        &self,
        backing: &Path,
        direct_io: bool,
        read_only: bool,
    ) -> Result<(u32, PathBuf)> {
        let request = DaemonRequest::CreateLoop {
            backing: backing.to_path_buf(),
            direct_io,
            read_only,
        };
        match self.call(&request).await? {
            DaemonResponse::Created {
                dev_id,
                device_path,
            } => Ok((dev_id, device_path)),
            _ => bail!("unexpected create_loop response"),
        }
    }

    pub async fn create_cow(&self, origin: &Path, cow: &Path) -> Result<(u32, PathBuf)> {
        let request = DaemonRequest::CreateCow {
            origin: origin.to_path_buf(),
            cow: cow.to_path_buf(),
        };
        match self.call(&request).await? {
            DaemonResponse::Created {
                dev_id,
                device_path,
            } => Ok((dev_id, device_path)),
            _ => bail!("unexpected create_cow response"),
        }
    }

    pub async fn delete(&self, dev_id: u32) -> Result<()> {
        match self.call(&DaemonRequest::Delete { dev_id }).await? {
            DaemonResponse::Ok => Ok(()),
            _ => bail!("unexpected delete response"),
        }
    }

    pub async fn list(&self) -> Result<Vec<LoopDeviceInfo>> {
        match self.call(&DaemonRequest::List).await? {
            DaemonResponse::Devices { devices } => Ok(devices),
            _ => bail!("unexpected list response"),
        }
    }

    pub async fn shutdown(&self) -> Result<()> {
        match self.call(&DaemonRequest::Shutdown).await? {
            DaemonResponse::Ok => Ok(()),
            _ => bail!("unexpected shutdown response"),
        }
    }
}
