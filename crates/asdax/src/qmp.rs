//! Minimal QMP client: one request at a time, events are skipped.

use std::path::Path;
use std::time::Duration;

use anyhow::{Context, Result, bail};
use serde_json::{Value, json};
use tokio::io::{AsyncBufReadExt, AsyncWriteExt, BufReader};
use tokio::net::UnixStream;
use tokio::net::unix::{OwnedReadHalf, OwnedWriteHalf};
use tokio::time::timeout;

const COMMAND_TIMEOUT: Duration = Duration::from_secs(5);

pub struct Qmp {
    write: OwnedWriteHalf,
    read: BufReader<OwnedReadHalf>,
}

impl Qmp {
    pub async fn connect(path: &Path) -> Result<Self> {
        let stream = UnixStream::connect(path)
            .await
            .with_context(|| format!("QMP socket {}", path.display()))?;
        let (read, write) = stream.into_split();
        let mut qmp = Self {
            write,
            read: BufReader::new(read),
        };
        loop {
            if qmp.recv().await?.get("QMP").is_some() {
                break; // the greeting
            }
        }
        qmp.execute("qmp_capabilities", json!({})).await?;
        Ok(qmp)
    }

    /// Run `command` and return its `return` member; events sent meanwhile
    /// are dropped.
    pub async fn execute(&mut self, command: &str, args: Value) -> Result<Value> {
        let mut request = json!({ "execute": command });
        if !args.as_object().is_none_or(|args| args.is_empty()) {
            request["arguments"] = args;
        }
        let future = async {
            self.send(&request).await?;
            loop {
                let message = self.recv().await?;
                if let Some(error) = message.get("error") {
                    bail!("QMP {command} failed: {error}");
                }
                if let Some(result) = message.get("return") {
                    return Ok(result.clone());
                }
            }
        };
        timeout(COMMAND_TIMEOUT, future)
            .await
            .with_context(|| format!("QMP {command}"))?
    }

    async fn send(&mut self, message: &Value) -> Result<()> {
        let mut line = message.to_string();
        line.push('\n');
        self.write.write_all(line.as_bytes()).await?;
        self.write.flush().await?;
        Ok(())
    }

    async fn recv(&mut self) -> Result<Value> {
        let mut line = String::new();
        let read = self.read.read_line(&mut line).await?;
        if read == 0 {
            bail!("QMP connection closed");
        }
        Ok(serde_json::from_str(&line)?)
    }
}
