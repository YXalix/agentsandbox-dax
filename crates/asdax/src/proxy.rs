//! Byte-level reverse proxy to the guest's envd, routed by sandbox id.
//!
//! The SDK addresses envd through the control plane and names the sandbox in
//! the `E2b-Sandbox-Id` header; the request goes to the host port forwarded to
//! that sandbox's envd.  Bodies are streamed in both directions and never
//! looked at, so long-lived command output and large uploads pass unchanged.

use std::convert::Infallible;

use anyhow::{Context, Result};
use axum::body::Body;
use axum::http::header;
use axum::response::{IntoResponse, Response};
use bytes::Bytes;
use http_body::Frame;
use http_body_util::combinators::UnsyncBoxBody;
use http_body_util::{BodyExt, Empty, StreamBody};
use hyper::StatusCode;
use hyper::{Request, Uri};
use hyper_util::client::legacy::Client;
use hyper_util::client::legacy::connect::HttpConnector;
use hyper_util::rt::TokioExecutor;
use tracing::error;

use crate::sandbox::{App, NotFound};

pub(crate) type BoxError = Box<dyn std::error::Error + Send + Sync>;

pub type HttpClient = Client<HttpConnector, UnsyncBoxBody<Bytes, BoxError>>;

/// Request headers that belong to one connection rather than to the message.
const REQUEST_ONLY: &[&str] = &[
    "connection",
    "proxy-connection",
    "keep-alive",
    "te",
    "trailer",
    "transfer-encoding",
    "upgrade",
    "host",
];

/// Response headers hyper produces itself for the client connection.
const RESPONSE_ONLY: &[&str] = &["connection", "keep-alive", "transfer-encoding", "upgrade"];

pub fn client() -> HttpClient {
    Client::builder(TokioExecutor::new()).build(HttpConnector::new())
}

pub fn json_error(status: StatusCode, message: &str) -> Response<Body> {
    (
        status,
        axum::Json(serde_json::json!({ "code": status.as_u16(), "message": message })),
    )
        .into_response()
}

/// Forward one envd request.  Errors are answered, not returned, since the
/// caller is middleware.
pub async fn forward(app: &App, req: Request<Body>, sandbox_id: &str) -> Response<Body> {
    match send(app, req, sandbox_id).await {
        Ok(response) => response,
        Err(error) if error.is::<NotFound>() => json_error(
            StatusCode::NOT_FOUND,
            &format!("sandbox {sandbox_id} not found"),
        ),
        Err(error) => {
            error!("envd request for sandbox {sandbox_id} failed: {error:#}");
            json_error(StatusCode::BAD_GATEWAY, "envd unreachable")
        }
    }
}

async fn send(app: &App, req: Request<Body>, sandbox_id: &str) -> Result<Response<Body>> {
    let port = app
        .port(sandbox_id)
        .await
        .ok_or_else(|| NotFound(format!("sandbox {sandbox_id} not found")))?;
    let (mut parts, body) = req.into_parts();

    // The SDK talks to envd at the root.  The hosted control plane exposes the
    // same under /proxy, which is where the benchmark reads its metrics from.
    let path = parts
        .uri
        .path()
        .strip_prefix("/proxy")
        .unwrap_or(parts.uri.path());
    let target = match parts.uri.query() {
        Some(query) => format!("http://127.0.0.1:{port}{path}?{query}"),
        None => format!("http://127.0.0.1:{port}{path}"),
    };
    parts.uri = target.parse::<Uri>()?;

    let has_body = parts.headers.contains_key(header::CONTENT_LENGTH)
        || parts.headers.contains_key(header::TRANSFER_ENCODING);
    for name in REQUEST_ONLY {
        parts.headers.remove(*name);
    }
    // hyper keeps an incoming content-length and holds the stream to it.
    let body: UnsyncBoxBody<Bytes, BoxError> = if has_body {
        let frames = futures::stream::StreamExt::map(body.into_data_stream(), |result| {
            result.map(Frame::data).map_err(BoxError::from)
        });
        StreamBody::new(frames).boxed_unsync()
    } else {
        // Avoid chunked encoding for requests that carry no body at all.
        Empty::new()
            .map_err(|never: Infallible| match never {})
            .boxed_unsync()
    };
    let response = app
        .http
        .request(Request::from_parts(parts, body))
        .await
        .with_context(|| format!("connect to envd on port {port}"))?;

    let (mut parts, body) = response.into_parts();
    for name in RESPONSE_ONLY {
        parts.headers.remove(*name);
    }
    // Trailers are not used by envd; an empty data frame ends the body.
    let body = body.map_frame(|frame| Frame::data(frame.into_data().unwrap_or_default()));
    Ok(Response::from_parts(parts, Body::new(body)))
}
