use serde::{Deserialize, Serialize};
use std::path::PathBuf;

#[derive(Debug, Serialize, Deserialize)]
#[serde(tag = "op", rename_all = "snake_case")]
pub enum DaemonRequest {
    Ping,
    CreateLoop {
        backing: PathBuf,
        direct_io: bool,
        read_only: bool,
    },
    CreateCow {
        origin: PathBuf,
        cow: PathBuf,
    },
    Delete {
        dev_id: u32,
    },
    List,
    Shutdown,
}

#[derive(Clone, Debug, PartialEq, Eq, Serialize, Deserialize)]
pub struct LoopDeviceInfo {
    pub id: u32,
    pub backing: PathBuf,
    pub direct_io: bool,
}

#[derive(Debug, Serialize, Deserialize)]
#[serde(tag = "result", rename_all = "snake_case")]
pub enum DaemonResponse {
    Pong,
    Created { dev_id: u32, device_path: PathBuf },
    Devices { devices: Vec<LoopDeviceInfo> },
    Ok,
    Error { message: String },
}
