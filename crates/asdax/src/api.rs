//! E2B control plane: the part of the API the Python SDK uses to create,
//! list, inspect and kill sandboxes.
//!
//! Requests naming a sandbox in `E2b-Sandbox-Id` are envd traffic and go to
//! the proxy before they can reach any route here.

use std::collections::BTreeMap;
use std::net::SocketAddr;
use std::sync::Arc;
use std::time::Duration;

use anyhow::Result;
use axum::extract::{RawQuery, Request, State};
use axum::http::{HeaderValue, StatusCode};
use axum::middleware::{self, Next};
use axum::response::{IntoResponse, Response};
use axum::routing::{get, post};
use axum::{Json, Router};
use serde_json::{Value, json};
use time::OffsetDateTime;
use time::format_description::well_known::Rfc3339;
use tracing::{error, info};

use crate::config::Config;
use crate::proxy;
use crate::sandbox::{App, ENVD_VERSION, NewSandbox, NotFound, SandboxInfo};
use crate::template;

pub async fn serve(cfg: Config, listen: SocketAddr) -> Result<()> {
    cfg.check_vm()?;
    let listener = tokio::net::TcpListener::bind(listen).await?;
    info!("cleaning up stale sandboxes and devices before serving on http://{listen}");
    crate::sandbox::cleanup_stale(&cfg).await?;
    let app = Arc::new(App::new(cfg));
    tokio::spawn(App::reap(app.clone()));
    info!("asdax listening on http://{listen}");
    axum::serve(listener, router(app.clone()))
        .with_graceful_shutdown(shutdown_signal(app))
        .await?;
    Ok(())
}

/// SIGINT/SIGTERM destroy every sandbox in the usual order before the
/// process exits, so `kill <serve>` cannot strand ublk devices and the
/// ublk daemon the way an abrupt death does.  SIGKILL still falls back to
/// `cleanup_stale` at the next start.
async fn shutdown_signal(app: Arc<App>) {
    let mut sigint = tokio::signal::unix::signal(tokio::signal::unix::SignalKind::interrupt())
        .expect("install SIGINT handler");
    let mut sigterm = tokio::signal::unix::signal(tokio::signal::unix::SignalKind::terminate())
        .expect("install SIGTERM handler");
    tokio::select! {
        _ = sigint.recv() => {}
        _ = sigterm.recv() => {}
    }
    info!("shutdown signal received; destroying all sandboxes");
    app.kill_all().await;
    info!("all sandboxes destroyed");
}

pub(crate) fn router(app: Arc<App>) -> Router {
    Router::new()
        .route("/health", get(health))
        .route("/templates/aliases/{alias}", get(template_alias))
        .route("/sandboxes", post(create))
        .route("/v2/sandboxes", get(list))
        .route("/sandboxes/{id}", get(get_sandbox).delete(kill))
        .route("/sandboxes/{id}/timeout", post(set_timeout))
        .route("/sandboxes/{id}/agent", post(agent))
        .layer(middleware::from_fn_with_state(app.clone(), envd_traffic))
        .with_state(app)
}

/// Carry one guest-agent request into the sandbox: the request body goes to
/// the agent over its vsock and its answer streams back as the response body.
async fn agent(
    State(app): State<Arc<App>>,
    axum::extract::Path(id): axum::extract::Path<String>,
    request: Request,
) -> Response {
    match crate::agent::relay(&app, &id, request.into_body()).await {
        Ok(body) => Response::new(body),
        Err(error) if error.is::<NotFound>() => {
            proxy::json_error(StatusCode::NOT_FOUND, &format!("sandbox {id} not found"))
        }
        Err(error) => {
            error!("guest agent request for sandbox {id} failed: {error:#}");
            proxy::json_error(StatusCode::BAD_GATEWAY, "guest agent unreachable")
        }
    }
}

/// Requests naming a sandbox in `E2b-Sandbox-Id` are envd traffic and go to
/// the per-sandbox envd forward; the rest reach the control-plane routes.
async fn envd_traffic(State(app): State<Arc<App>>, req: Request, next: Next) -> Response {
    let id = req
        .headers()
        .get("e2b-sandbox-id")
        .and_then(|id| id.to_str().ok())
        .map(str::to_string);
    match id {
        Some(id) => proxy::forward(&app, req, &id).await,
        None => next.run(req).await,
    }
}

async fn health() -> impl IntoResponse {
    (StatusCode::OK, "ok")
}

async fn template_alias(
    State(app): State<Arc<App>>,
    axum::extract::Path(alias): axum::extract::Path<String>,
) -> Response {
    if template::exists(&app.cfg, &alias) {
        Json(json!({ "templateID": alias, "public": true })).into_response()
    } else {
        proxy::json_error(
            StatusCode::NOT_FOUND,
            &format!("template '{alias}' not found"),
        )
    }
}

async fn create(
    State(app): State<Arc<App>>,
    Json(body): Json<Value>,
) -> Result<(StatusCode, Json<Value>), ApiError> {
    let template = body["templateID"]
        .as_str()
        .ok_or_else(|| ApiError(StatusCode::BAD_REQUEST, "templateID is required".into()))?;
    // The SDK's defaults for NewSandbox.
    let timeout = body["timeout"].as_u64().unwrap_or(15).clamp(1, 86_400);
    let info = app
        .create(NewSandbox {
            template,
            timeout: Duration::from_secs(timeout),
            metadata: body["metadata"].as_object().cloned().unwrap_or_default(),
            env_vars: string_map(&body["envVars"]),
        })
        .await
        .map_err(|error| match error.downcast::<NotFound>() {
            Ok(not_found) => ApiError(StatusCode::NOT_FOUND, not_found.0),
            Err(error) => ApiError(StatusCode::INTERNAL_SERVER_ERROR, format!("{error:#}")),
        })?;
    Ok((
        StatusCode::CREATED,
        Json(json!({
            "templateID": info.template,
            "sandboxID": info.id,
            "clientID": info.client_id,
            "envdVersion": ENVD_VERSION,
        })),
    ))
}

async fn list(
    State(app): State<Arc<App>>,
    RawQuery(query): RawQuery,
) -> Result<Response, ApiError> {
    let query = ListQuery::parse(query.as_deref().unwrap_or_default());
    let mut sandboxes: Vec<SandboxInfo> = app
        .list()
        .await
        .into_iter()
        .filter(|info| query.matches(info))
        .collect();
    sandboxes.sort_by_key(|info| std::cmp::Reverse(info.started_at));

    let (page, next_offset) = query.page(&sandboxes);
    let page: Vec<Value> = page.iter().map(describe).collect();
    let mut response = Json(Value::Array(page)).into_response();
    if let Some(next_offset) = next_offset {
        let next = HeaderValue::from_str(&next_offset.to_string())
            .map_err(|error| ApiError(StatusCode::INTERNAL_SERVER_ERROR, error.to_string()))?;
        response.headers_mut().insert("x-next-token", next);
    }
    Ok(response)
}

async fn get_sandbox(
    State(app): State<Arc<App>>,
    axum::extract::Path(id): axum::extract::Path<String>,
) -> Result<Json<Value>, ApiError> {
    let info = app.get(&id).await.ok_or_else(|| not_found(&id))?;
    Ok(Json(describe(&info)))
}

async fn kill(
    State(app): State<Arc<App>>,
    axum::extract::Path(id): axum::extract::Path<String>,
) -> Result<StatusCode, ApiError> {
    app.kill(&id).await.map_err(failed(&id))?;
    info!("sandbox {id} killed");
    Ok(StatusCode::NO_CONTENT)
}

async fn set_timeout(
    State(app): State<Arc<App>>,
    axum::extract::Path(id): axum::extract::Path<String>,
    Json(body): Json<Value>,
) -> Result<StatusCode, ApiError> {
    let timeout = body["timeout"]
        .as_u64()
        .ok_or_else(|| ApiError(StatusCode::BAD_REQUEST, "timeout is required".into()))?;
    app.set_timeout(&id, Duration::from_secs(timeout))
        .await
        .map_err(failed(&id))?;
    Ok(StatusCode::NO_CONTENT)
}

/// One sandbox as the SDK's ListedSandbox and SandboxDetail models expect it.
fn describe(info: &SandboxInfo) -> Value {
    json!({
        "templateID": info.template,
        "sandboxID": info.id,
        "clientID": info.client_id,
        "startedAt": rfc3339(info.started_at),
        "endAt": rfc3339(info.end_at),
        "cpuCount": info.cpu_count,
        "memoryMB": info.memory_mb,
        "diskSizeMB": info.disk_size_mb,
        "state": "running",
        "envdVersion": ENVD_VERSION,
        "metadata": info.metadata,
    })
}

fn rfc3339(time: OffsetDateTime) -> String {
    time.format(&Rfc3339).unwrap_or_default()
}

fn string_map(value: &Value) -> BTreeMap<String, String> {
    value
        .as_object()
        .map(|map| {
            map.iter()
                .filter_map(|(key, value)| {
                    value.as_str().map(|value| (key.clone(), value.to_string()))
                })
                .collect()
        })
        .unwrap_or_default()
}

fn not_found(id: &str) -> ApiError {
    ApiError(StatusCode::NOT_FOUND, format!("sandbox {id} not found"))
}

/// A sandbox operation that failed: 404 for an unknown id, 500 otherwise.
fn failed(id: &str) -> impl FnOnce(anyhow::Error) -> ApiError {
    move |error| match error.downcast::<NotFound>() {
        Ok(_) => not_found(id),
        Err(error) => ApiError(StatusCode::INTERNAL_SERVER_ERROR, format!("{error:#}")),
    }
}

struct ApiError(StatusCode, String);

impl IntoResponse for ApiError {
    fn into_response(self) -> Response {
        proxy::json_error(self.0, &self.1)
    }
}

#[derive(Default)]
struct ListQuery {
    metadata: Vec<(String, String)>,
    template: Option<String>,
    states: Vec<String>,
    limit: Option<usize>,
    next_token: Option<String>,
}

impl ListQuery {
    /// `metadata` arrives as `metadata=<urlencoded key>=<urlencoded value>`
    /// repeated per entry, i.e. urlencoded twice as a whole.
    fn parse(raw: &str) -> Self {
        let mut query = Self::default();
        for pair in raw.split('&').filter(|pair| !pair.is_empty()) {
            let (key, value) = pair.split_once('=').unwrap_or((pair, ""));
            let (key, value) = (decode(key), decode(value));
            match key.as_str() {
                "metadata" => {
                    if let Some((name, expected)) = value.split_once('=') {
                        query.metadata.push((decode(name), decode(expected)));
                    }
                }
                "template" => query.template = Some(value),
                "state" => {
                    query.states = value
                        .split(',')
                        .filter(|s| !s.is_empty())
                        .map(str::to_string)
                        .collect()
                }
                "limit" => query.limit = value.parse().ok(),
                "nextToken" => query.next_token = Some(value),
                _ => {}
            }
        }
        query
    }

    /// Newest first; the token is the offset of the next page.
    fn page<'a>(&self, sandboxes: &'a [SandboxInfo]) -> (&'a [SandboxInfo], Option<usize>) {
        let offset: usize = self
            .next_token
            .as_deref()
            .and_then(|token| token.parse().ok())
            .unwrap_or(0);
        let limit = self.limit.unwrap_or(1000).min(1000);
        let end = offset.saturating_add(limit).min(sandboxes.len());
        let page = sandboxes.get(offset..end).unwrap_or_default();
        let next_offset = offset + page.len();
        let next = (next_offset < sandboxes.len()).then_some(next_offset);
        (page, next)
    }

    fn matches(&self, info: &SandboxInfo) -> bool {
        self.template
            .as_ref()
            .is_none_or(|template| template == &info.template)
            && (self.states.is_empty() || self.states.iter().any(|state| state == "running"))
            && self.metadata.iter().all(|(name, expected)| {
                info.metadata.get(name).and_then(Value::as_str) == Some(expected.as_str())
            })
    }
}

/// One round of percent-decoding.
fn decode(value: &str) -> String {
    let bytes = value.as_bytes();
    let mut out = Vec::with_capacity(bytes.len());
    let mut i = 0;
    while i < bytes.len() {
        let hex = bytes
            .get(i + 1..i + 3)
            .and_then(|hex| std::str::from_utf8(hex).ok())
            .and_then(|hex| u8::from_str_radix(hex, 16).ok());
        match (bytes[i] == b'%', hex) {
            (true, Some(byte)) => {
                out.push(byte);
                i += 3;
            }
            _ => {
                out.push(bytes[i]);
                i += 1;
            }
        }
    }
    String::from_utf8_lossy(&out).into_owned()
}

#[cfg(test)]
mod tests {
    use super::*;

    fn sandbox(id: &str, template: &str) -> SandboxInfo {
        let mut metadata = serde_json::Map::new();
        metadata.insert("team".into(), Value::String("core infra".into()));
        SandboxInfo {
            id: id.into(),
            template: template.into(),
            client_id: String::new(),
            metadata,
            started_at: OffsetDateTime::UNIX_EPOCH,
            end_at: OffsetDateTime::UNIX_EPOCH,
            cpu_count: 2,
            memory_mb: 1024,
            disk_size_mb: 20_480,
        }
    }

    #[test]
    fn parses_and_matches_list_query() {
        let query = ListQuery::parse(
            "metadata=team%3Dcore%2520infra&template=base%2Dv1&state=running,paused&limit=2&nextToken=4",
        );

        assert_eq!(query.metadata, [("team".into(), "core infra".into())]);
        assert_eq!(query.template.as_deref(), Some("base-v1"));
        assert_eq!(query.states, ["running", "paused"]);
        assert_eq!(query.limit, Some(2));
        assert_eq!(query.next_token.as_deref(), Some("4"));
        assert!(query.matches(&sandbox("one", "base-v1")));
        assert!(!query.matches(&sandbox("two", "other")));
    }

    #[test]
    fn paginates_with_next_offset() {
        let sandboxes = vec![
            sandbox("one", "base"),
            sandbox("two", "base"),
            sandbox("three", "base"),
        ];
        let (page, next) = ListQuery::parse("limit=2").page(&sandboxes);
        assert_eq!(
            page.iter().map(|info| info.id.as_str()).collect::<Vec<_>>(),
            ["one", "two"]
        );
        assert_eq!(next, Some(2));

        let (page, next) = ListQuery::parse("limit=2&nextToken=2").page(&sandboxes);
        assert_eq!(
            page.iter().map(|info| info.id.as_str()).collect::<Vec<_>>(),
            ["three"]
        );
        assert_eq!(next, None);

        let (page, next) = ListQuery::parse("nextToken=20").page(&sandboxes);
        assert!(page.is_empty());
        assert_eq!(next, None);
    }
}
