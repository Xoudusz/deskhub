//! Settings > Board > Board log: the board's log lines (protocol `log`) written to
//! `<app data>/board.log` by deskhub_core::boardlog, shown and copied from the settings window.

use std::sync::Mutex;

use deskhub_core::boardlog::{self, BoardLog};
use deskhub_core::protocol::Incoming;
use tauri::{AppHandle, Manager, State};

/// The board log, open for the whole session. None when its folder could not be made.
#[derive(Default)]
pub struct BoardLogState(pub Mutex<Option<BoardLog>>);

impl BoardLogState {
    /// Opens the log in `dir`. A failure is logged; the board log is then off.
    pub fn open(dir: &std::path::Path) -> Self {
        match BoardLog::open(dir) {
            Ok(log) => Self(Mutex::new(Some(log))),
            Err(e) => {
                log::warn!("board log not opened: {e}");
                Self::default()
            }
        }
    }
}

/// Takes one board message: a `log` batch is stored (duplicates skipped) and queued for the
/// voice service; any other message is ignored. Only memory and a channel are touched here;
/// the file is written by the log's own thread.
pub fn on_incoming(app: &AppHandle, msg: &Incoming) {
    let Incoming::Log { from, next, dropped, boot, lines } = msg else {
        return;
    };
    let fresh = {
        let state = app.state::<BoardLogState>();
        let mut guard = state.0.lock().unwrap();
        let Some(log) = guard.as_mut() else {
            return;
        };
        log.accept(*boot, *from, *next, *dropped, lines)
    };
    if let Some(fresh) = fresh {
        let voice_url = app.state::<crate::App>().settings.lock().unwrap().ai.voice_url.clone();
        boardlog::forward(&voice_url, fresh);
    }
}

/// The newest `limit` lines (at most 500), oldest first.
#[tauri::command]
pub fn board_log_tail(state: State<BoardLogState>, limit: usize) -> Vec<String> {
    let guard = state.0.lock().unwrap();
    guard.as_ref().map_or_else(Vec::new, |log| log.tail(limit.min(500)))
}

/// Opens the folder with board.log in the file manager.
#[tauri::command]
pub fn board_log_open_dir(state: State<BoardLogState>) -> Result<(), String> {
    let guard = state.0.lock().unwrap();
    let log = guard.as_ref().ok_or("The board log folder is not available")?;
    log.open_folder();
    Ok(())
}
