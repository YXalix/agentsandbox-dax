use anyhow::{Context, Result};
use clap::Parser;
use std::os::fd::{FromRawFd, OwnedFd};
use std::path::PathBuf;
use std::sync::Arc;
use asdax_ublk::uring::spawn_io_ring_worker;
use tokio::io::Interest;
use tokio::io::unix::AsyncFd;
use tracing_log::log::LevelFilter;

#[derive(Debug, Parser)]
#[command(about = "Manage asdax loop and COW ublk devices")]
struct Args {
    #[arg(long)]
    socket_path: PathBuf,
}

fn main() -> Result<()> {
    let args = Args::parse();
    asdax_ublk::ublk::setup_tracing(None, LevelFilter::Info)?;
    let parent_pid = nix::unistd::getppid();
    let runtime = tokio::runtime::Builder::new_multi_thread()
        .worker_threads(4)
        .enable_all()
        .build()?;
    runtime.block_on(async move {
        let (ctrl_ring, _worker) = spawn_io_ring_worker::<io_uring::squeue::Entry128>(0);
        let server = Arc::new(asdax_ublk::daemon::UblkDaemonServer::new(
            args.socket_path,
            ctrl_ring,
        ));
        let parent_pidfd = pidfd_open(parent_pid)?;
        let parent_pidfd =
            unsafe { AsyncFd::register_with_interest(parent_pidfd, Interest::READABLE)? };
        let shutdown_server = Arc::clone(&server);
        tokio::spawn(async move {
            let mut sigterm =
                tokio::signal::unix::signal(tokio::signal::unix::SignalKind::terminate())?;
            let mut sigint =
                tokio::signal::unix::signal(tokio::signal::unix::SignalKind::interrupt())?;
            tokio::select! {
                _ = sigterm.recv() => {}
                _ = sigint.recv() => {}
                result = parent_pidfd.readable() => {
                    if let Err(error) = result {
                        tracing::warn!(?error, "parent pidfd error");
                    }
                }
            }
            shutdown_server.request_shutdown();
            Ok::<_, std::io::Error>(())
        });
        server.run().await
    })
}

fn pidfd_open(pid: nix::unistd::Pid) -> Result<OwnedFd> {
    let fd = unsafe { libc::syscall(libc::SYS_pidfd_open, pid.as_raw() as libc::c_int, 0) };
    if fd < 0 {
        return Err(std::io::Error::last_os_error()).context("pidfd_open parent");
    }
    Ok(unsafe { OwnedFd::from_raw_fd(fd as i32) })
}
