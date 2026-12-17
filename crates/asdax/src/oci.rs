//! OCI images to executable lower layers, without the docker daemon.
//!
//! `regctl` (see `scripts/fetch-regctl.sh`) talks to the registry directly,
//! the way AgentENV does: the resolved manifest gives the digest-keyed cache
//! identity and the image config, `regctl image copy` fetches the layer blobs
//! into an OCI layout, and the layers are then applied in order into a
//! staging tree — OCI whiteouts materialized as real deletions — before the
//! tree is formatted into the template's read-only lower image (EROFS or
//! ext4).
//!
//! Cached lowers live in `state/cache/lower/<manifest-digest>/`, shared OCI
//! layouts in `state/cache/oci/<manifest-digest>/`; both are content-plain
//! and safe to delete. Rebuilding the same image with the same format
//! hard-links the cached lower instead of downloading, extracting and
//! formatting again.

use std::ffi::OsStr;
use std::os::unix::fs::{FileTypeExt, MetadataExt};
use std::path::{Path, PathBuf};
use std::process::Stdio;
use std::time::Duration;

use anyhow::{Context, Result, bail};
use serde::Deserialize;
use sha2::{Digest, Sha256};
use tokio::io::copy;
use tokio::process::Command;
use tracing::info;

use crate::config::Config;
use crate::template::{ImageSettings, LowerFs};
use crate::util;

/// Retries for the short registry round-trips; `regctl image copy` retries
/// on its own.
const ATTEMPTS: u32 = 3;
const RETRY_DELAY: Duration = Duration::from_secs(1);
/// Index-of-index nesting is pathological, not supported (AgentENV caps at
/// the same depth).
const MAX_INDEX_DEPTH: usize = 4;
const INDEX_MEDIA_TYPES: &[&str] = &[
    "application/vnd.oci.image.index.v1+json",
    "application/vnd.docker.distribution.manifest.list.v2+json",
];

pub(crate) struct ImageSource {
    /// `sha256:` digest of the resolved platform manifest; the cache key.
    #[allow(dead_code)]
    pub(crate) digest: String,
    pub(crate) settings: ImageSettings,
    /// The unpacked image tree, absent when a cached lower made the
    /// extraction unnecessary.
    pub(crate) tree: Option<PathBuf>,
}

pub(crate) struct LowerOptions<'a> {
    pub(crate) format: LowerFs,
    /// Writable space baked into the filesystem (the single-layer ublk
    /// rootfs reserves its `--disk` capacity inside the ext4 image).
    pub(crate) extra: u64,
    /// Keeps mode-specific lowers apart in the OCI lower cache.
    pub(crate) cache_scope: &'a str,
    /// Host script run on the extracted tree before formatting; its
    /// fingerprint is added to the cache scope.
    pub(crate) customize: Option<&'a Path>,
}

/// Fill `backing` with the read-only lower for `image`, extracting layer
/// blobs through `scratch` when the cache does not already hold it.
pub(crate) async fn convert_image_to_lower(
    cfg: &Config,
    image: &str,
    scratch: &Path,
    backing: &Path,
    options: LowerOptions<'_>,
) -> Result<ImageSource> {
    let started = std::time::Instant::now();
    let format = options.format;
    let customize = options.customize.map(Customize::load).transpose()?;
    let scope = match &customize {
        Some(custom) => format!(
            "{}-custom-{}",
            options.cache_scope,
            &custom.fingerprint[..12]
        ),
        None => options.cache_scope.to_string(),
    };
    let manifest = fetch_manifest(&cfg.regctl, image).await?;
    let settings = fetch_settings(&cfg.regctl, &manifest.reference, &manifest.value).await?;
    let digest_hex = manifest.digest_hex();

    let cache_dir = cfg.cache().join("lower").join(&digest_hex).join(&scope);
    let cached = cache_dir.join(format.backing_name());
    if cached.is_file() {
        link_or_copy(&cached, backing)?;
        info!(
            image,
            digest = manifest.digest,
            elapsed = %format_elapsed(started.elapsed()),
            "lower cache hit"
        );
        return Ok(ImageSource {
            digest: manifest.digest,
            settings,
            tree: None,
        });
    }

    let layout = cfg.cache().join("oci").join(&digest_hex);
    if !layout_complete(&layout, &manifest.value) {
        let dest = format!("ocidir://{}:asdax", layout.display());
        run_regctl(
            &cfg.regctl,
            &[
                "image",
                "copy",
                "--platform",
                "local",
                &manifest.reference,
                &dest,
            ],
        )
        .await?;
    }
    let layers = manifest.layers()?;
    let staging = extract_layers(&layout, &layers, scratch).await?;
    if let Some(custom) = &customize {
        custom.apply(&staging).await?;
    }
    let fetched = started.elapsed();
    // Write under a temporary name and rename, so an interrupted build
    // cannot leave a half-formatted image at the cached path.
    let writing = cache_dir.join(format!("{}.tmp", format.backing_name()));
    std::fs::create_dir_all(&cache_dir)?;
    format_lower(cfg, format, &staging, &writing, options.extra).await?;
    std::fs::rename(&writing, &cached)?;
    link_or_copy(&cached, backing)?;
    info!(
        image,
        digest = manifest.digest,
        layers = layers.len(),
        fetch = %format_elapsed(fetched),
        total = %format_elapsed(started.elapsed()),
        "lower built"
    );
    Ok(ImageSource {
        digest: manifest.digest,
        settings,
        tree: Some(staging),
    })
}

/// Format an extracted rootfs tree into `backing`, bypassing the cache (used
/// for `--rootfs` directory input, where there is no image digest to key on).
/// `extra` reserves writable space inside the filesystem (see
/// [`convert_image_to_lower`]).
pub(crate) async fn format_lower(
    cfg: &Config,
    format: LowerFs,
    rootfs: &Path,
    backing: &Path,
    extra: u64,
) -> Result<()> {
    match format {
        LowerFs::Ext4 => crate::ublk::make_rootfs(backing, rootfs, extra).await,
        LowerFs::Erofs => {
            // Tail-packed (FLAT_INLINE) inodes do not get S_DAX in the guest,
            // so every binary or library with a partial tail block would be
            // read into the guest page cache instead of mapped off pmem.
            util::run(
                &cfg.mkfs_erofs,
                &[
                    OsStr::new("-Enoinline_data"),
                    backing.as_os_str(),
                    rootfs.as_os_str(),
                ],
            )
            .await
        }
    }
}

/// The manifest fetch result: the parsed platform manifest, its digest, and
/// the reference it was resolved under (digest-qualified once an index
/// stepped in, so blobs can be fetched from the right repository).
struct Manifest {
    value: serde_json::Value,
    reference: String,
    digest: String,
}

impl Manifest {
    fn digest_hex(&self) -> String {
        self.digest.trim_start_matches("sha256:").to_string()
    }

    fn layers(&self) -> Result<Vec<Layer>> {
        let mut layers = Vec::new();
        let entries = self.value["layers"]
            .as_array()
            .context("manifest has no layers array")?;
        for entry in entries {
            let media = entry["mediaType"].as_str().unwrap_or_default();
            let digest = entry["digest"].as_str().context("layer without digest")?;
            let size = entry["size"].as_u64().context("layer without size")?;
            let compression = compression(media)
                .with_context(|| format!("layer {digest}: unsupported media type '{media}'"))?;
            layers.push(Layer {
                digest: digest.to_string(),
                size,
                compression,
            });
        }
        Ok(layers)
    }
}

struct Layer {
    digest: String,
    size: u64,
    compression: Compression,
}

#[derive(Clone, Copy)]
enum Compression {
    None,
    Gzip,
    Zstd,
}

fn compression(media: &str) -> Result<Compression> {
    if media.contains("nondistributable") {
        bail!("nondistributable layers are not supported");
    }
    Ok(if media.ends_with("+gzip") || media.ends_with(".gzip") {
        Compression::Gzip
    } else if media.ends_with("+zstd") || media.ends_with(".zstd") {
        Compression::Zstd
    } else if media.ends_with("+tar") || media.ends_with(".tar") {
        Compression::None
    } else {
        bail!("unknown layer compression in media type '{media}'")
    })
}

/// Resolve `reference` down to a platform image manifest, stepping through
/// indexes by digest. The digest of the returned manifest keys the caches.
async fn fetch_manifest(regctl: &Path, image: &str) -> Result<Manifest> {
    let arch = host_arch()?;
    let mut reference = image.to_string();
    for _ in 0..MAX_INDEX_DEPTH {
        let raw = run_regctl(
            regctl,
            &["manifest", "get", "--format", "raw-body", &reference],
        )
        .await?;
        let value: serde_json::Value = serde_json::from_slice(&raw)
            .with_context(|| format!("parse manifest JSON for {reference}"))?;
        let is_index = value["mediaType"]
            .as_str()
            .is_some_and(|media| INDEX_MEDIA_TYPES.contains(&media))
            || (value["mediaType"].as_str().is_none()
                && value.get("manifests").is_some_and(|m| m.is_array()));
        if !is_index {
            let digest = format!("sha256:{}", sha256_hex(&raw));
            return Ok(Manifest {
                value,
                reference,
                digest,
            });
        }
        let entry = value["manifests"]
            .as_array()
            .context("index has no manifests array")?
            .iter()
            .find(|entry| {
                let platform = &entry["platform"];
                platform["os"].as_str() == Some("linux")
                    && platform["architecture"].as_str() == Some(arch)
            })
            .context(format!("index has no linux/{arch} manifest"))?;
        let digest = entry["digest"]
            .as_str()
            .context("index entry without digest")?
            .to_string();
        let repo = repository_of(&reference)
            .context(format!("derive repository from reference {reference}"))?;
        reference = format!("{repo}@{digest}");
    }
    bail!("manifest index nesting deeper than {MAX_INDEX_DEPTH} levels")
}

/// ENV, WORKDIR and USER from the image config blob, verified against its
/// declared digest. Kept off the layout so a cache hit does not need the
/// layer blobs at all.
async fn fetch_settings(
    regctl: &Path,
    reference: &str,
    manifest: &serde_json::Value,
) -> Result<ImageSettings> {
    let digest = manifest["config"]["digest"]
        .as_str()
        .context("manifest has no config digest")?;
    let repo = repository_of(reference)
        .context(format!("derive repository from reference {reference}"))?;
    let bytes = run_regctl(regctl, &["blob", "get", repo, digest]).await?;
    verify_digest(digest, &bytes).context("verify image config blob")?;
    let config: ImageConfig = serde_json::from_slice(&bytes).context("parse image config blob")?;
    Ok(config
        .config
        .map(|config| ImageSettings::from_parts(config.env, config.workdir, config.user))
        .unwrap_or_default())
}

#[derive(Deserialize)]
struct ImageConfig {
    #[serde(rename = "config")]
    config: Option<ImageConfigSettings>,
}

#[derive(Deserialize)]
struct ImageConfigSettings {
    #[serde(rename = "Env", default)]
    env: Vec<String>,
    #[serde(rename = "WorkingDir")]
    workdir: Option<String>,
    #[serde(rename = "User")]
    user: Option<String>,
}

/// Whether every blob the manifest names is already in the layout with the
/// right size; an interrupted copy is simply refilled by `image copy`.
fn layout_complete(layout: &Path, manifest: &serde_json::Value) -> bool {
    let blobs = layout.join("blobs").join("sha256");
    let mut needed: Vec<(&str, u64)> = Vec::new();
    if let (Some(digest), Some(size)) = (
        manifest["config"]["digest"].as_str(),
        manifest["config"]["size"].as_u64(),
    ) {
        needed.push((digest, size));
    }
    let Some(layers) = manifest["layers"].as_array() else {
        return false;
    };
    for layer in layers {
        needed.push((
            layer["digest"].as_str().unwrap_or_default(),
            layer["size"].as_u64().unwrap_or_default(),
        ));
    }
    needed.iter().all(|(digest, size)| {
        let hex = digest.trim_start_matches("sha256:");
        std::fs::metadata(blobs.join(hex)).is_ok_and(|meta| meta.len() == *size)
    })
}

/// Host script run on the extracted rootfs before formatting the lower.
/// Both its canonical path (a script may call helpers next to itself) and
/// its contents feed the fingerprint, so editing either rebuilds the lower
/// instead of reusing a stale cache entry.
struct Customize {
    script: PathBuf,
    fingerprint: String,
}

impl Customize {
    fn load(path: &Path) -> Result<Self> {
        use std::os::unix::ffi::OsStrExt;

        let script = path
            .canonicalize()
            .with_context(|| format!("resolve customize script {}", path.display()))?;
        let body = std::fs::read(&script)
            .with_context(|| format!("read customize script {}", script.display()))?;
        let mut keyed = script.as_os_str().as_bytes().to_vec();
        keyed.push(0);
        keyed.extend_from_slice(&body);
        Ok(Self {
            script,
            fingerprint: sha256_hex(&keyed),
        })
    }

    async fn apply(&self, rootfs: &Path) -> Result<()> {
        info!(
            script = %self.script.display(),
            rootfs = %rootfs.display(),
            "customizing rootfs"
        );
        util::run(&self.script, &[rootfs.as_os_str()]).await
    }
}

/// `regctl image copy` writes the layer blobs; the layers are applied in
/// order into `scratch/rootfs`, one temporary extraction per layer.
async fn extract_layers(layout: &Path, layers: &[Layer], scratch: &Path) -> Result<PathBuf> {
    let staging = scratch.join("rootfs");
    let layer_dir = scratch.join("layer");
    std::fs::create_dir_all(&staging)?;
    let blobs = layout.join("blobs").join("sha256");
    for (index, layer) in layers.iter().enumerate() {
        let hex = layer.digest.trim_start_matches("sha256:");
        let blob = blobs.join(hex);
        anyhow::ensure!(
            blob.metadata().is_ok_and(|meta| meta.len() == layer.size),
            "layer {} ({} bytes) missing or truncated in the OCI layout",
            layer.digest,
            layer.size
        );
        std::fs::remove_dir_all(&layer_dir).ok();
        std::fs::create_dir_all(&layer_dir)?;
        extract_blob(&blob, layer.compression, &layer_dir).await?;
        apply_layer(&staging, &layer_dir).context(format!(
            "apply layer {} of {} ({hex})",
            index + 1,
            layers.len()
        ))?;
        std::fs::remove_dir_all(&layer_dir)?;
    }
    Ok(staging)
}

/// Stream `blob` through its decompressor into `tar -x`, exactly the flags
/// the previous docker-export path used.
async fn extract_blob(blob: &Path, compression: Compression, into: &Path) -> Result<()> {
    let mut tar = Command::new("tar")
        .args(["--xattrs", "--xattrs-include=*", "-xpf", "-", "-C"])
        .arg(into)
        .stdin(Stdio::piped())
        .spawn()
        .context("spawn tar")?;
    let mut stdin = tar.stdin.take().context("tar stdin")?;
    let decompressed: Result<()> = match compression {
        Compression::None => {
            let mut file = tokio::fs::File::open(blob).await?;
            copy(&mut file, &mut stdin)
                .await
                .map(|_| ())
                .map_err(anyhow::Error::from)
        }
        Compression::Gzip => decompress("gzip", blob, &mut stdin).await,
        Compression::Zstd => decompress("zstd", blob, &mut stdin).await,
    };
    drop(stdin);
    let packed = tar.wait().await;
    anyhow::ensure!(
        decompressed.as_ref().is_ok() && packed.as_ref().is_ok_and(|status| status.success()),
        "extract {}: decompressor {decompressed:?}, tar {packed:?}",
        blob.display()
    );
    Ok(())
}

async fn decompress(
    program: &str,
    blob: &Path,
    stdin: &mut tokio::process::ChildStdin,
) -> Result<()> {
    let mut tool = Command::new(program)
        .arg("-dc")
        .arg(blob)
        .stdout(Stdio::piped())
        .spawn()
        .with_context(|| format!("spawn {program}"))?;
    let mut stdout = tool.stdout.take().context("decompressor stdout")?;
    let copied = copy(&mut stdout, stdin).await.map(|_| ());
    let status = tool.wait().await;
    anyhow::ensure!(
        copied.is_ok() && status.as_ref().is_ok_and(|status| status.success()),
        "{program} -dc {}: copied {copied:?}, status {status:?}",
        blob.display()
    );
    Ok(())
}

// ---- Applying a layer to the staging tree ----
//
// The final lower is a plain filesystem, so deletions are materialized
// instead of left to overlayfs: a whiteout removes its target, an opaque
// marker empties the directory before the layer's own content lands. Layers
// are extracted aside and merged by rename, which keeps opacity correct and
// copies no file data.

/// One whiteout or opaque marker found in an extracted layer.
struct Marker {
    /// The marker node itself, garbage once recorded.
    node: PathBuf,
    /// Staging-relative path it acts on (the target, or the opaque directory).
    target: PathBuf,
    opaque: bool,
}

/// Merge `layer` into `staging`: whiteouts first, then the layer's content.
fn apply_layer(staging: &Path, layer: &Path) -> Result<()> {
    let markers = collect_markers(layer)?;
    for marker in markers {
        remove_node(&marker.node)?;
        let target = staging.join(&marker.target);
        if marker.opaque {
            clear_dir(&target)?;
        } else {
            remove_node(&target)?;
        }
    }
    merge_tree(layer, staging)
}

fn collect_markers(root: &Path) -> Result<Vec<Marker>> {
    fn scan(dir: &Path, rel: &Path, markers: &mut Vec<Marker>) -> Result<()> {
        for entry in std::fs::read_dir(dir)? {
            let entry = entry?;
            let path = entry.path();
            let meta = entry.metadata()?;
            if meta.file_type().is_dir() {
                scan(&path, &rel.join(entry.file_name()), markers)?;
                continue;
            }
            let os_name = entry.file_name();
            let name = os_name.to_string_lossy();
            // OCI whiteouts are char devices 0:0; some older builders leave
            // plain `.wh.` files with the same meaning.
            let is_whiteout = (meta.file_type().is_char_device() && meta.rdev() == 0)
                || (meta.file_type().is_file() && name.starts_with(".wh."));
            if !is_whiteout {
                continue;
            }
            if name == ".wh..wh..opq" {
                markers.push(Marker {
                    node: path,
                    target: rel.to_owned(),
                    opaque: true,
                });
                continue;
            }
            let target = match name.strip_prefix(".wh.") {
                Some(target) => rel.join(target),
                None => rel.join(&os_name),
            };
            markers.push(Marker {
                node: path,
                target,
                opaque: false,
            });
        }
        Ok(())
    }
    let mut markers = Vec::new();
    scan(root, Path::new(""), &mut markers)?;
    Ok(markers)
}

/// Merge by rename: entries replace what is there, directories recurse into
/// their counterparts, so no file data is copied.
fn merge_tree(from: &Path, to: &Path) -> Result<()> {
    std::fs::create_dir_all(to)?;
    for entry in std::fs::read_dir(from)? {
        let entry = entry?;
        let path = entry.path();
        let target = to.join(entry.file_name());
        let dir = entry.metadata()?.file_type().is_dir();
        if dir && target.symlink_metadata().is_ok_and(|meta| meta.is_dir()) {
            merge_tree(&path, &target)?;
        } else {
            if target.symlink_metadata().is_ok() {
                remove_node(&target)?;
            }
            std::fs::rename(&path, &target)
                .with_context(|| format!("move {} over {}", path.display(), target.display()))?;
        }
    }
    Ok(())
}

/// Remove a file, symlink, device node or directory tree; a missing target
/// is fine (a whiteout of something the lower never had).
fn remove_node(path: &Path) -> Result<()> {
    let Ok(meta) = std::fs::symlink_metadata(path) else {
        return Ok(());
    };
    if meta.file_type().is_dir() {
        std::fs::remove_dir_all(path)
    } else {
        std::fs::remove_file(path)
    }
    .with_context(|| format!("remove {}", path.display()))
}

/// Empty a directory in the staging tree; a directory that does not exist
/// yet has nothing to hide.
fn clear_dir(dir: &Path) -> Result<()> {
    let Ok(entries) = std::fs::read_dir(dir) else {
        return Ok(());
    };
    for entry in entries {
        remove_node(&entry?.path())?;
    }
    Ok(())
}

/// Hard-link the cached lower into the template; different filesystems get a
/// copy instead.
fn link_or_copy(from: &Path, to: &Path) -> Result<()> {
    std::fs::remove_file(to).ok();
    match std::fs::hard_link(from, to) {
        Ok(()) => Ok(()),
        Err(error) if error.raw_os_error() == Some(libc::EXDEV) => {
            std::fs::copy(from, to)
                .with_context(|| format!("copy {} to {}", from.display(), to.display()))?;
            Ok(())
        }
        Err(error) => Err(error.into()),
    }
}

/// OCI platform architecture of the guest: the image runs inside the VM, so
/// it must match the guest arch, not the host (ASDAX_GUEST_ARCH overrides).
fn host_arch() -> Result<&'static str> {
    match crate::qemu::GuestArch::current() {
        crate::qemu::GuestArch::Aarch64 => Ok("arm64"),
        crate::qemu::GuestArch::X86_64 => Ok("amd64"),
    }
}

/// `host:port/name:tag` or `name@digest` -> the repository part, keeping
/// colons that belong to a registry host.
fn repository_of(reference: &str) -> Option<&str> {
    let base = reference.split('@').next().unwrap_or(reference);
    let after_last_slash = base.rfind('/').map(|i| i + 1).unwrap_or(0);
    let name = &base[after_last_slash..];
    let repo = match name.rfind(':') {
        Some(i) => &base[..after_last_slash + i],
        None => base,
    };
    (!repo.is_empty()).then_some(repo)
}

/// Run a short `regctl` call, retrying transient registry failures.
async fn run_regctl(regctl: &Path, args: &[&str]) -> Result<Vec<u8>> {
    anyhow::ensure!(
        regctl.is_file(),
        "regctl not found at {} (run `make regctl`)",
        regctl.display()
    );
    let mut last_error = String::new();
    for attempt in 1..=ATTEMPTS {
        let output = Command::new(regctl)
            // Forked per operation; a small GOMAXPROCS keeps the thread
            // footprint down (AgentENV applies the same cap).
            .env("GOMAXPROCS", "4")
            .args(args)
            .output()
            .await
            .context("spawn regctl")?;
        if output.status.success() {
            return Ok(output.stdout);
        }
        last_error = String::from_utf8_lossy(&output.stderr).trim().to_string();
        if attempt < ATTEMPTS {
            tokio::time::sleep(RETRY_DELAY * attempt).await;
        }
    }
    bail!("regctl {} failed: {last_error}", args.join(" "))
}

fn sha256_hex(bytes: &[u8]) -> String {
    let digest = Sha256::digest(bytes);
    let mut hex = String::with_capacity(digest.len() * 2);
    for byte in digest {
        hex.push_str(&format!("{byte:02x}"));
    }
    hex
}

fn verify_digest(expected: &str, bytes: &[u8]) -> Result<()> {
    let hex = expected
        .strip_prefix("sha256:")
        .with_context(|| format!("unsupported digest algorithm: {expected}"))?;
    anyhow::ensure!(
        hex.eq_ignore_ascii_case(&sha256_hex(bytes)),
        "digest mismatch: declared {expected}, bytes hash to sha256:{}",
        sha256_hex(bytes)
    );
    Ok(())
}

fn format_elapsed(elapsed: Duration) -> String {
    format!("{:.1}s", elapsed.as_secs_f64())
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::os::unix::ffi::OsStrExt;
    use std::path::Path;

    fn temp_root(tag: &str) -> PathBuf {
        let root = std::env::temp_dir().join(format!("asdax-oci-{tag}-{}", uuid::Uuid::new_v4()));
        std::fs::create_dir_all(&root).unwrap();
        root
    }

    fn write(path: &Path, content: &str) {
        std::fs::create_dir_all(path.parent().unwrap()).unwrap();
        std::fs::write(path, content).unwrap();
    }

    fn mknod_whiteout(path: &Path) {
        std::fs::create_dir_all(path.parent().unwrap()).unwrap();
        // OCI whiteout: character device 0:0.
        let c_path = std::ffi::CString::new(path.as_os_str().as_bytes()).unwrap();
        let created = unsafe { libc::mknod(c_path.as_ptr(), libc::S_IFCHR | 0o600, 0) };
        assert_eq!(created, 0, "mknod {}: {}", path.display(), unsafe {
            *libc::__errno_location()
        });
    }

    fn is_root() -> bool {
        unsafe { libc::geteuid() == 0 }
    }

    #[test]
    fn classifies_layer_media_types() {
        use Compression::*;
        let ok = |media: &str| compression(media).unwrap();
        assert!(matches!(ok("application/vnd.oci.image.layer.v1.tar"), None));
        assert!(matches!(
            ok("application/vnd.oci.image.layer.v1.tar+gzip"),
            Gzip
        ));
        assert!(matches!(
            ok("application/vnd.oci.image.layer.v1.tar+zstd"),
            Zstd
        ));
        assert!(matches!(
            ok("application/vnd.docker.image.rootfs.diff.tar.gzip"),
            Gzip
        ));
        assert!(compression("application/vnd.oci.image.layer.v1.tar+bogus").is_err());
        assert!(
            compression("application/vnd.oci.image.layer.nondistributable.v1.tar+gzip").is_err()
        );
    }

    #[test]
    fn splits_references_into_repositories() {
        assert_eq!(repository_of("ubuntu"), Some("ubuntu"));
        assert_eq!(repository_of("ubuntu:24.04"), Some("ubuntu"));
        assert_eq!(
            repository_of("localhost:5000/team/app"),
            Some("localhost:5000/team/app")
        );
        assert_eq!(
            repository_of("localhost:5000/team/app:dev"),
            Some("localhost:5000/team/app")
        );
        assert_eq!(
            repository_of("docker.io/library/ubuntu@sha256:abc"),
            Some("docker.io/library/ubuntu")
        );
        assert_eq!(repository_of(""), None);
    }

    #[test]
    fn verifies_manifest_digests() {
        let bytes = b"manifest body";
        let hex = sha256_hex(bytes);
        verify_digest(&format!("sha256:{hex}"), bytes).unwrap();
        assert!(verify_digest("sha256:deadbeef", bytes).is_err());
        assert!(verify_digest("md5:abc", bytes).is_err());
    }

    /// A whiteout removes the file it names, including whole directories.
    #[test]
    fn whiteout_removes_its_target() {
        if !is_root() {
            return;
        }
        let root = temp_root("remove");
        let staging = root.join("staging");
        let layer = root.join("layer");
        write(&staging.join("etc/motd"), "old");
        write(&staging.join("opt/big/keep"), "dir");
        write(&layer.join("other"), "kept");
        mknod_whiteout(&layer.join("etc/motd"));
        mknod_whiteout(&layer.join("opt/big"));

        apply_layer(&staging, &layer).unwrap();

        assert!(!staging.join("etc/motd").exists());
        assert!(!staging.join("opt/big").exists());
        assert!(staging.join("opt").is_dir());
        assert!(staging.join("other").exists());
        // The whiteout device itself must not survive the merge.
        assert!(!staging.join("etc").join(".wh.").exists());
        drop(root);
    }

    /// An opaque marker empties the directory of lower-layer content while
    /// the layer's own entries survive the merge.
    #[test]
    fn opaque_marker_hides_lower_content() {
        if !is_root() {
            return;
        }
        let root = temp_root("opaque");
        let staging = root.join("staging");
        let layer = root.join("layer");
        write(&staging.join("etc/old"), "hidden");
        write(&staging.join("etc/sub/older"), "hidden too");
        write(&layer.join("etc/new"), "kept");
        mknod_whiteout(&layer.join("etc/.wh..wh..opq"));

        apply_layer(&staging, &layer).unwrap();

        assert!(!staging.join("etc/old").exists());
        assert!(!staging.join("etc/sub").exists());
        assert_eq!(
            std::fs::read_to_string(staging.join("etc/new")).unwrap(),
            "kept"
        );
        drop(root);
    }

    /// Merging overwrites files, merges directories and leaves real device
    /// nodes (rdev != 0) alone.
    #[test]
    fn merge_replaces_files_and_keeps_real_devices() {
        if !is_root() {
            return;
        }
        let root = temp_root("merge");
        let staging = root.join("staging");
        let layer = root.join("layer");
        write(&staging.join("etc/motd"), "old");
        write(&staging.join("etc/base/conf"), "base");
        write(&layer.join("etc/motd"), "new");
        write(&layer.join("etc/extra/conf"), "extra");
        // /dev/null is a real character device (1:3), never a whiteout.
        let devnull = layer.join("dev/null");
        std::fs::create_dir_all(devnull.parent().unwrap()).unwrap();
        let c_path = std::ffi::CString::new(devnull.as_os_str().as_bytes()).unwrap();
        let created =
            unsafe { libc::mknod(c_path.as_ptr(), libc::S_IFCHR | 0o666, libc::makedev(1, 3)) };
        assert_eq!(
            created,
            0,
            "mknod dev/null failed: {}",
            std::io::Error::last_os_error()
        );

        apply_layer(&staging, &layer).unwrap();

        assert_eq!(
            std::fs::read_to_string(staging.join("etc/motd")).unwrap(),
            "new"
        );
        assert_eq!(
            std::fs::read_to_string(staging.join("etc/base/conf")).unwrap(),
            "base"
        );
        assert_eq!(
            std::fs::read_to_string(staging.join("etc/extra/conf")).unwrap(),
            "extra"
        );
        let meta = std::fs::metadata(staging.join("dev/null")).unwrap();
        assert!(meta.file_type().is_char_device());
        assert_eq!(meta.rdev(), libc::makedev(1, 3));
        drop(root);
    }

    /// Layer entries win over the staging tree; an unrelated whiteout of a
    /// path that never existed is silently ignored.
    #[test]
    fn whiteout_of_missing_target_is_ignored() {
        if !is_root() {
            return;
        }
        let root = temp_root("missing");
        let staging = root.join("staging");
        let layer = root.join("layer");
        write(&layer.join("present"), "yes");
        mknod_whiteout(&layer.join("never/existed"));

        apply_layer(&staging, &layer).unwrap();

        assert_eq!(
            std::fs::read_to_string(staging.join("present")).unwrap(),
            "yes"
        );
        drop(root);
    }

    #[tokio::test]
    async fn customize_runs_on_staging_and_keys_its_content() {
        use std::os::unix::fs::PermissionsExt;

        let root = temp_root("customize");
        let staging = root.join("staging");
        std::fs::create_dir_all(&staging).unwrap();
        let script = root.join("edit.sh");
        write(&script, "#!/bin/sh\nset -eu\necho done > \"$1/edited\"\n");
        std::fs::set_permissions(&script, std::fs::Permissions::from_mode(0o755)).unwrap();

        let custom = Customize::load(&script).unwrap();
        assert_eq!(custom.fingerprint.len(), 64);
        custom.apply(&staging).await.unwrap();
        assert_eq!(
            std::fs::read_to_string(staging.join("edited")).unwrap(),
            "done\n"
        );

        write(&script, "#!/bin/sh\nexit 3\n");
        let failing = Customize::load(&script).unwrap();
        assert_ne!(custom.fingerprint, failing.fingerprint);
        assert!(failing.apply(&staging).await.is_err());
        drop(root);
    }
}
