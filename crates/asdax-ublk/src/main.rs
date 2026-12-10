use std::io::Write;
use std::path::PathBuf;

use anyhow::{Context, Result, bail};
use asdax_ublk::{BasicCowConfig, BasicCowTarget};
use clap::Parser;
use storage_util::io_ring::spawn_io_ring_worker;
use uvm_ublk::{UVMUblkCtrlBuilder, UVMUblkDevBuilder, wait_for_ublk_dev};

#[derive(Debug, Parser)]
#[command(about = "Serve a raw direct-I/O COW image as a ublk device")]
struct Args {
    #[arg(long)]
    origin: PathBuf,
    #[arg(long)]
    cow: PathBuf,
    #[arg(long, default_value_t = 64)]
    chunksize_kb: u32,
    #[arg(long, default_value_t = u32::MAX)]
    dev_id: u32,
    #[arg(long, default_value_t = 16)]
    depth: u16,
    #[arg(long, default_value_t = 256)]
    io_buf_size_kb: u32,
    #[arg(long)]
    id_file: PathBuf,
}

fn main() -> Result<()> {
    let args = Args::parse();
    let runtime = tokio::runtime::Builder::new_current_thread()
        .enable_all()
        .build()
        .context("build tokio runtime")?;
    runtime.block_on(serve(args))
}

async fn serve(args: Args) -> Result<()> {
    let (ctrl_ring, _worker) = spawn_io_ring_worker::<io_uring::squeue::Entry128>(0);
    let ctrl = UVMUblkCtrlBuilder::new()
        .nr_queues(1)
        .depth(args.depth)
        .max_io_buf_bytes(args.io_buf_size_kb * 1024)
        .dev_id(args.dev_id)
        .name("asdax-cow")
        .build(ctrl_ring)
        .context("build ublk controller")?;
    if !args.origin.is_file() || !args.cow.is_file() {
        bail!("origin and cow must be regular files");
    }
    let target = BasicCowTarget::new(&BasicCowConfig {
        origin: args.origin,
        origin_dio: true,
        cow: args.cow,
        cow_dio: true,
        chunksize_kb: args.chunksize_kb,
    })?;
    let mut device = UVMUblkDevBuilder::new(ctrl)
        .set_target(target)
        .build()
        .await?;
    device.start().await?;
    wait_for_ublk_dev(device.dev_id())?;
    std::fs::write(&args.id_file, format!("{}\n", device.dev_id()))?;
    println!("dev id {} ready", device.dev_id());
    std::io::stdout().flush()?;
    device.wait_for_bg_tasks().await;
    Ok(())
}
