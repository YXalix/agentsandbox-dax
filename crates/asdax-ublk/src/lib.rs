//! asdax ublk device daemon: loop / COW devices over ublk, driven through
//! io_uring. The `ublk` and `uring` modules are vendored from the AgentENV
//! crates (`uvm-ublk`, `storage-util`, MIT, see crate LICENSE), trimmed to
//! what this daemon needs.
mod aligned_buffer;
mod client;
mod cow;
pub mod daemon;
mod loop_target;
mod protocol;
pub mod ublk;
pub mod uring;

pub use aligned_buffer::AlignedBuffer;
pub use client::UblkDaemonClient;
pub use cow::{BasicCowConfig, BasicCowTarget};
pub use loop_target::{LoopConfig, LoopTarget};
pub use protocol::{DaemonRequest, DaemonResponse, LoopDeviceInfo};
