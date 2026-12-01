# deskhub voice service

Small HTTP service that turns a short German or English recording into text (faster-whisper, CPU, `small` model). The PC app POSTs raw PCM and shows the text on the board.

LAN only, plain HTTP, same trust level as the deskhub relay. Do not expose it to the internet. Requests need the relay token as a Bearer token.

## Install (Ubuntu 24.04)

```sh
useradd --system --no-create-home --shell /usr/sbin/nologin deskhub-voice
mkdir -p /opt/deskhub-voice/models
chown deskhub-voice: /opt/deskhub-voice/models
python3 -m venv /opt/deskhub-voice/venv
/opt/deskhub-voice/venv/bin/pip install -r requirements.txt
cp deskhub_voice.py /opt/deskhub-voice/
cp deskhub-voice.service /etc/systemd/system/
# the env file holds DESKHUB_RELAY_TOKEN (>= 16 chars); the service user must read it
chgrp deskhub-voice /etc/deskhub-relay.env && chmod 640 /etc/deskhub-relay.env
systemctl daemon-reload
systemctl enable --now deskhub-voice
```

First start downloads the `small` model (~480 MB) into `/opt/deskhub-voice/models`; the port opens once the model is loaded.

Before recognition the service drops the first 50 ms (mic power-up pop) and peak-normalizes the clip to -1 dBFS (99.9th percentile, gain capped at 20x); saved debug audio stays the original.

## Test

```sh
curl -s -X POST http://SERVER:8792/v1/transcribe \
  -H "Authorization: Bearer $TOKEN" \
  --data-binary @recording.pcm
```

## API

- `POST /v1/transcribe`: body is raw signed 16-bit little-endian PCM, 16 kHz, mono. Max 400 000 bytes (~12 s). Header `Authorization: Bearer <token>`.
  - `200 {"text": "...", "language": "en"}` (empty text for recordings under 3200 bytes or silence)
  - `401 {"error":"unauthorized"}`, `411`/`400` bad Content-Length, `413` too large
  - `503 {"error":"busy"}` while another transcription runs
  - `500 {"error":"transcription failed"}`
- `GET /v1/health`: `{"ok": true}`, no auth.

Audio and text are never logged.

Privacy: debug recordings are off by default. When `DESKHUB_VOICE_DEBUG_DIR` is set, the service stores the audio and the transcribed text on the server only, and deletes them after 24 h. Startup logs a line when this is on.

## Environment

| Variable | Default | Meaning |
|---|---|---|
| `DESKHUB_RELAY_TOKEN` | from env file | Bearer token, at least 16 chars |
| `DESKHUB_VOICE_ENV` | `/etc/deskhub-relay.env` | env file read when the token is not in the environment |
| `DESKHUB_VOICE_BIND` | `0.0.0.0:8792` | host:port to listen on |
| `DESKHUB_VOICE_MODEL` | `small` | faster-whisper model name |
| `DESKHUB_VOICE_LANGS` | `de,en` | comma list of allowed spoken languages. With more than one, a small detector model picks the language per recording, then the main model transcribes in it; with one, detection is skipped and the detector is not loaded |
| `DESKHUB_VOICE_DETECT_MODEL` | `tiny` | faster-whisper model used only for language detection (extra ~75 MB download, loaded at start) |
| `DESKHUB_VOICE_DEBUG_DIR` | unset (off) | if set, each transcription saves `<UTC time>-<hex>.wav` + `.json` (language, detector probabilities, timings, text) there, mode 0600; files older than 24 h are deleted on each save |
| `HF_HOME` | - | model download cache |
