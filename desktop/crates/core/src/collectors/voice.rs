//! Voice input: the board records an utterance (a VOC1 frame, see protocol.rs), this
//! collector sends the PCM to the deskhub-voice service and answers the board with the
//! text, then (Settings > AI > Voice input > Answer questions) asks the service's local
//! assistant (/v1/answer) and sends the board a short spoken answer. The service is the one in Settings > AI > Voice input; it takes the server token
//! (secrets::REMOTE_TOKEN). Transcripts are never logged above debug level.

use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::Arc;
use std::time::{Duration, Instant};

use base64::Engine;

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
/// The assistant's answer shown on the board.
const MAX_ANSWER: usize = 380;
const ANSWER_TIMEOUT: Duration = Duration::from_secs(45);
const MAX_ANSWER_BODY: usize = 1024 * 1024;
/// Spoken audio: 15 s of 16 kHz s16le.
const MAX_SPK_PCM: usize = 480_000;
/// A voice_context older than this is not sent.
const CONTEXT_MAX_AGE: Duration = Duration::from_secs(30);

/// Where the flow's messages go: the board (Publisher), or a collector in tests.
trait Sink {
    fn json(&self, msg: Value);
    fn bin(&self, frame: Vec<u8>);
}

impl Sink for Publisher {
    fn json(&self, msg: Value) {
        self.send(msg);
    }
    fn bin(&self, frame: Vec<u8>) {
        self.send_bin(frame);
    }
}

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
    let mut context: Option<(Value, Instant)> = None;
    loop {
        let pcm = match ctx.incoming.recv().await {
            Ok(Incoming::Voice(pcm)) => pcm,
            Ok(Incoming::VoiceContext(v)) => {
                context = Some((v, Instant::now()));
                continue;
            }
            Ok(_) | Err(RecvError::Lagged(_)) => continue,
            Err(RecvError::Closed) => return,
        };
        let (on, url, answers) = {
            let s = ctx.settings.borrow();
            (
                s.ai.voice,
                s.ai.voice_url.trim().trim_end_matches('/').to_string(),
                s.ai.voice_answers,
            )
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
        // One context per recording: only new firmware sends one right before the VOC1 frame.
        let board = fresh_context(context.take().as_ref(), Instant::now());
        let (out, busy) = (ctx.out.clone(), busy.clone());
        tokio::spawn(async move {
            let _busy = BusyGuard(busy);
            match super::remote::token() {
                Ok(token) => flow(&out, &url, &token, &pcm, board, answers).await,
                Err(e) => answer(&out, Err(e)),
            }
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

/// The board's context if it is fresh enough, else None (sent as null).
fn fresh_context(ctx: Option<&(Value, Instant)>, now: Instant) -> Option<Value> {
    let (v, at) = ctx?;
    (now.saturating_duration_since(*at) < CONTEXT_MAX_AGE).then(|| v.clone())
}

fn answer(out: &impl Sink, result: Result<(String, String)>) {
    match result {
        Ok((text, _)) => {
            let text = cap(text.trim(), MAX_TEXT);
            log::debug!("voice: transcript of {} chars", text.chars().count());
            out.json(voice_msg("done", "text", &text));
        }
        Err(e) => {
            log::info!("voice: {e:#}");
            out.json(error_msg(&format!("{e:#}")));
        }
    }
}

/// Transcribe, then ask the assistant when `answers` is on, there is something said and the
/// board sent a fresh `context` (old firmware sends none and only understands "done").
async fn flow(out: &impl Sink, url: &str, token: &str, pcm: &[u8], context: Option<Value>, answers: bool) {
    let (text, language) = match transcribe_with_token(url, token, pcm).await {
        Ok(t) => t,
        Err(e) => return answer(out, Err(e)),
    };
    let text = cap(text.trim(), MAX_TEXT);
    if !answers || context.is_none() || text.is_empty() {
        return answer(out, Ok((text, language)));
    }
    log::debug!("voice: transcript of {} chars", text.chars().count());
    out.json(voice_msg("thinking", "text", &text));
    match ask(url, token, &text, &language, context).await {
        Ok(a) => {
            if let Some(pcm) = a.pcm {
                let mut frame = Vec::with_capacity(8 + pcm.len());
                frame.extend_from_slice(b"SPK1");
                frame.extend_from_slice(&((pcm.len() / 2) as u32).to_le_bytes());
                frame.extend_from_slice(&pcm);
                out.bin(frame);
            }
            let mut m = voice_msg("answer", "text", &text);
            m["answer"] = json!(cap(a.answer.trim(), MAX_ANSWER));
            if let Some(t) = a.timer {
                m["timer"] = json!(t);
            }
            out.json(m);
        }
        Err(e) => {
            log::info!("voice: {e:#}");
            let mut m = error_msg(&format!("{e:#}"));
            m["text"] = json!(text);
            out.json(m);
        }
    }
}

struct Answer {
    answer: String,
    timer: Option<i64>,
    /// s16le 16 kHz mono, even length, at most 15 s.
    pcm: Option<Vec<u8>>,
}

/// POST /v1/answer. Bad or odd-sized audio is dropped: the answer text still counts.
async fn ask(url: &str, token: &str, text: &str, language: &str, context: Option<Value>) -> Result<Answer> {
    let client = reqwest::Client::builder().timeout(ANSWER_TIMEOUT).user_agent("deskhub").build()?;
    let body = serde_json::to_vec(&json!({"text": text, "language": language, "context": context}))?;
    let resp = client
        .post(format!("{url}/v1/answer"))
        .bearer_auth(token)
        .header("content-type", "application/json")
        .body(body)
        .send()
        .await
        .map_err(|e| {
            if e.is_connect() {
                anyhow!("The assistant is unreachable")
            } else {
                crate::plex::send_err(e)
            }
        })?;
    match resp.status().as_u16() {
        200 => {}
        401 => bail!("The assistant refused the token"),
        502 => bail!("The assistant is not available"),
        503 => bail!("The assistant is busy"),
        s => bail!("The assistant answered {s}"),
    }
    let body = crate::plex::read_limited(resp, MAX_ANSWER_BODY).await?;
    let v: Value = serde_json::from_slice(&body).context("the reply isn't JSON")?;
    let answer = v.get("answer").and_then(Value::as_str).context("the reply has no answer")?.to_string();
    let timer = v.get("timer_seconds").and_then(Value::as_i64).filter(|t| *t > 0);
    let pcm = v
        .get("audio_b64")
        .and_then(Value::as_str)
        .and_then(|b| base64::engine::general_purpose::STANDARD.decode(b).ok())
        .filter(|p| !p.is_empty() && p.len() % 2 == 0)
        .map(|mut p| {
            p.truncate(MAX_SPK_PCM);
            p
        });
    Ok(Answer { answer, timer, pcm })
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
/// Returns the text and its language code ("de" when the service names none).
pub async fn transcribe_with_token(url: &str, token: &str, pcm: &[u8]) -> Result<(String, String)> {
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
    let text = v.get("text").and_then(Value::as_str).context("the reply has no text")?.to_string();
    let language = v.get("language").and_then(Value::as_str).filter(|l| !l.is_empty()).unwrap_or("de");
    Ok((text, language.to_string()))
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

    /// Serves one connection per reply, in order; returns the raw requests.
    async fn fake_seq(replies: Vec<(&'static str, String)>) -> (String, tokio::task::JoinHandle<Vec<Vec<u8>>>) {
        let listener = TcpListener::bind("127.0.0.1:0").await.unwrap();
        let url = format!("http://127.0.0.1:{}", listener.local_addr().unwrap().port());
        let h = tokio::spawn(async move {
            let mut reqs = Vec::new();
            for (status, body) in replies {
                let (mut s, _) = listener.accept().await.unwrap();
                let mut req = Vec::new();
                let mut buf = [0u8; 4096];
                loop {
                    let n = s.read(&mut buf).await.unwrap();
                    req.extend_from_slice(&buf[..n]);
                    let Some(p) = req.windows(4).position(|w| w == b"\r\n\r\n") else {
                        if n == 0 {
                            break;
                        }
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
                let reply = format!(
                    "HTTP/1.1 {status}\r\ncontent-type: application/json\r\ncontent-length: {}\r\nconnection: close\r\n\r\n{body}",
                    body.len()
                );
                s.write_all(reply.as_bytes()).await.unwrap();
                reqs.push(req);
            }
            reqs
        });
        (url, h)
    }

    #[derive(Default)]
    struct Rec(std::sync::Mutex<Vec<std::result::Result<Value, Vec<u8>>>>);
    impl Sink for Rec {
        fn json(&self, msg: Value) {
            self.0.lock().unwrap().push(Ok(msg));
        }
        fn bin(&self, frame: Vec<u8>) {
            self.0.lock().unwrap().push(Err(frame));
        }
    }

    impl Rec {
        fn take(&self) -> Vec<std::result::Result<Value, Vec<u8>>> {
            std::mem::take(&mut *self.0.lock().unwrap())
        }
    }

    fn b64(pcm: &[u8]) -> String {
        base64::engine::general_purpose::STANDARD.encode(pcm)
    }

    const TRANSCRIPT: &str = r#"{"text":"Wie spaet ist es","language":"de"}"#;

    fn state_of(m: &std::result::Result<Value, Vec<u8>>) -> String {
        m.as_ref().unwrap()["state"].as_str().unwrap().to_string()
    }

    #[tokio::test]
    async fn answer_flow_happy_path() {
        let reply = format!(
            r#"{{"answer":"Es ist drei Uhr.","language":"de","timer_seconds":300,"audio_b64":"{}"}}"#,
            b64(&[1, 0, 2, 0, 3, 0])
        );
        let (url, h) = fake_seq(vec![("200 OK", TRANSCRIPT.into()), ("200 OK", reply)]).await;
        let rec = Rec::default();
        let ctx = json!({"type": "voice_context", "city": "Wien"});
        flow(&rec, &url, "tok", &[0, 0], Some(ctx.clone()), true).await;
        let got = rec.take();
        assert_eq!(got.len(), 3);
        assert_eq!(got[0].as_ref().unwrap(), &json!({"type":"voice","state":"thinking","text":"Wie spaet ist es"}));
        let mut want = b"SPK1".to_vec();
        want.extend_from_slice(&3u32.to_le_bytes());
        want.extend_from_slice(&[1, 0, 2, 0, 3, 0]);
        assert_eq!(got[1].as_ref().unwrap_err(), &want);
        assert_eq!(
            got[2].as_ref().unwrap(),
            &json!({"type":"voice","state":"answer","text":"Wie spaet ist es","answer":"Es ist drei Uhr.","timer":300})
        );
        let reqs = h.await.unwrap();
        let req = String::from_utf8_lossy(&reqs[1]).to_string();
        assert!(req.to_lowercase().starts_with("post /v1/answer "));
        assert!(req.to_lowercase().contains("authorization: bearer tok"));
        let body: Value = serde_json::from_str(req.split("\r\n\r\n").nth(1).unwrap()).unwrap();
        assert_eq!(body, json!({"text":"Wie spaet ist es","language":"de","context":ctx}));
    }

    #[tokio::test]
    async fn answers_off_sends_done_only() {
        let (url, h) = fake_seq(vec![("200 OK", TRANSCRIPT.into())]).await;
        let rec = Rec::default();
        flow(&rec, &url, "tok", &[0, 0], None, false).await;
        let got = rec.take();
        assert_eq!(got.len(), 1);
        assert_eq!(got[0].as_ref().unwrap(), &json!({"type":"voice","state":"done","text":"Wie spaet ist es"}));
        assert_eq!(h.await.unwrap().len(), 1);
    }

    #[tokio::test]
    async fn no_context_means_done_only() {
        let (url, h) = fake_seq(vec![("200 OK", TRANSCRIPT.into())]).await;
        let rec = Rec::default();
        flow(&rec, &url, "tok", &[0, 0], None, true).await;
        let got = rec.take();
        assert_eq!(got.len(), 1, "no thinking, no SPK1, no answer");
        assert_eq!(got[0].as_ref().unwrap(), &json!({"type":"voice","state":"done","text":"Wie spaet ist es"}));
        assert_eq!(h.await.unwrap().len(), 1, "/v1/answer not called");
    }

    #[tokio::test]
    async fn empty_transcript_skips_answer() {
        let (url, _h) = fake_seq(vec![("200 OK", r#"{"text":"  "}"#.into())]).await;
        let rec = Rec::default();
        flow(&rec, &url, "tok", &[0, 0], Some(json!({"city": "Wien"})), true).await;
        let got = rec.take();
        assert_eq!(got.len(), 1);
        assert_eq!(got[0].as_ref().unwrap(), &json!({"type":"voice","state":"done","text":""}));
    }

    #[tokio::test]
    async fn answer_error_keeps_transcript() {
        for (status, want) in [
            ("502 Bad Gateway", "The assistant is not available"),
            ("401 Unauthorized", "The assistant refused the token"),
            ("503 Service Unavailable", "The assistant is busy"),
            ("500 Internal Server Error", "The assistant answered 500"),
        ] {
            let (url, _h) = fake_seq(vec![("200 OK", TRANSCRIPT.into()), (status, "{}".into())]).await;
            let rec = Rec::default();
            flow(&rec, &url, "tok", &[0, 0], Some(json!({"city": "Wien"})), true).await;
            let got = rec.take();
            assert_eq!(state_of(&got[0]), "thinking");
            assert_eq!(
                got[1].as_ref().unwrap(),
                &json!({"type":"voice","state":"error","text":"Wie spaet ist es","error":want})
            );
        }
    }

    #[tokio::test]
    async fn bad_audio_still_sends_the_answer() {
        for audio in [json!("!!notbase64!!"), json!(b64(&[1, 2, 3])), json!(""), Value::Null] {
            let reply = json!({"answer":"Hi","language":"en","timer_seconds":null,"audio_b64":audio}).to_string();
            let (url, _h) = fake_seq(vec![("200 OK", TRANSCRIPT.into()), ("200 OK", reply)]).await;
            let rec = Rec::default();
            flow(&rec, &url, "tok", &[0, 0], Some(json!({"city": "Wien"})), true).await;
            let got = rec.take();
            assert_eq!(got.len(), 2, "no audio frame for {audio}");
            assert_eq!(
                got[1].as_ref().unwrap(),
                &json!({"type":"voice","state":"answer","text":"Wie spaet ist es","answer":"Hi"})
            );
        }
    }

    #[tokio::test]
    async fn long_audio_is_capped_and_answer_cut() {
        let reply = json!({"answer":"x".repeat(500),"audio_b64":b64(&vec![0u8; MAX_SPK_PCM + 100])}).to_string();
        let (url, _h) = fake_seq(vec![("200 OK", TRANSCRIPT.into()), ("200 OK", reply)]).await;
        let rec = Rec::default();
        flow(&rec, &url, "tok", &[0, 0], Some(json!({"city": "Wien"})), true).await;
        let got = rec.take();
        let frame = got[1].as_ref().unwrap_err();
        assert_eq!(frame.len(), 8 + MAX_SPK_PCM);
        assert_eq!(&frame[4..8], &((MAX_SPK_PCM / 2) as u32).to_le_bytes());
        assert_eq!(got[2].as_ref().unwrap()["answer"].as_str().unwrap().len(), MAX_ANSWER);
    }

    #[test]
    fn stale_context_is_dropped() {
        let now = Instant::now();
        let v = json!({"city": "Wien"});
        assert_eq!(fresh_context(None, now), None);
        assert_eq!(fresh_context(Some(&(v.clone(), now)), now), Some(v.clone()));
        let old = now.checked_sub(Duration::from_secs(31)).unwrap();
        assert_eq!(fresh_context(Some(&(v, old)), now), None);
    }

    #[tokio::test]
    async fn transcribes_with_token_and_body() {
        let (url, h) = fake("200 OK", r#"{"text":"Hallo Welt"}"#).await;
        let (text, lang) = transcribe_with_token(&format!("{url}/"), "tok", &[1, 2, 3, 4]).await.unwrap();
        assert_eq!(text, "Hallo Welt");
        assert_eq!(lang, "de");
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
