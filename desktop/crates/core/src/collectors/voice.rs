//! Voice input: the board records an utterance (a VOC1 frame, see protocol.rs), this
//! collector sends the PCM to the deskhub-voice service and answers the board with the
//! text. The service is the one in Settings > AI > Voice input; it takes the server token
//! (secrets::REMOTE_TOKEN). Transcripts are never logged above debug level.

use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::Arc;
use std::time::Duration;

use anyhow::{anyhow, bail, Context, Result};
use serde_json::{json, Value};
use tokio::sync::broadcast::error::RecvError;

use super::Ctx;
use crate::protocol::Incoming;
use crate::session::Publisher;

const TIMEOUT: Duration = Duration::from_secs(60);
const MAX_BODY: usize = 16 * 1024;
/// The board shows the text in a small field: cut anything longer.
const MAX_TEXT: usize = 400;

fn voice_msg(state: &str, key: &str, value: &str) -> Value {
    let mut m = json!({"type": "voice", "state": state});
    if !key.is_empty() {
        m[key] = json!(value);
    }
    m
}

fn error_msg(text: &str) -> Value {
    voice_msg("error", "error", text)
}

pub async fn run(mut ctx: Ctx) {
    let busy = Arc::new(AtomicBool::new(false));
    loop {
        let pcm = match ctx.incoming.recv().await {
            Ok(Incoming::Voice(pcm)) => pcm,
            Ok(_) | Err(RecvError::Lagged(_)) => continue,
            Err(RecvError::Closed) => return,
        };
        let (on, url) = {
            let s = ctx.settings.borrow();
            (s.ai.voice, s.ai.voice_url.trim().trim_end_matches('/').to_string())
        };
        if !on || url.is_empty() {
            ctx.out.send(error_msg("Voice input is off in the app"));
            continue;
        }
        if busy.swap(true, Ordering::AcqRel) {
            ctx.out.send(error_msg("Busy, try again"));
            continue;
        }
        ctx.out.send(voice_msg("working", "", ""));
        let (out, busy) = (ctx.out.clone(), busy.clone());
        tokio::spawn(async move {
            let _busy = BusyGuard(busy);
            answer(&out, transcribe(&url, &pcm).await);
        });
    }
}

/// Clears the busy flag when dropped, so a panic in the task can't leave it set.
struct BusyGuard(Arc<AtomicBool>);

impl Drop for BusyGuard {
    fn drop(&mut self) {
        self.0.store(false, Ordering::Release);
    }
}

fn answer(out: &Publisher, result: Result<String>) {
    match result {
        Ok(text) => {
            let text = cap(text.trim(), MAX_TEXT);
            log::debug!("voice: transcript of {} chars", text.chars().count());
            out.send(voice_msg("done", "text", &text));
        }
        Err(e) => {
            log::info!("voice: {e:#}");
            out.send(error_msg(&format!("{e:#}")));
        }
    }
}

/// At most `max` bytes of `s`, cut on a char boundary.
fn cap(s: &str, max: usize) -> String {
    if s.len() <= max {
        return s.to_string();
    }
    let mut end = max;
    while !s.is_char_boundary(end) {
        end -= 1;
    }
    s[..end].to_string()
}

/// Transcribes `pcm` (s16le 16 kHz mono) with the voice service at `url`.
pub async fn transcribe(url: &str, pcm: &[u8]) -> Result<String> {
    let token = super::remote::token()?;
    transcribe_with_token(url, &token, pcm).await
}

pub async fn transcribe_with_token(url: &str, token: &str, pcm: &[u8]) -> Result<String> {
    let url = url.trim().trim_end_matches('/');
    if url.is_empty() {
        bail!("no voice service set");
    }
    let client = reqwest::Client::builder().timeout(TIMEOUT).user_agent("deskhub").build()?;
    let resp = client
        .post(format!("{url}/v1/transcribe"))
        .bearer_auth(token)
        .header("content-type", "application/octet-stream")
        .body(pcm.to_vec())
        .send()
        .await
        .map_err(|e| {
            if e.is_connect() {
                anyhow!("Voice service unreachable")
            } else {
                crate::plex::send_err(e)
            }
        })?;
    match resp.status().as_u16() {
        200 => {}
        401 => bail!("The voice service refused the token"),
        413 => bail!("Recording too long"),
        503 => bail!("Voice service busy"),
        s => bail!("Voice service answered {s}"),
    }
    let body = crate::plex::read_limited(resp, MAX_BODY).await?;
    let v: Value = serde_json::from_slice(&body).context("the reply isn't JSON")?;
    Ok(v.get("text")
        .and_then(Value::as_str)
        .context("the reply has no text")?
        .to_string())
}

#[cfg(test)]
mod tests {
    use super::*;
    use tokio::io::{AsyncReadExt, AsyncWriteExt};
    use tokio::net::TcpListener;

    /// Serves one request with `status` / `body`; returns the raw request it got.
    async fn fake(status: &str, body: &str) -> (String, tokio::task::JoinHandle<Vec<u8>>) {
        let listener = TcpListener::bind("127.0.0.1:0").await.unwrap();
        let url = format!("http://127.0.0.1:{}", listener.local_addr().unwrap().port());
        let reply = format!(
            "HTTP/1.1 {status}\r\ncontent-type: application/json\r\ncontent-length: {}\r\nconnection: close\r\n\r\n{body}",
            body.len()
        );
        let h = tokio::spawn(async move {
            let (mut s, _) = listener.accept().await.unwrap();
            let mut req = Vec::new();
            let mut buf = [0u8; 4096];
            loop {
                let n = s.read(&mut buf).await.unwrap();
                req.extend_from_slice(&buf[..n]);
                let Some(p) = req.windows(4).position(|w| w == b"\r\n\r\n") else {
                    continue;
                };
                let head = String::from_utf8_lossy(&req[..p]).to_lowercase();
                let len = head
                    .lines()
                    .find_map(|l| l.strip_prefix("content-length:"))
                    .and_then(|v| v.trim().parse::<usize>().ok())
                    .unwrap_or(0);
                if req.len() >= p + 4 + len || n == 0 {
                    break;
                }
            }
            s.write_all(reply.as_bytes()).await.unwrap();
            req
        });
        (url, h)
    }

    #[tokio::test]
    async fn transcribes_with_token_and_body() {
        let (url, h) = fake("200 OK", r#"{"text":"Hallo Welt"}"#).await;
        let text = transcribe_with_token(&format!("{url}/"), "tok", &[1, 2, 3, 4]).await.unwrap();
        assert_eq!(text, "Hallo Welt");
        let req = h.await.unwrap();
        let head = String::from_utf8_lossy(&req).to_lowercase();
        assert!(head.starts_with("post /v1/transcribe "));
        assert!(head.contains("authorization: bearer tok"));
        assert!(head.contains("application/octet-stream"));
        assert!(req.ends_with(&[1, 2, 3, 4]));
    }

    #[tokio::test]
    async fn maps_http_errors() {
        for (status, want) in [
            ("401 Unauthorized", "The voice service refused the token"),
            ("413 Payload Too Large", "Recording too long"),
            ("503 Service Unavailable", "Voice service busy"),
            ("500 Internal Server Error", "Voice service answered 500"),
        ] {
            let (url, _h) = fake(status, "{}").await;
            let err = transcribe_with_token(&url, "tok", &[0, 0]).await.unwrap_err();
            assert_eq!(format!("{err:#}"), want);
        }
    }

    #[tokio::test]
    async fn unreachable_service() {
        let l = TcpListener::bind("127.0.0.1:0").await.unwrap();
        let url = format!("http://127.0.0.1:{}", l.local_addr().unwrap().port());
        drop(l);
        let err = transcribe_with_token(&url, "tok", &[0, 0]).await.unwrap_err();
        assert_eq!(format!("{err:#}"), "Voice service unreachable");
    }

    #[tokio::test]
    async fn busy_guard_clears_on_panic() {
        let busy = Arc::new(AtomicBool::new(true));
        let b = busy.clone();
        let res = tokio::spawn(async move {
            let _busy = BusyGuard(b);
            panic!("boom");
        })
        .await;
        assert!(res.is_err());
        assert!(!busy.load(Ordering::Acquire));

        busy.store(true, Ordering::Release);
        drop(BusyGuard(busy.clone()));
        assert!(!busy.load(Ordering::Acquire));
    }

    #[test]
    fn cap_cuts_on_char_boundary() {
        assert_eq!(cap("abc", 5), "abc");
        assert_eq!(cap("aäb", 2), "a");
        assert_eq!(cap(&"x".repeat(500), MAX_TEXT).len(), MAX_TEXT);
    }
}
