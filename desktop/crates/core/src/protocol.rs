//! Board protocol: the hello handshake and the messages the board sends back
//! (firmware/main/hub_server.c and the ui_*.c senders).

use serde_json::{json, Value};

/// The first message of every connection.
pub fn hello(token: &str) -> Value {
    json!({"type": "hello", "token": token})
}

/// Magic of the binary voice frame the board sends: "VOC1" + s16le 16 kHz mono PCM.
pub const VOICE_MAGIC: &[u8; 4] = b"VOC1";
/// Longest recording accepted (10 s of 16 kHz s16le).
pub const VOICE_MAX_PCM: usize = 320_000;

/// Parse a binary frame from the board: `Voice` when it is a valid VOC1 frame.
pub fn parse_voice(frame: &[u8]) -> Option<Incoming> {
    let pcm = frame.strip_prefix(VOICE_MAGIC.as_slice())?;
    let pcm = &pcm[..pcm.len() & !1];
    if pcm.is_empty() || pcm.len() > VOICE_MAX_PCM {
        return None;
    }
    Some(Incoming::Voice(std::sync::Arc::new(pcm.to_vec())))
}

/// Largest voice_context message accepted.
const MAX_VOICE_CONTEXT: usize = 4096;

/// A message from the board, parsed. Anything unknown or malformed is `Other`.
#[derive(Debug, Clone, PartialEq)]
pub enum Incoming {
    /// Reply to hello. `version` is the firmware version.
    HelloOk {
        version: String,
    },
    /// A pressed alert button (ui_alert.c).
    AlertAction {
        id: String,
        action: String,
    },
    /// A media control (ui.c): cmd "toggle", "next", "prev", "seek", ...
    Media {
        cmd: String,
        value: i64,
    },
    /// Launch a Steam game from the board (ui_games.c).
    SteamLaunch {
        appid: u64,
    },
    /// Run a speed test (ui_net.c).
    Speedtest,
    /// A shortcut tile pressed (ui_shortcuts.c).
    Shortcut {
        id: i64,
    },
    /// A recorded utterance: a VOC1 frame with the magic stripped (s16le 16 kHz mono PCM).
    Voice(std::sync::Arc<Vec<u8>>),
    /// What the board knows (time, city, weather) for the next spoken question: the whole
    /// `voice_context` object.
    VoiceContext(Value),
    /// The board's "Computer" wake word: its state, sent when the user flips it on the board
    /// and once after connect. `available` false: the board can't do it now (the switch stays off).
    /// `reason` (only with available false): why, as the board words it.
    Wake {
        on: bool,
        available: bool,
        reason: Option<String>,
    },
    /// Board log lines. `lines[0]` has sequence number `from`; `next` is the sequence number
    /// the board gives the next line (it restarts at 0 after a reboot); `dropped` counts lines
    /// the board lost before `from`. `boot` is a random id per board boot (None: older firmware).
    Log {
        from: u64,
        next: u64,
        dropped: u64,
        boot: Option<u64>,
        lines: Vec<String>,
    },
    Other(Value),
}

/// The wake word switch, app -> board (sent on change and after every connect).
pub fn wake_message(on: bool) -> Value {
    json!({"type": "wake", "on": on})
}

impl Incoming {
    /// Parse a board message. Unknown types, and known types with missing or wrong-typed
    /// fields, come back as `Other` with the original value.
    pub fn from_value(v: Value) -> Self {
        match parse(&v) {
            Some(m) => m,
            None => Self::Other(v),
        }
    }
}

fn parse(v: &Value) -> Option<Incoming> {
    Some(match v.get("type")?.as_str()? {
        "hello_ok" => Incoming::HelloOk {
            version: text(v, "version").unwrap_or_else(|| "?".into()),
        },
        "alert_action" => Incoming::AlertAction {
            id: text(v, "id")?,
            action: text(v, "action")?,
        },
        "media" => Incoming::Media {
            cmd: text(v, "cmd")?,
            value: v.get("value")?.as_i64()?,
        },
        "steam_launch" => Incoming::SteamLaunch {
            appid: v.get("appid")?.as_u64()?,
        },
        "speedtest" => Incoming::Speedtest,
        "shortcut" => Incoming::Shortcut {
            id: v.get("id")?.as_i64()?,
        },
        "voice_context" => {
            if !v.is_object() || v.to_string().len() > MAX_VOICE_CONTEXT {
                return None;
            }
            Incoming::VoiceContext(v.clone())
        }
        "wake" => Incoming::Wake {
            on: v.get("on")?.as_bool()?,
            // Missing = not available (the switch stays disabled).
            available: v.get("available").and_then(Value::as_bool).unwrap_or(false),
            reason: text(v, "reason"),
        },
        "log" => {
            let lines = v
                .get("lines")?
                .as_array()?
                .iter()
                .map(|l| l.as_str().map(str::to_string))
                .collect::<Option<Vec<_>>>()?;
            Incoming::Log {
                from: v.get("from")?.as_u64()?,
                next: v.get("next")?.as_u64()?,
                dropped: v.get("dropped").and_then(Value::as_u64).unwrap_or(0),
                boot: v.get("boot").and_then(Value::as_u64),
                lines,
            }
        }
        _ => return None,
    })
}

fn text(v: &Value, key: &str) -> Option<String> {
    v.get(key)?.as_str().map(str::to_string)
}

#[cfg(test)]
mod tests {
    use super::*;

    fn voc(pcm: &[u8]) -> Vec<u8> {
        let mut f = VOICE_MAGIC.to_vec();
        f.extend_from_slice(pcm);
        f
    }

    #[test]
    fn wake_message_both_ways() {
        assert_eq!(wake_message(true), json!({"type": "wake", "on": true}));
        assert_eq!(wake_message(false), json!({"type": "wake", "on": false}));
        assert_eq!(
            Incoming::from_value(json!({"type": "wake", "on": false, "available": true})),
            Incoming::Wake { on: false, available: true, reason: None }
        );
        // Missing "available": not available.
        assert_eq!(
            Incoming::from_value(json!({"type": "wake", "on": true})),
            Incoming::Wake { on: true, available: false, reason: None }
        );
        // The reason comes with available false.
        assert_eq!(
            Incoming::from_value(json!({"type": "wake", "on": false, "available": false, "reason": "mic init esp_err 0x103"})),
            Incoming::Wake { on: false, available: false, reason: Some("mic init esp_err 0x103".into()) }
        );
        // Wrong or missing field: not a wake message.
        let bad = json!({"type": "wake", "on": "yes"});
        assert_eq!(Incoming::from_value(bad.clone()), Incoming::Other(bad));
    }

    #[test]
    fn log_batch() {
        assert_eq!(
            parse_str(r#"{"type":"log","from":12,"next":14,"lines":["a","b"]}"#),
            Incoming::Log { from: 12, next: 14, dropped: 0, boot: None, lines: vec!["a".into(), "b".into()] }
        );
        assert_eq!(
            parse_str(r#"{"type":"log","from":0,"next":0,"dropped":3,"lines":[]}"#),
            Incoming::Log { from: 0, next: 0, dropped: 3, boot: None, lines: vec![] }
        );
        assert_eq!(
            parse_str(r#"{"type":"log","boot":4242,"from":0,"next":1,"lines":["a"]}"#),
            Incoming::Log { from: 0, next: 1, dropped: 0, boot: Some(4242), lines: vec!["a".into()] }
        );
        // A non-string line or a missing sequence number: not a log message.
        assert!(matches!(
            parse_str(r#"{"type":"log","from":1,"next":2,"lines":["a",5]}"#),
            Incoming::Other(_)
        ));
        assert!(matches!(
            parse_str(r#"{"type":"log","next":2,"lines":[]}"#),
            Incoming::Other(_)
        ));
    }

    #[test]
    fn voice_frame_ok() {
        let got = parse_voice(&voc(&[1, 2, 3, 4]));
        assert_eq!(got, Some(Incoming::Voice(std::sync::Arc::new(vec![1, 2, 3, 4]))));
    }

    #[test]
    fn voice_frame_rejects_bad_input() {
        assert_eq!(parse_voice(b"ART1\x01\x02"), None);
        assert_eq!(parse_voice(b"VOC1"), None);
        assert_eq!(parse_voice(b"VO"), None);
        assert_eq!(parse_voice(&voc(&vec![0; VOICE_MAX_PCM + 2])), None);
        assert!(parse_voice(&voc(&vec![0; VOICE_MAX_PCM])).is_some());
    }

    #[test]
    fn voice_frame_drops_odd_byte() {
        let got = parse_voice(&voc(&[1, 2, 3]));
        assert_eq!(got, Some(Incoming::Voice(std::sync::Arc::new(vec![1, 2]))));
        assert_eq!(parse_voice(&voc(&[9])), None);
    }

    fn parse_str(s: &str) -> Incoming {
        Incoming::from_value(serde_json::from_str(s).unwrap())
    }

    #[test]
    fn hello_shape() {
        assert_eq!(hello("secret"), json!({"type": "hello", "token": "secret"}));
    }

    #[test]
    fn hello_ok_with_and_without_version() {
        assert_eq!(
            parse_str(r#"{"type":"hello_ok","version":"0.1.0"}"#),
            Incoming::HelloOk {
                version: "0.1.0".into()
            }
        );
        assert_eq!(
            parse_str(r#"{"type":"hello_ok"}"#),
            Incoming::HelloOk {
                version: "?".into()
            }
        );
    }

    #[test]
    fn alert_action() {
        assert_eq!(
            parse_str(r#"{"type":"alert_action","id":"perm-7","action":"allow"}"#),
            Incoming::AlertAction {
                id: "perm-7".into(),
                action: "allow".into()
            }
        );
    }

    #[test]
    fn media_command() {
        assert_eq!(
            parse_str(r#"{"type":"media","cmd":"seek","value":30}"#),
            Incoming::Media {
                cmd: "seek".into(),
                value: 30
            }
        );
        assert_eq!(
            parse_str(r#"{"type":"media","cmd":"toggle","value":0}"#),
            Incoming::Media {
                cmd: "toggle".into(),
                value: 0
            }
        );
    }

    #[test]
    fn steam_launch() {
        assert_eq!(
            parse_str(r#"{"type":"steam_launch","appid":570}"#),
            Incoming::SteamLaunch { appid: 570 }
        );
    }

    #[test]
    fn speedtest() {
        assert_eq!(parse_str(r#"{"type":"speedtest"}"#), Incoming::Speedtest);
    }

    #[test]
    fn shortcut() {
        assert_eq!(
            parse_str(r#"{"type":"shortcut","id":3}"#),
            Incoming::Shortcut { id: 3 }
        );
    }

    #[test]
    fn voice_context_object_ok_and_limits() {
        assert_eq!(
            parse_str(r#"{"type":"voice_context","city":"Wien","h":14}"#),
            Incoming::VoiceContext(json!({"type":"voice_context","city":"Wien","h":14}))
        );
        let big = json!({"type": "voice_context", "x": "a".repeat(MAX_VOICE_CONTEXT)});
        assert!(matches!(Incoming::from_value(big), Incoming::Other(_)));
        let mut v = json!({"type": "voice_context"});
        let pad = MAX_VOICE_CONTEXT - v.to_string().len() - r#","x":"""#.len();
        v["x"] = json!("a".repeat(pad));
        assert_eq!(v.to_string().len(), MAX_VOICE_CONTEXT);
        assert!(matches!(Incoming::from_value(v), Incoming::VoiceContext(_)));
    }

    #[test]
    fn unknown_and_malformed_are_other() {
        let unknown = json!({"type": "stats", "cpu": 12});
        assert_eq!(
            Incoming::from_value(unknown.clone()),
            Incoming::Other(unknown)
        );
        // Known type, missing field.
        assert!(matches!(
            parse_str(r#"{"type":"steam_launch"}"#),
            Incoming::Other(_)
        ));
        // Known type, wrong field type.
        assert!(matches!(
            parse_str(r#"{"type":"shortcut","id":"x"}"#),
            Incoming::Other(_)
        ));
        assert!(matches!(
            parse_str(r#"{"type":"media","cmd":"seek","value":"30"}"#),
            Incoming::Other(_)
        ));
        // No type at all.
        assert!(matches!(parse_str(r#"{"id":1}"#), Incoming::Other(_)));
    }
}
