//! asdax: microVM sandboxes (QEMU or Firecracker) with centrally managed ublk
//! memory and ext4/overlayfs root filesystems served by ublk, virtio-pmem or daxfs.

mod agent;
mod api;
mod client;
mod config;
mod firecracker;
mod oci;
mod overlay;
mod proxy;
mod qemu;
mod qmp;
mod sandbox;
mod template;
mod ublk;
mod util;
mod vmm;

use std::net::SocketAddr;

use clap::{Parser, Subcommand};
use tracing_subscriber::EnvFilter;

use crate::config::{Artefacts, Config};

#[derive(Parser)]
#[command(
    name = "asdax",
    version,
    about = "QEMU/Firecracker + ublk COW + ext4/overlayfs sandbox service speaking the E2B API"
)]
struct Cli {
    #[command(flatten)]
    artefacts: Artefacts,
    /// The running service that the sandbox commands talk to
    #[arg(
        long,
        global = true,
        env = "ASDAX_API_URL",
        default_value = "http://127.0.0.1:8000"
    )]
    api_url: String,
    #[command(subcommand)]
    command: Command,
}

#[derive(Subcommand)]
enum Command {
    /// Serve sandboxes over the E2B API
    Serve {
        #[arg(long, default_value = "0.0.0.0:8000")]
        listen: SocketAddr,
        /// Host ports for the per-sandbox envd forwards: min-max
        #[arg(long, default_value = "20000-40000")]
        port_range: String,
    },
    /// Build, inspect and delete templates
    Template {
        #[command(subcommand)]
        command: TemplateCommand,
    },
    /// Create, list, inspect and delete sandboxes through a running service
    Sandbox {
        #[command(subcommand)]
        command: client::SandboxCommand,
    },
}

#[derive(Subcommand)]
enum TemplateCommand {
    /// Create a template from a docker image or a rootfs directory
    Build(template::BuildArgs),
    /// List templates
    List {
        /// Print the list as JSON (including snapshot freshness)
        #[arg(long)]
        json: bool,
    },
    /// Delete templates and what they hold
    Delete(template::DeleteArgs),
}

#[tokio::main]
async fn main() {
    // The status is 0 unless something failed — or a command run inside a
    // sandbox exited with something else, which is passed on unchanged.
    let status = match run().await {
        Ok(status) => status,
        Err(error) => {
            eprintln!("asdax: {error:#}");
            1
        }
    };
    std::process::exit(status);
}

async fn run() -> anyhow::Result<i32> {
    tracing_subscriber::fmt()
        .with_writer(std::io::stderr)
        .with_env_filter(
            EnvFilter::try_from_default_env().unwrap_or_else(|_| EnvFilter::new("info")),
        )
        .init();
    let cli = Cli::parse();
    let mut cfg = Config::new(&cli.artefacts)?;
    match cli.command {
        Command::Serve { listen, port_range } => {
            cfg.ports = config::parse_port_range(&port_range)?;
            cfg.check_vm()?;
            let daemon = ublk::Daemon::start(&cfg).await?;
            let result = api::serve(cfg, listen).await;
            daemon.shutdown().await;
            result?;
        }
        Command::Template { command } => match command {
            TemplateCommand::Build(args) => {
                template::validate_build(&args)?;
                template::check_tools(&cfg, &args)?;
                if args.if_fresh && template::reusable(&cfg, &args) {
                    template::print_build_result(&args.name, true, 0.0, args.json);
                } else {
                    cfg.check_vm()?;
                    let daemon = ublk::Daemon::start(&cfg).await?;
                    let started = std::time::Instant::now();
                    let result = template::build(&cfg, &args).await;
                    daemon.shutdown().await;
                    result?;
                    template::print_build_result(
                        &args.name,
                        false,
                        started.elapsed().as_secs_f64(),
                        args.json,
                    );
                }
            }
            TemplateCommand::List { json } => template::list(&cfg, json)?,
            TemplateCommand::Delete(args) => {
                cfg.check_ublk()?;
                let daemon = ublk::Daemon::start(&cfg).await?;
                let result = template::delete(&cfg, &args.names).await;
                daemon.shutdown().await;
                result?;
            }
        },
        Command::Sandbox { command } => return client::run(&cli.api_url, command).await,
    }
    Ok(0)
}
