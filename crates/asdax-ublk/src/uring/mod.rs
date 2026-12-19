//! Async io_uring wrapper and a dedicated worker thread, vendored from the
//! AgentENV `storage-util` crate (MIT, see crate LICENSE) and trimmed down to
//! what this daemon needs.

mod id_allocator;
mod uring;
mod worker;

pub use uring::{AsyncIoRing, AsyncIoRingBuilder, RingFuture};
pub use worker::{IoRingHandle, TlsRing, spawn_io_ring_worker};
