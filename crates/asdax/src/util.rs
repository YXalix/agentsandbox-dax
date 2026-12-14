//! Small process helpers shared by the template and sandbox code paths.

use std::path::Path;
use std::process::{Output, Stdio};
use std::time::Duration;

use anyhow::{Context, Result, anyhow};
use tokio::process::{Child, Command};
use tokio::time::{Instant, sleep, timeout};

/// Spawn a helper process with its output appended to `log`.
///
/// The child asks the kernel for SIGKILL when asdax dies, so a crashed service
/// or an aborted `template build` does not leave VMs behind.
pub fn spawn(mut cmd: Command, log: &Path) -> Result<Child> {
    let output = std::fs::OpenOptions::new()
        .create(true)
        .append(true)
        .open(log)?;
    // SAFETY: pre_exec runs between fork and exec, where only
    // async-signal-safe calls are allowed; prctl is one.
    unsafe {
        cmd.pre_exec(|| {
            libc::prctl(libc::PR_SET_PDEATHSIG, libc::SIGKILL);
            Ok(())
        });
    }
    cmd.kill_on_drop(true);
    cmd.stdin(Stdio::null())
        .stdout(output.try_clone()?)
        .stderr(output);
    let child = cmd
        .spawn()
        .with_context(|| format!("spawn {:?}", cmd.as_std()))?;
    // Written next to the log, for the stale cleanup after a crash.
    if let Some(pid) = child.id() {
        std::fs::write(log.with_extension("pid"), pid.to_string())?;
    }
    Ok(child)
}

/// Whether `child` has exited.
pub fn exited(child: &mut Child) -> bool {
    child.try_wait().ok().flatten().is_some()
}

/// Wait for `path` to show up, failing if `child` exits first.
pub async fn wait_file(path: &Path, child: &mut Child, what: &str) -> Result<()> {
    let deadline = Instant::now() + Duration::from_secs(10);
    while !path.exists() {
        anyhow::ensure!(
            !exited(child),
            "{what}: process exited, see its log next to {}",
            path.display()
        );
        anyhow::ensure!(Instant::now() < deadline, "timed out waiting for {what}");
        sleep(Duration::from_millis(50)).await;
    }
    Ok(())
}

/// Wait until `needle` appears on the guest's serial console log.
pub async fn wait_console(
    log: &Path,
    needle: &str,
    child: &mut Child,
    limit: Duration,
) -> Result<()> {
    let deadline = Instant::now() + limit;
    loop {
        if let Ok(console) = std::fs::read_to_string(log)
            && console.contains(needle)
        {
            return Ok(());
        }
        if let Some(status) = child.try_wait()? {
            anyhow::bail!("qemu exited with {status} before '{needle}'");
        }
        anyhow::ensure!(
            Instant::now() < deadline,
            "timed out waiting for '{needle}'"
        );
        sleep(Duration::from_millis(100)).await;
    }
}

/// Wait up to `grace` for a normal exit; false if the child is still running.
pub async fn wait_exit(child: &mut Child, grace: Duration) -> bool {
    matches!(timeout(grace, child.wait()).await, Ok(Ok(_)))
}

/// A host port that is free right now.
pub fn free_port() -> Result<u16> {
    let listener = std::net::TcpListener::bind("127.0.0.1:0")?;
    Ok(listener.local_addr()?.port())
}

/// Run a short-lived host tool and fail with its stderr otherwise.
pub async fn run(program: &Path, args: &[&std::ffi::OsStr]) -> Result<()> {
    let output = Command::new(program)
        .args(args)
        .output()
        .await
        .with_context(|| format!("run {}", program.display()))?;
    anyhow::ensure!(
        output.status.success(),
        "{} failed ({}): {}",
        program.display(),
        output.status,
        String::from_utf8_lossy(&output.stderr).trim(),
    );
    Ok(())
}

pub async fn run_with_timeout(
    program: &Path,
    args: &[&std::ffi::OsStr],
    limit: Duration,
) -> Result<()> {
    timeout(limit, run(program, args))
        .await
        .map_err(|_| anyhow!("{} timed out after {}s", program.display(), limit.as_secs()))?
}

pub async fn output_with_timeout(command: &mut Command, limit: Duration) -> Result<Output> {
    let description = format!("{:?}", command.as_std());
    timeout(limit, command.output())
        .await
        .map_err(|_| anyhow!("{description} timed out after {}s", limit.as_secs()))?
        .with_context(|| format!("run {description}"))
}
