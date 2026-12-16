//! asdax: QEMU microVM sandboxes with centrally managed ublk memory and
//! ext4/overlayfs root filesystems served by virtiofs DAX, ublk or virtio-pmem.

mod api;
mod client;
mod config;
mod hostexec;
mod oci;
mod overlay;
mod proxy;
mod qemu;
mod qmp;
mod sandbox;
mod template;
mod ublk;
mod util;

use std::net::SocketAddr;

use clap::{Parser, Subcommand};
use tracing_subscriber::EnvFilter;

use crate::config::{Artefacts, Config};

#[derive(Parser)]
#[command(
    name = "asdax",
    version,
    about = "QEMU + ublk COW + ext4/overlayfs sandbox service speaking the E2B API"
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
    List,
    /// Delete templates and what they hold
    Delete(template::DeleteArgs),
}

#[tokio::main]
async fn main() {
    if let Err(error) = run().await {
        eprintln!("asdax: {error:#}");
        std::process::exit(1);
    }
}

async fn run() -> anyhow::Result<()> {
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
            cfg.check()?;
            let daemon = ublk::Daemon::start(&cfg).await?;
            let result = api::serve(cfg, listen).await;
            daemon.shutdown().await;
            result
        }
        Command::Template { command } => match command {
            TemplateCommand::Build(args) => {
                cfg.check()?;
                let daemon = ublk::Daemon::start(&cfg).await?;
                let result = template::build(&cfg, &args).await;
                daemon.shutdown().await;
                result
            }
            TemplateCommand::List => template::list(&cfg),
            TemplateCommand::Delete(args) => {
                cfg.check()?;
                let daemon = ublk::Daemon::start(&cfg).await?;
                let result = template::delete(&cfg, &args.names).await;
                daemon.shutdown().await;
                result
            }
        },
        Command::Sandbox { command } => client::run(&cli.api_url, command).await,
    }
}
