//! Claude Code on a server (Settings > AI): polls a deskhub-relay (crate::relay) for its
//! sessions and hourly usage. The alerts and ai collectors read the result from `Ctx.remote`:
//! server sessions become alerts labelled with the server's name, server usage is counted
//! with this PC's. The server's plan limits (/v1/limits) are kept too; the ai collector
//! shows them when they are newer than this PC's own reading.
//!
//! Replies are untrusted LAN data: size-capped, at most MAX_SESSIONS sessions, text folded
//! to ASCII and cut, ids sanitised. Session times are moved onto this PC's clock.

use std::collections::HashMap;
use std::sync::Arc;
use std::time::Duration;

use anyhow::{bail, Context, Result};
use serde_json::Value;
use tokio::sync::watch;

use super::ai::Usage;
use super::alerts::{ascii_fold, sanitize_id, Session};
use crate::secrets;
use crate::settings::Settings;

const POLL: Duration = Duration::from_secs(2);
/// Usage is asked every this many polls (10 s).
const USAGE_EVERY: u32 = 5;
const TIMEOUT: Duration = Duration::from_secs(5);
const MAX_BODY: usize = 1024 * 1024;
const MAX_SESSIONS: usize = 32;
const MAX_HOURS: usize = 8 * 24 * 8;
/// Failed polls before the server's sessions are dropped (no stale alert for 30 minutes).
const FAILS_BEFORE_CLEAR: u32 = 3;

/// What the app knows about the server now.
#[derive(Debug, Clone, Default, PartialEq)]
pub struct RemoteSnap {
    /// A server URL is set.
    pub configured: bool,
    /// The last poll worked.
    pub ok: bool,
    /// Why the last poll failed ("" when it worked).
    pub error: String,
    /// The server's name, for alert labels.
    pub host: String,
    /// Session id -> session (`host` set, `updated` on this PC's clock).
    pub sessions: HashMap<String, Session>,
    /// Hourly records (`ts` = hour start) plus one zero record at the last activity.
    pub usage: Vec<Usage>,
    /// The server's plan limits `{five_hour, seven_day, updated}`; None when it has none
    /// (or is an older relay without /v1/limits).
    pub limits: Option<Value>,
}

pub type RemoteRx = watch::Receiver<Arc<RemoteSnap>>;

pub fn channel() -> (watch::Sender<Arc<RemoteSnap>>, RemoteRx) {
    watch::channel(Arc::new(RemoteSnap::default()))
}

/// Seconds to add to a server time to put it on this PC's clock, from a /v1/sessions reply.
pub fn clock_skew(v: &Value, local_now: f64) -> Result<f64> {
    let server_now = v["now"].as_f64().context("reply without the server's time")?;
    Ok(local_now - server_now)
}

/// A /v1/sessions reply: the server's name and its sessions, times moved by the clock gap.
pub fn parse_sessions(v: &Value, local_now: f64) -> Result<(String, HashMap<String, Session>)> {
    let skew = clock_skew(v, local_now)?;
    let host = ascii_fold(v["host"].as_str().unwrap_or("server"), 20);
    let mut out = HashMap::new();
    let Some(list) = v["sessions"].as_object() else {
        bail!("reply without sessions");
    };
    for (id, s) in list.iter().take(MAX_SESSIONS) {
        let id = sanitize_id(id);
        let state = s["state"].as_str().unwrap_or_default();
        let Some(updated) = s["updated"].as_f64() else { continue };
        if id.is_empty() || !matches!(state, "permission" | "input" | "idle" | "working") {
            continue;
        }
        out.insert(
            id,
            Session {
                state: state.to_string(),
                message: ascii_fold(s["message"].as_str().unwrap_or_default(), 200),
                project: ascii_fold(s["project"].as_str().unwrap_or_default(), 40),
                updated: updated + skew,
                pids: Vec::new(),
                host: host.clone(),
                request: sanitize_id(s["request"].as_str().unwrap_or_default()),
                detail: ascii_fold(s["detail"].as_str().unwrap_or_default(), 120),
                cause: ascii_fold(s["cause"].as_str().unwrap_or_default(), 60),
            },
        );
    }
    Ok((host, out))
}

/// A /v1/usage reply: its revision, and the records unless it says `unchanged`.
pub fn parse_usage(v: &Value) -> Result<(i64, Option<Vec<Usage>>)> {
    let rev = v["rev"].as_i64().context("reply without a revision")?;
    if v["unchanged"].as_bool() == Some(true) {
        return Ok((rev, None));
    }
    let Some(hours) = v["hours"].as_array() else {
        bail!("reply without hours");
    };
    let mut out = Vec::new();
    for h in hours.iter().take(MAX_HOURS) {
        let f = |i: usize| h[i].as_i64().filter(|n| *n >= 0);
        let (Some(hour), Some(total), Some(output), Some(n)) = (f(0), f(2), f(3), f(4)) else {
            continue;
        };
        out.push(Usage {
            ts: hour * 1000,
            model: ascii_fold(h[1].as_str().unwrap_or("Other"), 16),
            total,
            output,
            n,
        });
    }
    // The last activity, to the second (hours start on the hour): counts nothing.
    if let Some(last) = v["last_active"].as_i64().filter(|s| *s > 0) {
        out.push(Usage { ts: last * 1000, model: String::new(), total: 0, output: 0, n: 0 });
    }
    out.sort_by_key(|u| u.ts);
    Ok((rev, Some(out)))
}

/// A /v1/limits reply: only `five_hour` / `seven_day` windows with a percentage and a reset,
/// and `updated`. None when no window is left (`{}`, an error body, an older relay).
pub fn parse_limits(v: &Value) -> Option<Value> {
    let mut out = serde_json::Map::new();
    for name in ["five_hour", "seven_day"] {
        let w = &v[name];
        if let (Some(pct), Some(reset)) = (w["pct"].as_f64(), w["reset"].as_i64()) {
            if pct.is_finite() && reset > 0 {
                out.insert(name.into(), serde_json::json!({"pct": pct.clamp(0.0, 1000.0), "reset": reset}));
            }
        }
    }
    if out.is_empty() {
        return None;
    }
    out.insert("updated".into(), serde_json::json!(v["updated"].as_i64().unwrap_or(0)));
    Some(Value::Object(out))
}

/// Limits from parse_limits with `updated` (the server's clock) moved onto this PC's clock by
/// `skew` (clock_skew), as session times are, so it compares with this PC's readings. The
/// resets stay: they are Anthropic's times, not the server's clock. `updated` 0 (unknown)
/// stays 0.
pub fn limits_to_this_clock(mut limits: Value, skew: f64) -> Value {
    if let Some(u) = limits["updated"].as_i64().filter(|u| *u > 0) {
        limits["updated"] = serde_json::json!(u + skew.round() as i64);
    }
    limits
}

fn now_secs() -> f64 {
    std::time::SystemTime::now()
        .duration_since(std::time::UNIX_EPOCH)
        .map(|d| d.as_secs_f64())
        .unwrap_or(0.0)
}

async fn get_json(client: &reqwest::Client, url: &str, token: &str) -> Result<Value> {
    let resp = client
        .get(url)
        .bearer_auth(token)
        .send()
        .await
        .map_err(crate::plex::send_err)?;
    if resp.status().as_u16() == 401 {
        bail!("the server refused the token");
    }
    let body = crate::plex::read_limited(resp, MAX_BODY).await?;
    serde_json::from_slice(&body).context("the reply isn't JSON")
}

/// Sends the board's Allow / Deny for permission request `request` of server session `id`.
pub async fn decide(url: &str, id: &str, request: &str, behavior: &str) -> Result<()> {
    let url = url.trim().trim_end_matches('/');
    if url.is_empty() {
        bail!("no server set");
    }
    // Ids are [A-Za-z0-9_-] (sanitize_id), behavior allow|deny: nothing to escape.
    if !matches!(behavior, "allow" | "deny") {
        bail!("unknown answer {behavior:?}");
    }
    let client = reqwest::Client::builder().timeout(TIMEOUT).user_agent("deskhub").build()?;
    let resp = client
        .post(format!("{url}/v1/decide?id={id}&request={request}&behavior={behavior}"))
        .bearer_auth(token()?)
        .send()
        .await
        .map_err(crate::plex::send_err)?;
    match resp.status().as_u16() {
        200 => Ok(()),
        401 => bail!("the server refused the token"),
        409 => bail!("the request was already answered"),
        s => bail!("the server answered {s}"),
    }
}

pub(crate) fn token() -> Result<String> {
    secrets::system_store_for(secrets::REMOTE_TOKEN)
        .get()
        .map_err(|e| anyhow::anyhow!("credential store: {e:#}"))?
        .filter(|t| !t.is_empty())
        .context("no token saved for the server")
}

pub async fn run(tx: watch::Sender<Arc<RemoteSnap>>, mut settings: watch::Receiver<Settings>) {
    let client = match reqwest::Client::builder().timeout(TIMEOUT).user_agent("deskhub").build() {
        Ok(c) => c,
        Err(e) => {
            log::warn!("remote claude: {e}");
            return;
        }
    };
    let mut snap = RemoteSnap::default();
    let mut url = String::new();
    let (mut rev, mut tick, mut fails) = (-1_i64, 0_u32, 0_u32);
    loop {
        let want = settings.borrow().ai.remote_url.trim().trim_end_matches('/').to_string();
        if want != url {
            url = want;
            snap = RemoteSnap { configured: !url.is_empty(), ..Default::default() };
            (rev, tick, fails) = (-1, 0, 0);
            tx.send_replace(Arc::new(snap.clone()));
        }
        if url.is_empty() {
            if settings.changed().await.is_err() {
                return;
            }
            continue;
        }
        let result = async {
            let token = token()?;
            let v = get_json(&client, &format!("{url}/v1/sessions"), &token).await?;
            let local_now = now_secs();
            let skew = clock_skew(&v, local_now)?;
            let (host, sessions) = parse_sessions(&v, local_now)?;
            snap.host = host;
            snap.sessions = sessions;
            if tick % USAGE_EVERY == 0 {
                let v = get_json(&client, &format!("{url}/v1/usage?rev={rev}"), &token).await?;
                let (r, usage) = parse_usage(&v)?;
                rev = r;
                if let Some(u) = usage {
                    snap.usage = u;
                }
                // Optional: an older relay (404) or a failure leaves the sessions and usage alone.
                match get_json(&client, &format!("{url}/v1/limits"), &token).await {
                    Ok(v) => snap.limits = parse_limits(&v).map(|l| limits_to_this_clock(l, skew)),
                    Err(e) => log::debug!("remote claude limits: {e:#}"),
                }
            }
            anyhow::Ok(())
        }
        .await;
        tick = tick.wrapping_add(1);
        match result {
            Ok(()) => {
                fails = 0;
                snap.ok = true;
                snap.error.clear();
            }
            Err(e) => {
                fails += 1;
                snap.ok = false;
                snap.error = format!("{e:#}");
                if fails >= FAILS_BEFORE_CLEAR {
                    snap.sessions.clear();
                    snap.limits = None;
                }
                // Ask for everything again once it answers.
                rev = -1;
                tick = 0;
            }
        }
        tx.send_if_modified(|cur| {
            if **cur == snap {
                return false;
            }
            *cur = Arc::new(snap.clone());
            true
        });
        tokio::select! {
            _ = tokio::time::sleep(POLL) => {}
            r = settings.changed() => if r.is_err() { return },
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;

    #[test]
    fn sessions_are_cleaned_and_moved_to_this_clock() {
        let v = json!({"now": 1000.0, "host": "vibecode", "sessions": {
            "abc-1": {"state": "permission", "message": "Claude needs your permission to use Bash",
                      "project": "deskhub", "updated": 990.0, "request": "r1", "detail": "Bash: ls"},
            "bad/../id": {"state": "input", "updated": 995.0},
            "x": {"state": "nonsense", "updated": 995.0},
            "y": {"state": "idle"}
        }});
        let (host, s) = parse_sessions(&v, 1100.0).unwrap();
        assert_eq!(host, "vibecode");
        assert_eq!(s.len(), 2);
        let a = &s["abc-1"];
        assert_eq!((a.request.as_str(), a.detail.as_str()), ("r1", "Bash: ls"));
        assert_eq!(a.updated, 1090.0); // 10 s before the server's now, on this clock
        assert_eq!((a.host.as_str(), a.project.as_str()), ("vibecode", "deskhub"));
        assert!(a.pids.is_empty());
        assert!(s.contains_key("badid"));
        assert!(parse_sessions(&json!({"sessions": {}}), 0.0).is_err());
    }

    #[test]
    fn limits_are_cleaned() {
        let v = json!({"five_hour": {"pct": 42.5, "reset": 5000},
                       "seven_day": {"pct": "x", "reset": 9000}, "updated": 4000, "extra": 1});
        assert_eq!(
            parse_limits(&v),
            Some(json!({"five_hour": {"pct": 42.5, "reset": 5000}, "updated": 4000}))
        );
        assert_eq!(parse_limits(&json!({})), None);
        assert_eq!(parse_limits(&json!({"error": "not found"})), None);
    }

    #[test]
    fn limits_are_moved_to_this_clock() {
        use crate::collectors::ai::claude_limits;
        const NOW: i64 = 1_795_435_200;
        // This PC read its own limits a minute ago.
        let local = json!({"five_hour": {"pct": 10.0, "reset": NOW + 3600}, "updated": NOW - 60});
        let server = |server_now: i64, age: i64| {
            let skew = clock_skew(&json!({"now": server_now as f64}), NOW as f64).unwrap();
            let raw = json!({"five_hour": {"pct": 77.0, "reset": NOW + 7200}, "updated": server_now - age});
            limits_to_this_clock(parse_limits(&raw).unwrap(), skew)
        };
        // Server clock an hour behind, reading 10 s old: newer, it wins.
        let r = server(NOW - 3600, 10);
        assert_eq!(r["updated"], NOW - 10);
        assert_eq!(r["five_hour"]["reset"], NOW + 7200); // resets are not moved
        assert_eq!(claude_limits(None, NOW * 1000, Some(&local), Some(&r))["five_hour"]["pct"], 77.0);
        // Server clock an hour ahead, reading 10 min old: older, this PC's stays.
        let r = server(NOW + 3600, 600);
        assert_eq!(r["updated"], NOW - 600);
        assert_eq!(claude_limits(None, NOW * 1000, Some(&local), Some(&r))["five_hour"]["pct"], 10.0);
        // Unknown `updated` stays unknown.
        let r = limits_to_this_clock(json!({"five_hour": {"pct": 1.0, "reset": 1}, "updated": 0}), 99.0);
        assert_eq!(r["updated"], 0);
    }

    #[test]
    fn too_many_sessions_are_cut() {
        let many: serde_json::Map<String, Value> = (0..100)
            .map(|i| (format!("s{i}"), json!({"state": "working", "updated": 1.0})))
            .collect();
        let (_, s) = parse_sessions(&json!({"now": 1.0, "sessions": many}), 1.0).unwrap();
        assert_eq!(s.len(), MAX_SESSIONS);
    }

    #[test]
    fn usage_hours_and_last_activity() {
        let v = json!({"rev": 4, "last_active": 7300, "hours": [
            [7200, "Opus", 500, 50, 3], [3600, "Sonnet", 10, 1, 1], [3600, "Opus", -5, 0, 1]
        ]});
        let (rev, u) = parse_usage(&v).unwrap();
        let u = u.unwrap();
        assert_eq!(rev, 4);
        assert_eq!(u.len(), 3);
        assert_eq!((u[0].ts, u[0].model.as_str(), u[0].n), (3_600_000, "Sonnet", 1));
        assert_eq!((u[1].ts, u[1].total, u[1].output, u[1].n), (7_200_000, 500, 50, 3));
        assert_eq!((u[2].ts, u[2].total, u[2].n), (7_300_000, 0, 0));
        assert_eq!(parse_usage(&json!({"rev": 4, "unchanged": true})).unwrap(), (4, None));
        assert!(parse_usage(&json!({"hours": []})).is_err());
    }
}
