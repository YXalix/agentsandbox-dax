//! IoRingWorker is a wrapper that doing IO request, async and using io uring under the hood.
//!
//! Each worker will spawn a new thread and create a current_thread tokio runtime.
//! The request is handled using a mpsc channel.
//! Vendored from the AgentENV `storage-util` crate (MIT, see crate LICENSE) and
//! trimmed down to what this daemon needs.
use anyhow::{bail, Context};
use std::cell::OnceCell;
use tokio::sync::{mpsc, oneshot};

use super::uring::AsyncIoRingSQE;
use super::{AsyncIoRing, AsyncIoRingBuilder};

thread_local! {
    /// This is a thread-local uring that will be initialized for each [IoRingWorker].
    /// It can only be access in the thread of [IoRingWorker].
    pub static URING: OnceCell<AsyncIoRing> = const { OnceCell::new() };
    pub static URING128: OnceCell<AsyncIoRing<io_uring::squeue::Entry128>> = const { OnceCell::new() };
}

/// Return the thread-local uring that will only be initialized for `AsyncIoRing`
/// provided by [IoRingWorker].
///
/// Exposed because [spawn_io_ring_worker] and [IoRingWorker] are generic over
/// the SQE type and pick the thread-local ring through this trait.
pub trait TlsRing: Sized {
    fn tls_ring() -> &'static std::thread::LocalKey<OnceCell<Self>>;
}

impl TlsRing for AsyncIoRing<io_uring::squeue::Entry> {
    fn tls_ring() -> &'static std::thread::LocalKey<OnceCell<AsyncIoRing>> {
        &URING
    }
}

impl TlsRing for AsyncIoRing<io_uring::squeue::Entry128> {
    fn tls_ring(
    ) -> &'static std::thread::LocalKey<OnceCell<AsyncIoRing<io_uring::squeue::Entry128>>> {
        &URING128
    }
}

enum IoRingRequest<S: AsyncIoRingSQE = io_uring::squeue::Entry128> {
    Io {
        entry: S,
        tx: oneshot::Sender<std::io::Result<i32>>,
    },
}

/// A wrapper over io uring worker, running on a single thread tokio runtime
pub struct IoRingWorker<S: AsyncIoRingSQE> {
    /// Worker ID
    pub worker_id: usize,
    /// Request receiver
    request_rx: mpsc::UnboundedReceiver<IoRingRequest<S>>,
}

/// A handle that used to communicate with IoRingWorker
#[derive(Clone, Debug)]
pub struct IoRingHandle<S: AsyncIoRingSQE = io_uring::squeue::Entry> {
    pub worker_id: usize,
    request_tx: mpsc::UnboundedSender<IoRingRequest<S>>,
}

/// Spawn a new thread, create an IoRingWorker and a current_thread tokio runtime.
pub fn spawn_io_ring_worker<S>(worker_id: usize) -> (IoRingHandle<S>, std::thread::JoinHandle<()>)
where
    S: AsyncIoRingSQE,
    AsyncIoRing<S>: TlsRing,
{
    let (request_tx, request_rx) = mpsc::unbounded_channel();
    let handle = std::thread::spawn(move || {
        unsafe {
            const PR_SET_IO_FLUSHER: i32 = 57; // include/uapi/linux/prctl.h

            // ignore the error
            let _res = libc::prctl(PR_SET_IO_FLUSHER, 0, 0, 0, 0);
        }
        // TODO: set thread affinity

        let worker = match IoRingWorker::new(worker_id, request_rx) {
            Ok(worker) => worker,
            Err(err) => {
                tracing::error!(?err, "create io ring worker failed");
                return;
            }
        };
        let rt = match tokio::runtime::Builder::new_current_thread()
            .enable_all()
            .on_thread_park(move || {
                let tls_ring = AsyncIoRing::<S>::tls_ring();
                tls_ring.with(|uring| {
                    // if submit via uring failed, we just panic for now, since there
                    // is no easy fallback, currently.
                    if let Some(ring) = uring.get() {
                        let _ = ring
                            .borrow()
                            .submit()
                            .with_context(|| format!("worker {worker_id} submit for io uring"))
                            .inspect_err(|err| {
                                tracing::error!(?err, "on_thread_park callback failed")
                            });
                    }
                })
            })
            .build()
        {
            Ok(rt) => rt,
            Err(err) => {
                tracing::error!(?err, "build tokio runtime for io ring worker failed");
                return;
            }
        };
        let local_set = tokio::task::LocalSet::new();
        local_set.block_on(&rt, worker.run());
        tracing::warn!(worker_id, "io ring worker has exited");
    });
    (
        IoRingHandle {
            worker_id,
            request_tx,
        },
        handle,
    )
}

impl<S> IoRingWorker<S>
where
    S: AsyncIoRingSQE,
    AsyncIoRing<S>: TlsRing,
{
    /// Spawn
    fn new(
        worker_id: usize,
        request_rx: mpsc::UnboundedReceiver<IoRingRequest<S>>,
    ) -> anyhow::Result<Self> {
        // FIXME: different args for different S (128 cal use smaller value)
        let ring = AsyncIoRingBuilder::<S>::new()
            .nr_sparse_buffer(4096)
            .sqe_entries(2048)
            .cqe_entries(4096)
            .build()
            .with_context(|| format!("create io uring for worker {worker_id}"))?;
        // init the uring
        if AsyncIoRing::<S>::tls_ring()
            .with(|uring| uring.set(ring.clone()))
            .is_err()
        {
            bail!("uring for worker {worker_id} has already been initialized");
        }

        Ok(Self {
            worker_id,
            request_rx,
        })
    }

    /// Run the worker event loop
    pub async fn run(mut self) {
        tracing::info!(worker_id = self.worker_id, "IoRingWorker main loop started");
        let Some(uring) = AsyncIoRing::<S>::tls_ring().with(|uring| uring.get().cloned()) else {
            panic!(
                "IoRingWorker {} uring has not been initialized",
                self.worker_id
            );
        };
        tokio::task::spawn_local({
            let uring = uring.clone();
            async move {
                if let Err(err) = uring.handle_completion().await {
                    panic!(
                        "BackendWorker {} uring handle_completion has exited unexpectly: {err:?}",
                        self.worker_id
                    );
                }
            }
        });

        while let Some(request) = self.request_rx.recv().await {
            match request {
                IoRingRequest::Io { entry, tx } => {
                    let uring = uring.clone();
                    tokio::task::spawn_local(async move {
                        let res = match uring.send(entry) {
                            Ok(fut) => Ok(fut.await),
                            Err(err) => Err(err),
                        };
                        let _ = tx.send(res);
                    });
                }
            }
        }
    }
}

impl<S: AsyncIoRingSQE> IoRingHandle<S> {
    pub async fn send_io(&self, entry: S) -> std::io::Result<i32> {
        let (tx, rx) = oneshot::channel();
        let req = IoRingRequest::Io { entry, tx };
        self.request_tx.send(req).map_err(std::io::Error::other)?;
        rx.await.map_err(std::io::Error::other)?
    }
}
