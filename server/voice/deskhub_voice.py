"""deskhub voice service: short German or English PCM recording -> text (faster-whisper, CPU).

LAN-only plain HTTP. POST /v1/transcribe with raw s16le 16 kHz mono PCM.
"""
import hmac
import json
import os
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import numpy as np

MAX_BODY = 400_000
MIN_BODY = 3200
READ_TIMEOUT = 15


def pcm_to_float32(data: bytes) -> np.ndarray:
    if len(data) % 2:
        data = data[:-1]
    if not data:
        return np.zeros(0, dtype=np.float32)
    return np.frombuffer(data, dtype="<i2").astype(np.float32) / 32768.0


def check_auth(header, token: str) -> bool:
    if not token or not header:
        return False
    scheme, _, got = header.partition(" ")
    if scheme.lower() != "bearer" or not got:
        return False
    return hmac.compare_digest(got.encode(), token.encode())


def read_env_file(path) -> dict:
    out = {}
    try:
        with open(path, encoding="utf-8") as f:
            lines = f.read().splitlines()
    except OSError:
        return out
    for line in lines:
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, val = line.partition("=")
        key = key.strip()
        val = val.strip()
        if len(val) >= 2 and val[0] == val[-1] and val[0] in "\"'":
            val = val[1:-1]
        out[key] = val
    return out


def load_token() -> str:
    tok = os.environ.get("DESKHUB_RELAY_TOKEN")
    if tok:
        return tok
    env = read_env_file(os.environ.get("DESKHUB_VOICE_ENV", "/etc/deskhub-relay.env"))
    return env.get("DESKHUB_RELAY_TOKEN", "")


def parse_langs(raw) -> list:
    langs = [x.strip().lower() for x in (raw or "").split(",")]
    langs = [x for x in langs if x]
    return langs or ["de"]


def get_langs() -> list:
    return parse_langs(os.environ.get("DESKHUB_VOICE_LANGS", "de,en"))


def pick_language(all_probs, langs) -> str:
    best, best_p = langs[0], None
    for lang, prob in all_probs or []:
        if lang in langs and (best_p is None or prob > best_p):
            best, best_p = lang, prob
    return best


def transcribe(model, audio, langs=None, detector=None):
    """Return (text, language). With several langs a small detector model picks one."""
    langs = langs or ["de"]
    t0 = time.monotonic()
    if len(langs) == 1 or detector is None:
        picked = langs[0]
    else:
        try:
            _l, _p, all_probs = detector.detect_language(audio, vad_filter=True)
            picked = pick_language(all_probs, langs)
        except Exception:
            picked = langs[0]
    t1 = time.monotonic()
    segments, _info = model.transcribe(
        audio,
        language=picked,
        vad_filter=True,
        beam_size=1,
        condition_on_previous_text=False,
    )
    text = " ".join(s.text.strip() for s in segments).strip()
    print(
        f"voice: language={picked} detect_ms={int((t1 - t0) * 1000)} "
        f"ms={int((time.monotonic() - t0) * 1000)}",
        file=sys.stderr,
        flush=True,
    )
    return text, picked


def load_model(langs):
    """Return (model, detector); detector is None unless several languages are allowed."""
    from faster_whisper import WhisperModel

    model = WhisperModel(
        os.environ.get("DESKHUB_VOICE_MODEL", "small"),
        device="cpu",
        compute_type="int8",
    )
    detector = None
    if len(langs) > 1:
        detector = WhisperModel(
            os.environ.get("DESKHUB_VOICE_DETECT_MODEL", "tiny"),
            device="cpu",
            compute_type="int8",
        )
        try:
            detector.detect_language(np.zeros(16000, dtype=np.float32))
        except Exception:
            pass
    transcribe(model, np.zeros(16000, dtype=np.float32), langs, detector)
    return model, detector


def make_server(bind, token, model, detector=None, langs=None) -> ThreadingHTTPServer:
    langs = langs or ["de"]
    lock = threading.Lock()

    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"
        # Socket timeout from accept (StreamRequestHandler.setup): covers slow headers,
        # the body and idle keep-alive connections alike.
        timeout = READ_TIMEOUT

        def log_message(self, fmt, *args):  # silence default logging
            pass

        def _send(self, code, obj, close=False):
            body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            # An early reply leaves the request body unread: close, or the next request
            # on this connection would start inside that body.
            if close or code in (413, 400, 411):
                self.send_header("Connection", "close")
                self.close_connection = True
            self.end_headers()
            self.wfile.write(body)
            self._status = code

        def _log(self, nbytes, t0):
            ms = int((time.monotonic() - t0) * 1000)
            print(
                f"{self.command} {self.path} {getattr(self, '_status', 0)} "
                f"bytes={nbytes} ms={ms}",
                file=sys.stderr,
                flush=True,
            )

        def do_GET(self):
            t0 = time.monotonic()
            if self.path == "/v1/health":
                self._send(200, {"ok": True})
            else:
                self._send(404, {"error": "not found"})
            self._log(0, t0)

        def do_POST(self):
            t0 = time.monotonic()
            n = 0
            try:
                n = self._post()
            finally:
                self._log(n or 0, t0)

        def _post(self):
            if self.path != "/v1/transcribe":
                self._send(404, {"error": "not found"}, close=True)
                return 0
            if not check_auth(self.headers.get("Authorization"), token):
                self._send(401, {"error": "unauthorized"}, close=True)
                return 0
            cl = self.headers.get("Content-Length")
            if cl is None:
                self._send(411, {"error": "length required"})
                return 0
            try:
                n = int(cl)
                if n < 0:
                    raise ValueError
            except ValueError:
                self._send(400, {"error": "bad content-length"})
                return 0
            if n > MAX_BODY:
                self._send(413, {"error": "too large"})
                return 0
            try:
                data = self.rfile.read(n)
            except OSError:
                self._send(400, {"error": "read failed"})
                return 0
            if len(data) != n:
                self._send(400, {"error": "short body"})
                return len(data)
            if n < MIN_BODY:
                self._send(200, {"text": ""})
                return n
            if not lock.acquire(blocking=False):
                self._send(503, {"error": "busy"})
                return n
            try:
                text, lang = transcribe(model, pcm_to_float32(data), langs, detector)
                self._send(200, {"text": text, "language": lang})
            except Exception:
                self._send(500, {"error": "transcription failed"})
            finally:
                lock.release()
            return n

    srv = ThreadingHTTPServer(bind, Handler)
    srv.daemon_threads = True
    srv.busy_lock = lock
    srv.langs = langs
    return srv


def main() -> int:
    token = load_token()
    if len(token) < 16:
        print("deskhub-voice: DESKHUB_RELAY_TOKEN missing or shorter than 16 chars", file=sys.stderr)
        return 2
    bind = os.environ.get("DESKHUB_VOICE_BIND", "0.0.0.0:8792")
    host, _, port = bind.rpartition(":")
    langs = get_langs()
    from faster_whisper.tokenizer import _LANGUAGE_CODES

    bad = [x for x in langs if x not in _LANGUAGE_CODES]
    if bad:
        print(
            f"deskhub-voice: unknown DESKHUB_VOICE_LANGS code(s): {', '.join(bad)}",
            file=sys.stderr,
        )
        return 2
    model, detector = load_model(langs)
    srv = make_server((host or "0.0.0.0", int(port)), token, model, detector, langs)
    print(f"deskhub-voice: listening on {bind}", file=sys.stderr, flush=True)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    return 0


if __name__ == "__main__":
    sys.exit(main())
