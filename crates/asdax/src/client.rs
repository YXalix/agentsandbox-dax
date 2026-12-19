//! The other end of `api`: what `asdax sandbox` uses to create, list, inspect
//! and delete sandboxes through a running service, in place of the E2B SDK,
//! and to run commands and move files inside them through the guest agent.

use std::collections::BTreeMap;
use std::convert::Infallible;
use std::io::{IsTerminal, Read};
use std::os::unix::fs::PermissionsExt;
use std::path::{Path, PathBuf};
use std::time::Duration;

use anyhow::{Context, Result, bail};
use bytes::Bytes;
use clap::Subcommand;
use http_body_util::combinators::UnsyncBoxBody;
use http_body_util::{BodyExt, Empty, Full};
use hyper::header;
use hyper::http::Request;
use hyper::http::uri::Scheme;
use hyper::{Method, Uri};
use serde_json::{Value, json};
use tracing::{error, info};

use crate::agent;
use crate::config::validate_name;
use crate::proxy::{self, BoxError, HttpClient};
use crate::template::parse_env;

#[derive(Subcommand, Debug)]
pub enum SandboxCommand {
    /// Create a sandbox from a template and print its id
    Create {
        /// Template to restore
        template: String,
        /// Seconds until the sandbox is killed, the default of the SDK's Sandbox.create
        #[arg(long, default_value_t = 300)]
        timeout: u64,
        /// Environment variable for the sandbox, on top of the template's: K=V
        #[arg(long = "env", value_parser = parse_env)]
        env: Vec<(String, String)>,
        /// Metadata of the sandbox, as the SDK takes it: K=V
        #[arg(long, value_parser = parse_env)]
        metadata: Vec<(String, String)>,
    },
    /// List sandboxes
    List {
        /// Only sandboxes of this template
        #[arg(long)]
        template: Option<String>,
    },
    /// Show a sandbox as the service describes it
    Get {
        /// Sandbox id
        id: String,
    },
    /// Delete sandboxes together with their writes
    #[command(visible_alias = "kill")]
    Delete {
        /// Sandbox ids
        #[arg(required = true)]
        ids: Vec<String>,
    },
    /// Set when a sandbox is killed
    Timeout {
        /// Sandbox id
        id: String,
        /// Seconds from now
        seconds: u64,
    },
    /// Run a command inside a sandbox; exit with the command's exit code
    ///
    /// The words after the sandbox id are quoted and handed to the guest's
    /// /bin/sh -c, so each one stays one word; write `sh -c '...'` for shell
    /// syntax.  Unless it is a terminal, standard input becomes the command's.
    Exec {
        /// Sandbox id
        id: String,
        /// Seconds until the command is killed (exit code 124)
        #[arg(long)]
        timeout: Option<u64>,
        /// Directory to chroot into inside the sandbox first
        #[arg(long)]
        root: Option<String>,
        /// Working directory inside the sandbox
        #[arg(long)]
        cwd: Option<String>,
        /// Environment variable for the command: K=V
        #[arg(long = "env", value_parser = parse_env)]
        env: Vec<(String, String)>,
        /// The command
        #[arg(required = true, last = true)]
        command: Vec<String>,
    },
    /// Copy a file out of a sandbox
    Pull {
        /// Sandbox id
        id: String,
        /// Path inside the sandbox
        path: String,
        /// Where to write it: the file's name in the current directory by default
        dest: Option<PathBuf>,
    },
    /// Copy a file into a sandbox
    Push {
        /// Sandbox id
        id: String,
        /// Host file
        source: PathBuf,
        /// Path inside the sandbox
        path: String,
    },
}

/// The status the process exits with.
pub async fn run(api_url: &str, command: SandboxCommand) -> Result<i32> {
    let api = Api::new(api_url)?;
    match command {
        SandboxCommand::Create {
            template,
            timeout,
            env,
            metadata,
        } => {
            let sandbox = api
                .send(
                    Method::POST,
                    "/sandboxes",
                    Some(json!({
                        "templateID": &template,
                        "timeout": timeout,
                        "envVars": env.into_iter().collect::<BTreeMap<_, _>>(),
                        "metadata": metadata.into_iter().collect::<BTreeMap<_, _>>(),
                    })),
                    "creating a sandbox",
                )
                .await?;
            let id = sandbox["sandboxID"]
                .as_str()
                .context("the answer names no sandboxID")?;
            info!("sandbox {id} ({template}) ready");
            println!("{id}");
        }
        SandboxCommand::List { template } => {
            let path = match &template {
                Some(template) => {
                    validate_name(template)?;
                    format!("/v2/sandboxes?template={template}")
                }
                None => "/v2/sandboxes".to_string(),
            };
            let sandboxes = api
                .send(Method::GET, &path, None, "listing sandboxes")
                .await?;
            let sandboxes = sandboxes
                .as_array()
                .context("the answer is not a list of sandboxes")?;
            print!("{}", table(sandboxes));
        }
        SandboxCommand::Get { id } => {
            check_id(&id)?;
            let sandbox = api
                .send(
                    Method::GET,
                    &format!("/sandboxes/{id}"),
                    None,
                    &format!("getting sandbox {id}"),
                )
                .await?;
            println!("{}", serde_json::to_string_pretty(&sandbox)?);
        }
        SandboxCommand::Delete { ids } => {
            let total = ids.len();
            let mut failed = 0;
            for id in ids {
                check_id(&id)?;
                let deleted = api
                    .send(
                        Method::DELETE,
                        &format!("/sandboxes/{id}"),
                        None,
                        &format!("deleting sandbox {id}"),
                    )
                    .await;
                match deleted {
                    Ok(_) => info!("sandbox {id} deleted"),
                    Err(error) => {
                        error!("{error:#}");
                        failed += 1;
                    }
                }
            }
            anyhow::ensure!(
                failed == 0,
                "failed to delete {failed} of {total} sandboxes"
            );
        }
        SandboxCommand::Timeout { id, seconds } => {
            check_id(&id)?;
            api.send(
                Method::POST,
                &format!("/sandboxes/{id}/timeout"),
                Some(json!({ "timeout": seconds })),
                &format!("setting the timeout of sandbox {id}"),
            )
            .await?;
            info!("sandbox {id} is killed in {seconds}s");
        }
        SandboxCommand::Exec {
            id,
            timeout,
            root,
            cwd,
            env,
            command,
        } => {
            check_id(&id)?;
            let what = format!("running a command in sandbox {id}");
            let exec = agent::Exec {
                root: root.as_deref(),
                cwd: cwd.as_deref(),
                command: &shell_command(&env, &command),
                stdin: &stdin(),
                limit: timeout.map(Duration::from_secs),
            };
            let answer = api
                .pipe(
                    &format!("/sandboxes/{id}/agent"),
                    agent::exec_request(&exec),
                    &what,
                )
                .await?;
            let mut answer = agent::body_reader(answer.into_body().into_data_stream());
            return agent::read_exec(
                &mut answer,
                &mut tokio::io::stdout(),
                &mut tokio::io::stderr(),
            )
            .await
            .with_context(|| format!("{what}: the guest agent misbehaved"));
        }
        SandboxCommand::Pull { id, path, dest } => {
            check_id(&id)?;
            let name = Path::new(&path)
                .file_name()
                .with_context(|| format!("'{path}' names no file"))?
                .to_string_lossy();
            let dest = dest.unwrap_or_else(|| PathBuf::from(name.into_owned()));
            let answer = api
                .pipe(
                    &format!("/sandboxes/{id}/agent"),
                    agent::get_request(&path),
                    &format!("reaching the guest agent of sandbox {id}"),
                )
                .await?;
            let mut answer = agent::body_reader(answer.into_body().into_data_stream());
            let mut file = tokio::fs::File::create(&dest)
                .await
                .with_context(|| format!("creating {}", dest.display()))?;
            let written = agent::read_file(&mut answer, &mut file).await?;
            info!("wrote {written} bytes to {}", dest.display());
        }
        SandboxCommand::Push { id, source, path } => {
            check_id(&id)?;
            let data =
                std::fs::read(&source).with_context(|| format!("reading {}", source.display()))?;
            let mode = std::fs::metadata(&source)?.permissions().mode() & 0o7777;
            let answer = api
                .pipe(
                    &format!("/sandboxes/{id}/agent"),
                    agent::put_request(&path, mode, &data),
                    &format!("reaching the guest agent of sandbox {id}"),
                )
                .await?;
            let mut answer = agent::body_reader(answer.into_body().into_data_stream());
            agent::read_ok(&mut answer).await?;
            info!("copied {} to {path}", source.display());
        }
    }
    Ok(0)
}

/// The line the guest's /bin/sh -c runs: the environment assignments, then
/// the words of the command, each quoted to survive as one word.
fn shell_command(env: &[(String, String)], words: &[String]) -> String {
    env.iter()
        .map(|(key, value)| format!("{key}={}", shell_word(value)))
        .chain(words.iter().map(|word| shell_word(word)))
        .collect::<Vec<_>>()
        .join(" ")
}

/// Quote `word` for /bin/sh; plain words stay as they are.
fn shell_word(word: &str) -> String {
    let plain = |b: u8| b.is_ascii_alphanumeric() || b"-_./,:@%^+=".contains(&b);
    if !word.is_empty() && word.bytes().all(plain) {
        word.to_string()
    } else {
        format!("'{}'", word.replace('\'', "'\\''"))
    }
}

/// What standard input carries; nothing when it is a terminal.
fn stdin() -> Vec<u8> {
    let mut buffer = Vec::new();
    if !std::io::stdin().is_terminal() {
        let _ = std::io::stdin().read_to_end(&mut buffer);
    }
    buffer
}

/// A running service, addressed where the SDK would be.
struct Api {
    http: HttpClient,
    base: String,
}

impl Api {
    fn new(api_url: &str) -> Result<Self> {
        let url: Uri = api_url
            .parse()
            .with_context(|| format!("api url '{api_url}'"))?;
        anyhow::ensure!(
            url.scheme() == Some(&Scheme::HTTP)
                && url.authority().is_some()
                && matches!(url.path(), "" | "/"),
            "api url '{api_url}' is not a service address like http://127.0.0.1:8000"
        );
        Ok(Self {
            http: proxy::client(),
            base: api_url.trim_end_matches('/').to_string(),
        })
    }

    /// Run a request.  A failing status becomes an error carrying the service's
    /// message; a successful one returns its JSON body, or Null when empty.
    async fn send(
        &self,
        method: Method,
        path: &str,
        body: Option<Value>,
        what: &str,
    ) -> Result<Value> {
        let mut request = Request::builder()
            .method(method)
            .uri(format!("{}{path}", self.base));
        let body: UnsyncBoxBody<Bytes, BoxError> = match body {
            Some(json) => {
                request = request.header(header::CONTENT_TYPE, "application/json");
                Full::new(Bytes::from(serde_json::to_vec(&json)?))
                    .map_err(never)
                    .boxed_unsync()
            }
            None => Empty::new().map_err(never).boxed_unsync(),
        };
        let response = self
            .http
            .request(request.body(body)?)
            .await
            .with_context(|| format!("{what}: cannot reach asdax at {}", self.base))?;
        let status = response.status();
        let bytes = response.into_body().collect().await?.to_bytes();
        let value = if bytes.is_empty() {
            Some(Value::Null)
        } else {
            serde_json::from_slice(&bytes).ok()
        };
        if !status.is_success() {
            let message = value
                .as_ref()
                .and_then(|value| value["message"].as_str())
                .map(str::to_string)
                .unwrap_or_else(|| format!("HTTP {status}"));
            bail!("{what}: {message}");
        }
        value.with_context(|| format!("{what}: the answer is not JSON"))
    }

    /// POST raw bytes to `path` and hand back the streaming answer.
    async fn pipe(&self, path: &str, body: Vec<u8>, what: &str) -> Result<Answer> {
        let body: UnsyncBoxBody<Bytes, BoxError> =
            Full::new(Bytes::from(body)).map_err(never).boxed_unsync();
        let request = Request::builder()
            .method(Method::POST)
            .uri(format!("{}{path}", self.base))
            .header(header::CONTENT_TYPE, "application/octet-stream")
            .body(body)?;
        let response = self
            .http
            .request(request)
            .await
            .with_context(|| format!("{what}: cannot reach asdax at {}", self.base))?;
        let status = response.status();
        if status.is_success() {
            return Ok(response);
        }
        let bytes = response.into_body().collect().await?.to_bytes();
        let message = serde_json::from_slice::<Value>(&bytes)
            .ok()
            .and_then(|value| value["message"].as_str().map(str::to_string))
            .unwrap_or_else(|| format!("HTTP {status}"));
        bail!("{what}: {message}");
    }
}

/// A streaming answer of the service.
type Answer = hyper::Response<hyper::body::Incoming>;

fn never(never: Infallible) -> BoxError {
    match never {}
}

/// An id becomes part of the path, and the service only hands out UUIDs.
fn check_id(id: &str) -> Result<()> {
    anyhow::ensure!(
        !id.is_empty() && id.bytes().all(|b| b.is_ascii_alphanumeric() || b == b'-'),
        "invalid sandbox id '{id}'"
    );
    Ok(())
}

/// One line per sandbox, in the order the service lists them: newest first.
fn table(sandboxes: &[Value]) -> String {
    let mut out = row(
        "SANDBOX ID",
        "TEMPLATE",
        "STARTED (UTC)",
        "ENDS (UTC)",
        "METADATA",
    );
    for sandbox in sandboxes {
        let text = |field: &str| sandbox[field].as_str().unwrap_or("-");
        // An empty object leaves the column blank.
        let metadata = &sandbox["metadata"];
        let metadata = if metadata.as_object().is_some_and(serde_json::Map::is_empty) {
            String::new()
        } else {
            metadata.to_string()
        };
        out.push_str(&row(
            text("sandboxID"),
            text("templateID"),
            to_seconds(text("startedAt")),
            to_seconds(text("endAt")),
            &metadata,
        ));
    }
    out
}

/// One line of fixed-width columns, without trailing blanks.
fn row(sandbox: &str, template: &str, started: &str, ends: &str, metadata: &str) -> String {
    let mut row = format!("{sandbox:<37} {template:<24} {started:<20} {ends:<20} {metadata}");
    let end = row.trim_end().len();
    row.truncate(end);
    row.push('\n');
    row
}

/// `2026-12-11T01:26:05.786179Z` -> `2026-12-11T01:26:05`
fn to_seconds(time: &str) -> &str {
    time.get(..19).unwrap_or(time)
}

#[cfg(test)]
mod tests {
    use std::sync::Arc;

    use super::*;
    use crate::sandbox::App;

    #[test]
    fn accepts_the_address_of_a_service() {
        let api = Api::new("http://127.0.0.1:8000/").unwrap();
        assert_eq!(api.base, "http://127.0.0.1:8000");

        for url in [
            "127.0.0.1:8000",
            "http://127.0.0.1:8000/prefix",
            "https://asdax.example.com",
            "http://",
        ] {
            assert!(Api::new(url).is_err(), "{url}");
        }
    }

    #[test]
    fn keeps_ids_to_one_path_segment() {
        assert!(check_id("38a7f12b-19a8-42db-b4ac-b53d49747e08").is_ok());

        for id in ["", "..", "a/b", "x y"] {
            assert!(check_id(id).is_err(), "{id:?}");
        }
    }

    #[test]
    fn quotes_each_word_of_a_command_once() {
        assert_eq!(shell_word("ls"), "ls");
        assert_eq!(shell_word("/tmp/a b.txt"), "'/tmp/a b.txt'");
        assert_eq!(shell_word("$HOME"), "'$HOME'");
        assert_eq!(shell_word("it's"), "'it'\\''s'");
        assert_eq!(shell_word(""), "''");
        assert_eq!(
            shell_command(
                &[("K".into(), "a b".into()), ("N".into(), "7".into())],
                &["echo".into(), "two words".into(), "$X".into()]
            ),
            "K='a b' N=7 echo 'two words' '$X'"
        );
    }

    #[test]
    fn lists_one_line_per_sandbox() {
        let sandboxes = [
            json!({
                "sandboxID": "70a17164-d8a3-4da9-93af-caf745abfa25",
                "templateID": "test-dax",
                "startedAt": "2026-12-11T01:26:05.786179123Z",
                "endAt": "2026-12-11T01:28:05.786179123Z",
                "metadata": {"asdax-smoke": "abc"},
            }),
            json!({
                "sandboxID": "38a7f12b-19a8-42db-b4ac-b53d49747e08",
                "templateID": "osworld-ublk",
                "startedAt": "2026-12-11T01:26:07Z",
                "endAt": "2026-12-11T01:26:09Z",
                "metadata": {},
            }),
        ];

        let header = "SANDBOX ID                            TEMPLATE                 STARTED (UTC)        ENDS (UTC)           METADATA";
        assert_eq!(
            table(&sandboxes),
            [
                header,
                "70a17164-d8a3-4da9-93af-caf745abfa25  test-dax                 2026-12-11T01:26:05  2026-12-11T01:28:05  {\"asdax-smoke\":\"abc\"}",
                "38a7f12b-19a8-42db-b4ac-b53d49747e08  osworld-ublk             2026-12-11T01:26:07  2026-12-11T01:26:09",
            ]
            .join("\n")
                + "\n"
        );
        assert_eq!(table(&[]), format!("{header}\n"));
    }

    #[tokio::test]
    async fn asks_a_running_service() {
        let cfg = crate::config::test_config("/state");
        let app = Arc::new(App::new(cfg));
        let listener = tokio::net::TcpListener::bind("127.0.0.1:0").await.unwrap();
        let address = listener.local_addr().unwrap();
        tokio::spawn(async move {
            axum::serve(listener, crate::api::router(app))
                .await
                .unwrap();
        });
        let api = Api::new(&format!("http://{address}")).unwrap();

        // No sandbox is running: the list is empty and deletion is idempotent.
        let sandboxes = api
            .send(Method::GET, "/v2/sandboxes", None, "listing sandboxes")
            .await
            .unwrap();
        assert_eq!(sandboxes, json!([]));
        api.send(
            Method::DELETE,
            "/sandboxes/38a7f12b",
            None,
            "deleting sandbox 38a7f12b",
        )
        .await
        .unwrap();

        for (method, path, what) in [
            (
                Method::GET,
                "/sandboxes/38a7f12b",
                "getting sandbox 38a7f12b",
            ),
            (
                Method::POST,
                "/sandboxes/38a7f12b/timeout",
                "setting the timeout of sandbox 38a7f12b",
            ),
        ] {
            let error = api
                .send(method, path, Some(json!({ "timeout": 60 })), what)
                .await
                .unwrap_err();
            assert_eq!(
                error.to_string(),
                format!("{what}: sandbox 38a7f12b not found")
            );
        }
    }
}
