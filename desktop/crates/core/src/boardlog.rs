//! Board log: the firmware's log lines (protocol `log` messages) kept in `<app data>/board.log`
//! (rotated to board.log.1 at 2 MB), the newest lines in memory for Settings > Board, and a
//! copy of each batch to the voice service (POST /v1/boardlog).
//!
//! Sequence numbers: the board numbers its lines and resends its backlog after every connect.
//! A line already taken is skipped. A new board boot (its `boot` id changed) starts the numbers
//! over: the restart is marked and the batch is taken from its first line. Older firmware sends
//! no boot id; there a `next` below the last one taken means a restart.
//!
//! File writes run on one background thread, so no caller waits for the disk. Forwarding runs
//! on one task with a bounded queue (oldest batch dropped when full), so batches go in order.

use std::collections::VecDeque;
use std::fs::{self, OpenOptions};
use std::io::{self, Write};
use std::path::{Path, PathBuf};
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::{mpsc, Arc, Mutex, OnceLock};
use std::time::Duration;

use anyhow::{anyhow, bail, Context, Result};
use serde_json::json;
use tokio::sync::Notify;

use crate::collectors::{remote, shortcuts};

pub const FILE: &str = "board.log";
const ROTATED: &str = "board.log.1";
/// The file is moved to board.log.1 before a line would pass this size.
pub const MAX_FILE: u64 = 2 * 1024 * 1024;
/// Lines kept in memory for the Settings view.
const MEMORY_LINES: usize = 500;
/// Longer lines are cut (characters).
const MAX_LINE: usize = 1024;
/// Batches waiting to be forwarded; the oldest is dropped when full.
const QUEUE_MAX: usize = 32;
const FORWARD_TIMEOUT: Duration = Duration::from_secs(5);
pub const RESTART_MARKER: &str = "--- board restarted ---";

/// Work for the file writer thread.
enum Job {
    Write(Vec<String>),
    /// Answered once every earlier job is on disk.
    Sync(mpsc::SyncSender<()>),
}

pub struct BoardLog {
    dir: PathBuf,
    /// Boot id of the last message taken (None: none yet, or older firmware).
    boot: Option<u64>,
    /// Sequence number after the last line taken (None: no line taken yet).
    next_seq: Option<u64>,
    memory: VecDeque<String>,
    writer: mpsc::Sender<Job>,
}

/// The lines a `log` message added: `from` is the sequence number of the first board line.
#[derive(Debug, Clone, PartialEq)]
pub struct Fresh {
    pub from: u64,
    pub lines: Vec<String>,
}

impl BoardLog {
    /// Opens the log in `dir` (created if missing) and loads the newest lines of its file.
    pub fn open(dir: &Path) -> io::Result<Self> {
        Self::open_with(dir, MAX_FILE)
    }

    fn open_with(dir: &Path, max_bytes: u64) -> io::Result<Self> {
        fs::create_dir_all(dir)?;
        // Unreadable (or not UTF-8) file: start with an empty memory.
        let text = fs::read_to_string(dir.join(FILE)).unwrap_or_default();
        let lines: Vec<&str> = text.lines().collect();
        let memory = lines[lines.len().saturating_sub(MEMORY_LINES)..]
            .iter()
            .map(|l| (*l).to_string())
            .collect();
        let (writer, jobs) = mpsc::channel::<Job>();
        let writer_dir = dir.to_path_buf();
        std::thread::Builder::new()
            .name("board-log".into())
            .spawn(move || {
                for job in jobs {
                    match job {
                        Job::Write(lines) => {
                            if let Err(e) = append_lines(&writer_dir, max_bytes, &lines) {
                                warn_once(&WRITE_WARNED, "board log write failed", &e.to_string());
                            }
                        }
                        Job::Sync(ack) => {
                            let _ = ack.send(());
                        }
                    }
                }
            })?;
        Ok(Self {
            dir: dir.to_path_buf(),
            boot: None,
            next_seq: None,
            memory,
            writer,
        })
    }

    pub fn path(&self) -> PathBuf {
        self.dir.join(FILE)
    }

    /// The newest `n` lines, oldest first.
    pub fn tail(&self, n: usize) -> Vec<String> {
        let skip = self.memory.len().saturating_sub(n);
        self.memory.iter().skip(skip).cloned().collect()
    }

    /// Opens the folder with the log file in the file manager.
    pub fn open_folder(&self) {
        shortcuts::open_target(&self.dir.to_string_lossy());
    }

    /// Waits until every line taken so far is in the file.
    pub fn flush(&self) {
        let (ack, done) = mpsc::sync_channel(0);
        if self.writer.send(Job::Sync(ack)).is_ok() {
            let _ = done.recv();
        }
    }

    /// Takes one `log` message. Lines already taken are skipped, a restart is marked, and the
    /// rest are kept in memory and queued for the file. Returns what was added (None: nothing).
    /// Never touches the disk.
    pub fn accept(
        &mut self,
        boot: Option<u64>,
        from: u64,
        next: u64,
        dropped: u64,
        lines: &[String],
    ) -> Option<Fresh> {
        let restart = match (boot, self.boot) {
            (Some(now), Some(before)) => now != before,
            _ => matches!(self.next_seq, Some(last) if next < last),
        };
        let mut out: Vec<String> = Vec::new();
        let mut skip = 0usize;
        if restart {
            out.push(RESTART_MARKER.to_string());
        } else if let Some(last) = self.next_seq {
            // Lines before `last` were taken already (the board resends its backlog).
            skip = last.saturating_sub(from).min(lines.len() as u64) as usize;
        }
        if dropped > 0 && skip == 0 {
            out.push(format!("--- {dropped} lines lost on the board ---"));
        }
        let start = from + skip as u64;
        out.extend(lines[skip..].iter().map(|l| clean(l)));
        self.next_seq = Some(from + lines.len() as u64);
        if boot.is_some() {
            self.boot = boot;
        }

        // Markers are written and forwarded with the lines (`from` is the first board line).
        if out.is_empty() {
            return None;
        }
        for line in &out {
            if self.memory.len() == MEMORY_LINES {
                self.memory.pop_front();
            }
            self.memory.push_back(line.clone());
        }
        let _ = self.writer.send(Job::Write(out.clone()));
        Some(Fresh { from: start, lines: out })
    }
}

/// Appends lines to dir/board.log. Before a line would pass max_bytes the file moves to
/// board.log.1 (checked per line, so a batch can span the rotation).
fn append_lines(dir: &Path, max_bytes: u64, lines: &[String]) -> io::Result<()> {
    let path = dir.join(FILE);
    for line in lines {
        let mut bytes = line.as_bytes().to_vec();
        bytes.push(b'\n');
        let size = fs::metadata(&path).map(|m| m.len()).unwrap_or(0);
        if size > 0 && size + bytes.len() as u64 > max_bytes {
            fs::rename(&path, dir.join(ROTATED))?;
        }
        let mut f = OpenOptions::new().create(true).append(true).open(&path)?;
        f.write_all(&bytes)?;
    }
    Ok(())
}

/// Control characters become spaces (a line stays one line), and the line is cut at MAX_LINE.
fn clean(line: &str) -> String {
    line.chars()
        .map(|c| if c.is_control() { ' ' } else { c })
        .take(MAX_LINE)
        .collect()
}

/// Logs a problem the first time its flag sees it, then stays quiet until the process restarts.
fn warn_once(flag: &AtomicBool, what: &str, detail: &str) {
    if !flag.swap(true, Ordering::Relaxed) {
        log::warn!("{what}: {detail}");
    }
}

static WRITE_WARNED: AtomicBool = AtomicBool::new(false);
static QUEUE_WARNED: AtomicBool = AtomicBool::new(false);
static FORWARD_WARNED: AtomicBool = AtomicBool::new(false);

/// One batch waiting for the voice service.
struct Batch {
    url: String,
    fresh: Fresh,
}

struct Shared {
    queue: Mutex<VecDeque<Batch>>,
    wake: Notify,
}

static FORWARDER: OnceLock<Arc<Shared>> = OnceLock::new();

/// Queues one batch for the voice service at `voice_url`. Nothing is queued without an address.
/// The single forwarder task sends batches in order, in the background (it starts on first use,
/// so call this from a tokio runtime). A full queue drops its oldest batch.
pub fn forward(voice_url: &str, fresh: Fresh) {
    let url = voice_url.trim().trim_end_matches('/').to_string();
    if url.is_empty() || fresh.lines.is_empty() {
        return;
    }
    let shared = FORWARDER.get_or_init(|| {
        let shared = Arc::new(Shared {
            queue: Mutex::new(VecDeque::new()),
            wake: Notify::new(),
        });
        tokio::spawn(run_forwarder(shared.clone()));
        shared
    });
    {
        let mut queue = shared.queue.lock().unwrap();
        if push_bounded(&mut queue, Batch { url, fresh }, QUEUE_MAX) {
            warn_once(&QUEUE_WARNED, "board log forwarding is behind", "the oldest batch was dropped");
        }
    }
    shared.wake.notify_one();
}

/// Pushes `item`; when the queue already holds `cap` items the oldest is dropped first.
/// Returns true when an item was dropped.
fn push_bounded<T>(queue: &mut VecDeque<T>, item: T, cap: usize) -> bool {
    let dropped = queue.len() >= cap;
    if dropped {
        queue.pop_front();
    }
    queue.push_back(item);
    dropped
}

async fn run_forwarder(shared: Arc<Shared>) {
    loop {
        let next = shared.queue.lock().unwrap().pop_front();
        match next {
            Some(batch) => {
                let result = match tokio::task::spawn_blocking(remote::token).await {
                    Ok(Ok(token)) => post(&batch.url, &token, batch.fresh.from, &batch.fresh.lines).await,
                    Ok(Err(e)) => Err(e),
                    Err(e) => Err(anyhow!("token lookup failed: {e}")),
                };
                if let Err(e) = result {
                    warn_once(&FORWARD_WARNED, "board log not forwarded to the voice service", &format!("{e:#}"));
                }
            }
            None => shared.wake.notified().await,
        }
    }
}

/// POST /v1/boardlog with the same bearer token as /v1/answer.
pub async fn post(base: &str, token: &str, from: u64, lines: &[String]) -> Result<()> {
    let client = reqwest::Client::builder()
        .timeout(FORWARD_TIMEOUT)
        .user_agent("deskhub")
        .build()
        .context("http client")?;
    let body = serde_json::to_vec(&json!({"lines": lines, "from": from}))?;
    let resp = client
        .post(format!("{base}/v1/boardlog"))
        .bearer_auth(token)
        .header("content-type", "application/json")
        .body(body)
        .send()
        .await
        .map_err(|e| anyhow!("the voice service is unreachable: {}", e.without_url()))?;
    let status = resp.status().as_u16();
    if !(200..300).contains(&status) {
        bail!("the voice service answered {status} to the board log");
    }
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;
    use tokio::io::{AsyncReadExt, AsyncWriteExt};
    use tokio::net::TcpListener;

    fn temp_dir(name: &str) -> PathBuf {
        let nanos = std::time::SystemTime::now()
            .duration_since(std::time::UNIX_EPOCH)
            .unwrap()
            .as_nanos();
        let dir = std::env::temp_dir().join(format!("deskhub-boardlog-{name}-{nanos}"));
        fs::create_dir_all(&dir).unwrap();
        dir
    }

    fn strs(v: &[&str]) -> Vec<String> {
        v.iter().map(|s| s.to_string()).collect()
    }

    fn file_lines(log: &BoardLog) -> Vec<String> {
        log.flush();
        fs::read_to_string(log.path()).unwrap().lines().map(str::to_string).collect()
    }

    fn numbered(from: u64, to: u64) -> Vec<String> {
        (from..to).map(|i| format!("line {i}")).collect()
    }

    #[test]
    fn appends_lines_and_keeps_them_in_memory() {
        let dir = temp_dir("append");
        let mut log = BoardLog::open(&dir).unwrap();
        let fresh = log.accept(None, 0, 2, 0, &strs(&["boot", "wifi up"]));
        assert_eq!(fresh, Some(Fresh { from: 0, lines: strs(&["boot", "wifi up"]) }));
        assert_eq!(file_lines(&log), strs(&["boot", "wifi up"]));
        assert_eq!(log.tail(1), strs(&["wifi up"]));
        // A new view of the folder loads the same lines back.
        let again = BoardLog::open(&dir).unwrap();
        assert_eq!(again.tail(200), strs(&["boot", "wifi up"]));
        let _ = fs::remove_dir_all(dir);
    }

    #[test]
    fn accept_does_not_touch_the_file_until_flushed_in_order() {
        let dir = temp_dir("async");
        let mut log = BoardLog::open(&dir).unwrap();
        for i in 0..50u64 {
            log.accept(None, i, i + 1, 0, &strs(&["x"]));
        }
        log.flush();
        assert_eq!(file_lines(&log).len(), 50);
        let _ = fs::remove_dir_all(dir);
    }

    #[test]
    fn resent_backlog_is_skipped_and_overlap_trimmed() {
        let dir = temp_dir("dedupe");
        let mut log = BoardLog::open(&dir).unwrap();
        log.accept(Some(1), 0, 3, 0, &strs(&["a", "b", "c"]));
        // The board resends the same backlog after a reconnect (same boot): nothing new.
        assert_eq!(log.accept(Some(1), 0, 3, 0, &strs(&["a", "b", "c"])), None);
        // Overlap: lines 2 and 3 are old, 4 is new.
        let fresh = log.accept(Some(1), 2, 5, 0, &strs(&["c", "d", "e"]));
        assert_eq!(fresh, Some(Fresh { from: 3, lines: strs(&["d", "e"]) }));
        assert_eq!(file_lines(&log), strs(&["a", "b", "c", "d", "e"]));
        let _ = fs::remove_dir_all(dir);
    }

    #[test]
    fn new_boot_keeps_its_backlog_from_zero() {
        // The reported case: the old boot reached line 40; the new boot resends from 0 to 60.
        // Its lines 0..59 are all new (the boot id changed), so none may be skipped.
        let dir = temp_dir("boot");
        let mut log = BoardLog::open(&dir).unwrap();
        log.accept(Some(1), 0, 40, 0, &numbered(0, 40));
        let fresh = log.accept(Some(2), 0, 60, 0, &numbered(0, 60)).unwrap();
        assert_eq!(fresh.from, 0);
        assert_eq!(fresh.lines[0], RESTART_MARKER);
        assert_eq!(fresh.lines[1..], numbered(0, 60)[..]);
        // A second message of the same boot continues where the first ended.
        assert_eq!(log.accept(Some(2), 60, 62, 0, &numbered(60, 62)).unwrap().lines, numbered(60, 62));
        let file = file_lines(&log);
        assert_eq!(file.iter().filter(|l| *l == RESTART_MARKER).count(), 1);
        assert_eq!(file.len(), 40 + 1 + 60 + 2);
        let _ = fs::remove_dir_all(dir);
    }

    #[test]
    fn old_firmware_without_boot_id_uses_the_seq_rule() {
        let dir = temp_dir("oldboot");
        let mut log = BoardLog::open(&dir).unwrap();
        log.accept(None, 0, 5, 0, &numbered(0, 5));
        // Seq went back below the last one taken: a reboot.
        let fresh = log.accept(None, 0, 2, 0, &strs(&["n0", "n1"])).unwrap();
        assert_eq!(fresh, Fresh { from: 0, lines: strs(&[RESTART_MARKER, "n0", "n1"]) });
        // Seq above the last one taken: the same board, a backlog overlap.
        assert_eq!(log.accept(None, 0, 3, 0, &strs(&["n0", "n1", "n2"])), Some(Fresh { from: 2, lines: strs(&["n2"]) }));
        let _ = fs::remove_dir_all(dir);
    }

    #[test]
    fn lost_lines_are_marked_and_control_characters_cleaned() {
        let dir = temp_dir("clean");
        let mut log = BoardLog::open(&dir).unwrap();
        let fresh = log.accept(None, 7, 8, 7, &strs(&["tab\there\r\nnext"])).unwrap();
        assert_eq!(fresh.from, 7);
        assert_eq!(fresh.lines, strs(&["--- 7 lines lost on the board ---", "tab here  next"]));
        let long = "x".repeat(MAX_LINE + 50);
        let fresh = log.accept(None, 8, 9, 0, &[long]).unwrap();
        assert_eq!(fresh.lines[0].chars().count(), MAX_LINE);
        let _ = fs::remove_dir_all(dir);
    }

    #[test]
    fn rotates_at_the_size_limit() {
        let dir = temp_dir("rotate");
        let mut log = BoardLog::open_with(&dir, 64).unwrap();
        let line = "y".repeat(30);
        log.accept(None, 0, 3, 0, &strs(&[&line, &line, &line]));
        // Two lines fit in 64 bytes (31 + 31); the third moves them to board.log.1.
        log.flush();
        let rotated = fs::read_to_string(dir.join(ROTATED)).unwrap();
        assert_eq!(rotated.lines().count(), 2);
        assert_eq!(file_lines(&log), vec![line.clone()]);
        let _ = fs::remove_dir_all(dir);
    }

    #[test]
    fn forward_queue_drops_oldest_and_keeps_order() {
        let mut q = VecDeque::new();
        let dropped: Vec<bool> = (0..40).map(|i| push_bounded(&mut q, i, QUEUE_MAX)).collect();
        assert_eq!(dropped.iter().filter(|d| **d).count(), 40 - QUEUE_MAX);
        assert_eq!(q.iter().copied().collect::<Vec<_>>(), (8..40).collect::<Vec<_>>());
    }

    #[tokio::test]
    async fn forward_request_shape() {
        let listener = TcpListener::bind("127.0.0.1:0").await.unwrap();
        let port = listener.local_addr().unwrap().port();
        let server = tokio::spawn(async move {
            let (mut sock, _) = listener.accept().await.unwrap();
            let mut buf = Vec::new();
            loop {
                let mut chunk = [0u8; 1024];
                let n = sock.read(&mut chunk).await.unwrap();
                buf.extend_from_slice(&chunk[..n]);
                let text = String::from_utf8_lossy(&buf).to_string();
                if let Some(head_end) = text.find("\r\n\r\n") {
                    let len: usize = text[..head_end]
                        .lines()
                        .find_map(|l| l.strip_prefix("content-length: ").or(l.strip_prefix("Content-Length: ")))
                        .and_then(|v| v.trim().parse().ok())
                        .unwrap_or(0);
                    if buf.len() >= head_end + 4 + len {
                        break;
                    }
                }
            }
            sock.write_all(b"HTTP/1.1 204 No Content\r\ncontent-length: 0\r\n\r\n").await.unwrap();
            String::from_utf8_lossy(&buf).to_string()
        });

        let base = format!("http://127.0.0.1:{port}");
        post(&base, "tok123", 40, &strs(&["one", "two"])).await.unwrap();
        let req = server.await.unwrap();
        assert!(req.starts_with("POST /v1/boardlog HTTP/1.1"), "{req}");
        assert!(req.to_lowercase().contains("authorization: bearer tok123"), "{req}");
        let body = req.split("\r\n\r\n").nth(1).unwrap_or_default();
        let got: serde_json::Value = serde_json::from_str(body).unwrap();
        assert_eq!(got, json!({"from": 40, "lines": ["one", "two"]}));
    }

    #[tokio::test]
    async fn forward_error_is_returned_not_panicked() {
        // Nothing listens on this port: the batch fails and the caller drops it.
        let listener = TcpListener::bind("127.0.0.1:0").await.unwrap();
        let port = listener.local_addr().unwrap().port();
        drop(listener);
        let err = post(&format!("http://127.0.0.1:{port}"), "t", 0, &strs(&["x"])).await;
        assert!(err.is_err());
    }
}
