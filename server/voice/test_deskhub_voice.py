import json
import re
import threading
import urllib.error
import urllib.request

import numpy as np
import pytest

import deskhub_voice as dv

TOKEN = "t" * 24


def test_pcm_values():
    data = np.array([0, 32767, -32768], dtype="<i2").tobytes()
    out = dv.pcm_to_float32(data)
    assert out.dtype == np.float32
    assert out[0] == 0.0
    assert out[1] == np.float32(32767 / 32768.0)
    assert out[2] == -1.0


def test_pcm_odd_and_empty():
    assert len(dv.pcm_to_float32(b"\x01\x00\x02")) == 1
    e = dv.pcm_to_float32(b"")
    assert len(e) == 0 and e.dtype == np.float32


def test_auth():
    assert dv.check_auth("Bearer " + TOKEN, TOKEN)
    assert dv.check_auth("bearer " + TOKEN, TOKEN)
    assert not dv.check_auth("Bearer wrong", TOKEN)
    assert not dv.check_auth(None, TOKEN)
    assert not dv.check_auth("Basic " + TOKEN, TOKEN)
    assert not dv.check_auth("Bearer ", "")
    assert not dv.check_auth("Bearer x", "")


def test_env_file(tmp_path):
    p = tmp_path / "e.env"
    p.write_text('# c\n\nA=1\nB="two"\nC=\'three\'\n', encoding="utf-8")
    assert dv.read_env_file(p) == {"A": "1", "B": "two", "C": "three"}
    assert dv.read_env_file(tmp_path / "missing") == {}


class Seg:
    def __init__(self, text):
        self.text = text


class FakeModel:
    def transcribe(self, audio, **kw):
        assert isinstance(audio, np.ndarray) and audio.dtype == np.float32
        assert kw["language"] is not None
        return iter([Seg(" Grüße "), Seg("öffne Äpfel ")]), None


class FakeDetector:
    probs = [("de", 0.2), ("en", 0.7), ("nl", 0.1)]
    calls = 0

    def detect_language(self, audio=None, vad_filter=False, **kw):
        type(self).calls += 1
        return "en", 0.7, self.probs


def test_pick_language():
    assert dv.pick_language([("de", 0.2), ("en", 0.7)], ["de", "en"]) == "en"
    assert dv.pick_language([("de", 0.8), ("en", 0.1)], ["de", "en"]) == "de"
    assert dv.pick_language([("nl", 0.9), ("en", 0.05), ("de", 0.03)], ["de", "en"]) == "en"
    assert dv.pick_language([("nl", 0.9)], ["de", "en"]) == "de"
    assert dv.pick_language([], ["en", "de"]) == "en"


def test_parse_langs(monkeypatch):
    assert dv.parse_langs(" DE , en,,") == ["de", "en"]
    assert dv.parse_langs("") == ["de"]
    assert dv.parse_langs(None) == ["de"]
    monkeypatch.delenv("DESKHUB_VOICE_LANGS", raising=False)
    assert dv.get_langs() == ["de", "en"]
    monkeypatch.setenv("DESKHUB_VOICE_LANGS", "en")
    assert dv.get_langs() == ["en"]


def test_single_lang_never_touches_detector():
    class M(FakeModel):
        def transcribe(self, audio, **kw):
            assert kw["language"] == "en"
            return iter([Seg("hi")]), None

    class D:
        def detect_language(self, *a, **kw):
            raise AssertionError("must not be called")

    assert dv.transcribe(M(), np.zeros(10, dtype=np.float32), ["en"], D()) == ("hi", "en")


def test_detector_picks_language():
    seen = []

    class M(FakeModel):
        def transcribe(self, audio, **kw):
            seen.append(kw["language"])
            return iter([Seg("x")]), None

    assert dv.transcribe(M(), np.zeros(10, dtype=np.float32), ["de", "en"], FakeDetector()) == ("x", "en")
    assert seen == ["en"]


def test_detector_disallowed_top_language():
    class D(FakeDetector):
        probs = [("nl", 0.9), ("de", 0.06), ("en", 0.04)]

    _, lang = dv.transcribe(FakeModel(), np.zeros(10, dtype=np.float32), ["de", "en"], D())
    assert lang == "de"


def test_detect_failure_falls_back():
    class D:
        def detect_language(self, *a, **kw):
            raise RuntimeError("boom")

    _, lang = dv.transcribe(FakeModel(), np.zeros(10, dtype=np.float32), ["de", "en"], D())
    assert lang == "de"


@pytest.fixture
def server(monkeypatch):
    monkeypatch.delenv("DESKHUB_VOICE_LANGS", raising=False)
    srv = dv.make_server(("127.0.0.1", 0), TOKEN, FakeModel(), FakeDetector(), ["de", "en"])
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    yield srv
    srv.shutdown()
    srv.server_close()


def post(srv, path="/v1/transcribe", body=b"", token=TOKEN, headers=None):
    url = f"http://127.0.0.1:{srv.server_address[1]}{path}"
    h = dict(headers or {})
    if token:
        h["Authorization"] = "Bearer " + token
    req = urllib.request.Request(url, data=body, headers=h, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=5) as r:
            return r.status, json.loads(r.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read().decode("utf-8"))


def test_401(server):
    code, body = post(server, body=b"\0" * 4000, token="nope")
    assert code == 401 and body == {"error": "unauthorized"}


def test_401_keepalive_closes(server):
    # The 401 comes before the body is read: the server must close, or the leftover body
    # would be parsed as the next request on this keep-alive connection.
    import http.client

    c = http.client.HTTPConnection("127.0.0.1", server.server_address[1], timeout=5)
    try:
        c.request("POST", "/v1/transcribe", body=b"GET /v1/health HTTP/1.1\r\n\r\n" + b"\0" * 4000,
                  headers={"Authorization": "Bearer nope", "Connection": "keep-alive"})
        r = c.getresponse()
        assert r.status == 401
        assert r.getheader("Connection", "").lower() == "close"
        assert json.loads(r.read()) == {"error": "unauthorized"}
        assert r.will_close
    finally:
        c.close()


def test_404_closes(server):
    import http.client

    c = http.client.HTTPConnection("127.0.0.1", server.server_address[1], timeout=5)
    try:
        c.request("POST", "/other", body=b"x" * 100)
        r = c.getresponse()
        assert r.status == 404 and r.getheader("Connection", "").lower() == "close"
        r.read()
    finally:
        c.close()


def test_slow_headers_time_out(monkeypatch):
    import socket

    monkeypatch.setattr(dv, "READ_TIMEOUT", 0.3)
    srv = dv.make_server(("127.0.0.1", 0), TOKEN, FakeModel())
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    try:
        s = socket.create_connection(("127.0.0.1", srv.server_address[1]), timeout=5)
        s.sendall(b"POST /v1/transcribe HTTP/1.1\r\n")   # never finishes the headers
        assert s.recv(1024) == b""   # server gave up and closed
        s.close()
    finally:
        srv.shutdown()
        srv.server_close()


def test_413(server):
    code, _ = post(server, body=b"\0" * 400_002)
    assert code == 413


def test_404(server):
    code, _ = post(server, path="/other", body=b"x")
    assert code == 404


def test_health(server):
    url = f"http://127.0.0.1:{server.server_address[1]}/v1/health"
    with urllib.request.urlopen(url, timeout=5) as r:
        assert json.loads(r.read()) == {"ok": True}


def test_short_body(server):
    code, body = post(server, body=b"\0" * 100)
    assert code == 200 and body == {"text": ""}


def test_text_umlauts(server):
    code, body = post(server, body=b"\0" * 6400)
    assert code == 200 and body == {"text": "Grüße öffne Äpfel", "language": "en"}


def test_busy(server):
    assert server.busy_lock.acquire(blocking=False)
    try:
        code, body = post(server, body=b"\0" * 6400)
    finally:
        server.busy_lock.release()
    assert code == 503 and body == {"error": "busy"}


def _dbg_server(debug_dir):
    srv = dv.make_server(("127.0.0.1", 0), TOKEN, FakeModel(), FakeDetector(), ["de", "en"], debug_dir)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv


def test_debug_saves_wav_and_json(tmp_path):
    import os
    import wave

    srv = _dbg_server(str(tmp_path))
    try:
        pcm = b"\x01\x00" * 4000
        code, body = post(srv, body=pcm)
    finally:
        srv.shutdown()
        srv.server_close()
    assert code == 200 and set(body) == {"text", "language"}
    wavs = list(tmp_path.glob("*.wav"))
    jsons = list(tmp_path.glob("*.json"))
    assert len(wavs) == 1 and len(jsons) == 1 and len(list(tmp_path.iterdir())) == 2
    assert wavs[0].stem == jsons[0].stem
    with wave.open(str(wavs[0])) as w:
        assert w.getframerate() == 16000 and w.getnchannels() == 1 and w.getsampwidth() == 2
        assert w.getnframes() == len(pcm) // 2
    meta = json.loads(jsons[0].read_text(encoding="utf-8"))
    assert meta["language"] == "en" and meta["text"] == "Grüße öffne Äpfel"
    assert meta["probs_allowed"] == {"de": 0.2, "en": 0.7}
    assert list(meta["probs_top3"]) == ["en", "de", "nl"]
    assert meta["bytes"] == len(pcm) and meta["duration_s"] == 0.25
    for f in (wavs[0], jsons[0]):
        assert oct(os.stat(f).st_mode & 0o777) == "0o600"


def test_debug_prune(tmp_path):
    import os
    import time

    old = tmp_path / "20200101T000000Z-abcd.wav"
    old_j = tmp_path / "20200101T000000Z-abcd.json"
    other = tmp_path / "keep-me.txt"
    for f in (old, old_j, other):
        f.write_bytes(b"x")
        os.utime(f, (time.time() - 25 * 3600,) * 2)
    new = tmp_path / "20990101T000000Z-abcd.wav"
    new.write_bytes(b"x")
    dv.prune_debug(str(tmp_path))
    assert not old.exists() and not old_j.exists()
    assert new.exists() and other.exists()


def test_debug_off_writes_nothing(tmp_path, monkeypatch):
    def boom(*a, **kw):
        raise AssertionError("save_debug must not be called")

    monkeypatch.setattr(dv, "save_debug", boom)
    srv = _dbg_server(None)
    try:
        code, _ = post(srv, body=b"\0" * 6400)
    finally:
        srv.shutdown()
        srv.server_close()
    assert code == 200 and list(tmp_path.iterdir()) == []


def test_debug_save_error_does_not_fail(tmp_path, capsys):
    f = tmp_path / "afile"
    f.write_bytes(b"x")
    srv = _dbg_server(str(f))
    try:
        code, body = post(srv, body=b"\0" * 6400)
    finally:
        srv.shutdown()
        srv.server_close()
    assert code == 200 and body["text"] == "Grüße öffne Äpfel"
    err = capsys.readouterr().err
    assert "debug save failed" in err and "Grüße" not in err and "Äpfel" not in err


def test_prepare_audio_drops_first_50ms():
    a = np.full(1600, 0.5, dtype=np.float32)
    assert len(dv.prepare_audio(a)) == 800


def test_prepare_audio_short_clip_not_dropped():
    a = np.full(800, 0.5, dtype=np.float32)
    assert len(dv.prepare_audio(a)) == 800


def test_prepare_audio_normalizes_to_target():
    a = np.full(4000, 0.1, dtype=np.float32)
    out = dv.prepare_audio(a)
    assert np.abs(out).max() == pytest.approx(0.9, abs=1e-3)


def test_prepare_audio_gain_cap():
    a = np.full(4000, 0.01, dtype=np.float32)
    out = dv.prepare_audio(a)
    assert np.abs(out).max() == pytest.approx(0.2, abs=1e-3)


def test_prepare_audio_silent_unchanged():
    a = np.zeros(4000, dtype=np.float32)
    assert np.array_equal(dv.prepare_audio(a), a[800:])
    assert len(dv.prepare_audio(np.zeros(0, dtype=np.float32))) == 0


def test_prepare_audio_attenuates_only_when_clipping():
    a = np.full(4000, 1.0, dtype=np.float32)
    assert np.abs(dv.prepare_audio(a)).max() == pytest.approx(0.9, abs=1e-3)
    b = np.full(4000, 0.95, dtype=np.float32)
    assert np.abs(dv.prepare_audio(b)).max() == pytest.approx(0.9, abs=1e-3)


def test_prepare_audio_click_robust():
    rng = np.random.default_rng(0)
    a = (rng.standard_normal(16000) * 0.03).clip(-0.1, 0.1).astype(np.float32)
    a[8000] = 1.0  # one stray full-scale click
    out = dv.prepare_audio(a)
    assert np.abs(out[:7000]).max() > 0.3  # speech gained up, not held down by the click
    assert np.abs(out).max() <= 1.0


# --- GPU backend (whisper.cpp whisper-server) ---


class FakeWhisper:
    """Fake whisper-server: records each /inference form, answers verbose_json."""

    def __init__(self, replies):
        import http.server

        self.replies = list(replies)  # one (language, segment texts) per call
        self.calls = []
        fake = self

        class H(http.server.BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_POST(self):
                import email.parser
                import io
                import wave

                body = self.rfile.read(int(self.headers["Content-Length"]))
                msg = email.parser.BytesParser().parsebytes(
                    b"Content-Type: " + self.headers["Content-Type"].encode() + b"\r\n\r\n" + body
                )
                form = {}
                for part in msg.get_payload():
                    form[part.get_param("name", header="content-disposition")] = part.get_payload(decode=True)
                with wave.open(io.BytesIO(form["file"])) as w:
                    form["wav"] = (w.getframerate(), w.getnchannels(), w.getsampwidth(), w.getnframes())
                fake.calls.append({"path": self.path, **form})
                lang, segs = fake.replies.pop(0)
                out = json.dumps({
                    "task": "transcribe", "language": lang, "duration": 1.0,
                    "text": "".join(segs),
                    "segments": [{"id": i, "text": s} for i, s in enumerate(segs)],
                }).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(out)))
                self.end_headers()
                self.wfile.write(out)

        self.srv = http.server.HTTPServer(("127.0.0.1", 0), H)
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()
        self.url = f"http://127.0.0.1:{self.srv.server_address[1]}"

    def close(self):
        self.srv.shutdown()
        self.srv.server_close()


def _gpu_server(url, debug_dir=None, cpu_loader=None):
    srv = dv.make_server(("127.0.0.1", 0), TOKEN, None, None, ["de", "en"], debug_dir,
                         whisper_url=url, cpu_loader=cpu_loader)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv


def _no_cpu(langs):
    raise AssertionError("CPU models must not load")


@pytest.fixture
def speech(monkeypatch):
    monkeypatch.setattr(dv, "speech_timestamps", lambda a: [{"start": 8000, "end": 16000}])


def test_gpu_text_and_language(speech, tmp_path):
    fw = FakeWhisper([("english", [" Open the ", " Äpfel. "])])
    srv = _gpu_server(fw.url, str(tmp_path), _no_cpu)
    try:
        code, body = post(srv, body=b"\x10\x00" * 32000)
    finally:
        srv.shutdown()
        srv.server_close()
        fw.close()
    assert code == 200 and body == {"text": "Open the Äpfel.", "language": "en"}
    assert len(fw.calls) == 1
    c = fw.calls[0]
    assert c["path"] == "/inference"
    assert c["language"] == b"auto" and c["response_format"] == b"verbose_json"
    assert c["temperature"] == b"0.0"
    # 31200 samples after the 50 ms drop; span 8000-3200 .. 16000+4800 = 16000 frames
    assert c["wav"] == (16000, 1, 2, 16000)
    meta = json.loads(next(tmp_path.glob("*.json")).read_text(encoding="utf-8"))
    assert meta["backend"] == "gpu" and meta["gpu_calls"] == 1 and "vad_ms" in meta


def test_gpu_disallowed_language_retries_in_first(speech):
    fw = FakeWhisper([("nynorsk", ["Hei"]), ("german", ["Hallo"])])
    srv = _gpu_server(fw.url, cpu_loader=_no_cpu)
    try:
        code, body = post(srv, body=b"\x10\x00" * 16000)
    finally:
        srv.shutdown()
        srv.server_close()
        fw.close()
    assert code == 200 and body == {"text": "Hallo", "language": "de"}
    assert [c["language"] for c in fw.calls] == [b"auto", b"de"]


def test_gpu_silence_skips_server(monkeypatch):
    monkeypatch.setattr(dv, "speech_timestamps", lambda a: [])
    fw = FakeWhisper([])
    srv = _gpu_server(fw.url, cpu_loader=_no_cpu)
    try:
        code, body = post(srv, body=b"\0" * 16000)
    finally:
        srv.shutdown()
        srv.server_close()
        fw.close()
    assert code == 200 and body == {"text": "", "language": "de"}
    assert fw.calls == []


def test_gpu_down_falls_back_to_cpu(speech, tmp_path, capsys):
    import socket

    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()  # nothing listens here
    loads = []

    def loader(langs):
        loads.append(langs)
        return FakeModel(), FakeDetector()

    srv = _gpu_server(f"http://127.0.0.1:{port}", str(tmp_path), loader)
    try:
        r1 = post(srv, body=b"\x10\x00" * 16000)
        with srv.busy_lock:  # wait for the debug save of the first request
            pass
        r2 = post(srv, body=b"\x10\x00" * 16000)
    finally:
        srv.shutdown()
        srv.server_close()
    assert r1 == r2 == (200, {"text": "Grüße öffne Äpfel", "language": "en"})
    assert loads == [["de", "en"]]  # loaded once, lazily
    err = capsys.readouterr().err
    assert "gpu backend failed: URLError" in err and "Äpfel" not in err
    metas = [json.loads(p.read_text(encoding="utf-8")) for p in tmp_path.glob("*.json")]
    assert {m["backend"] for m in metas} == {"cpu"}


def test_lang_code():
    assert len(dv.LANG_CODE) == 100
    assert dv.lang_code("english") == "en" and dv.lang_code("German") == "de"
    assert dv.lang_code("haitian creole") == "ht"
    assert dv.lang_code("en") == "en" and dv.lang_code("unknown") == "unknown"


def test_to_wav_roundtrip():
    import io
    import wave

    a = np.array([0.0, 0.5, -1.0, 2.0], dtype=np.float32)
    with wave.open(io.BytesIO(dv.to_wav(a))) as w:
        assert (w.getframerate(), w.getnchannels(), w.getsampwidth()) == (16000, 1, 2)
        got = np.frombuffer(w.readframes(4), dtype="<i2")
    assert list(got) == [0, 16383, -32767, 32767]


# --- /v1/answer (fake Ollama + fake Tts) ---


class FakeOllama:
    """Fake Ollama /api/chat: pops one scripted reply message per call, records request bodies."""

    def __init__(self, replies, on_call=None):
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

        self.replies = list(replies)
        self.calls = []
        fake = self

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                fake.calls.append({"path": self.path, **body})
                if on_call:
                    on_call(len(fake.calls))
                out = json.dumps({"model": body["model"], "message": fake.replies.pop(0),
                                  "done": True}).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(out)))
                self.end_headers()
                self.wfile.write(out)

        self.srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()
        self.url = f"http://127.0.0.1:{self.srv.server_address[1]}"

    def close(self):
        self.srv.shutdown()
        self.srv.server_close()


class FakeTts:
    def __init__(self, secs=1.0, rate=22050, fail=False):
        self.secs, self.rate, self.fail = secs, rate, fail
        self.calls = []

    def synthesize(self, text, lang, lock_timeout=None, cancel=None):
        self.calls.append((text, lang))
        if self.fail:
            raise RuntimeError("piper broke")
        t = np.arange(int(self.secs * self.rate)) / self.rate
        return (0.5 * np.sin(2 * np.pi * 440 * t)).astype(np.float32), self.rate


def say(text):
    return {"role": "assistant", "content": text}


def tool_call(name, args):
    return {"role": "assistant", "content": "",
            "tool_calls": [{"id": "call_1", "function": {"index": 0, "name": name, "arguments": args}}]}


def free_port():
    import socket

    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


@pytest.fixture
def answer_env():
    made = []

    def make(replies, tts=None, memory=None, url=None, on_call=None, **kw):
        fo = FakeOllama(replies, on_call)
        llm = {"url": url or fo.url, "model": "qwen2.5:3b", "keep_alive": "30m"}
        srv = dv.make_server(("127.0.0.1", 0), TOKEN, FakeModel(), llm=llm,
                             tts=tts or FakeTts(), memory=memory, **kw)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        made.append((srv, fo))
        return srv, fo

    yield make
    for srv, fo in made:
        srv.shutdown()
        srv.server_close()
        fo.close()


def ask(srv, text="Wie spät ist es jetzt bitte?", language="de", context=None, token=TOKEN):
    body = json.dumps({"text": text, "language": language, "context": context}).encode()
    return post(srv, "/v1/answer", body, token, {"Content-Type": "application/json"})


def test_answer_401(answer_env):
    srv, fo = answer_env([])
    code, body = ask(srv, token="nope")
    assert code == 401 and body == {"error": "unauthorized"} and fo.calls == []


def test_answer_plain(answer_env):
    tts = FakeTts(secs=1.0)
    srv, fo = answer_env([say("Es ist **zehn** Uhr. 😀")], tts=tts)
    code, body = ask(srv, context={"now": "2026-12-01 10:00", "weekday": "Tuesday", "city": "Wien"})
    assert code == 200
    assert body["answer"] == "Es ist zehn Uhr." and body["language"] == "de"
    assert body["timer_seconds"] is None
    import base64

    pcm = base64.b64decode(body["audio_b64"])
    assert len(pcm) == 2 * 16000  # 1 s resampled 22050 -> 16000
    assert len(fo.calls) == 1
    c = fo.calls[0]
    assert c["path"] == "/api/chat" and c["stream"] is False and c["keep_alive"] == "30m"
    assert c["model"] == "qwen2.5:3b"
    assert c["options"] == {"temperature": 0.3, "num_predict": 120, "num_ctx": 2048}
    assert [t["function"]["name"] for t in c["tools"]] == ["start_timer"]
    sys_prompt = c["messages"][0]["content"]
    assert c["messages"][0]["role"] == "system" and "German" in sys_prompt
    assert "Wien" in sys_prompt and "Tuesday" in sys_prompt and "2026-12-01 10:00" in sys_prompt
    assert c["messages"][-1] == {"role": "user", "content": "Wie spät ist es jetzt bitte?"}
    assert tts.calls == [("Es ist zehn Uhr.", "de")]


def test_answer_start_timer(answer_env, monkeypatch):
    monkeypatch.setattr(dv, "parse_timer", lambda *a, **k: None)  # LLM tool path
    srv, fo = answer_env([tool_call("start_timer", {"seconds": 120}), say("Timer for two minutes started.")])
    code, body = ask(srv, "Set a timer for two minutes", "en")
    assert code == 200 and body["timer_seconds"] == 120
    assert body["answer"] == "Timer for two minutes started." and body["language"] == "en"
    assert len(fo.calls) == 2
    r2 = fo.calls[1]
    assert "tools" not in r2
    assert r2["messages"][-2]["tool_calls"][0]["function"]["name"] == "start_timer"
    tool_msg = r2["messages"][-1]
    assert tool_msg["role"] == "tool" and json.loads(tool_msg["content"]) == {"ok": True, "seconds": 120}


BOARD_CTX = {
    "units": "metric",
    "weather": {"temp": 4, "feels": 1, "cond": "Overcast", "hum": 80, "wind": 12,
                "today": {"hi": 6, "lo": 2, "cond": "Overcast", "precip": 20},
                "tomorrow": {"hi": 8, "lo": 3, "cond": "Light rain", "precip": 70}},
}


def test_answer_weather_lines_in_prompt(answer_env):
    srv, fo = answer_env([say("Morgen leichter Regen.")])
    # Not a weather question (that takes the fixed-sentence path); the prompt still gets tomorrow's line.
    code, body = ask(srv, "Erklär mir morgen einen Mutex.", "de", BOARD_CTX)
    assert code == 200 and body["answer"] == "Morgen leichter Regen." and len(fo.calls) == 1
    sys_prompt = fo.calls[0]["messages"][0]["content"]
    # Asked about tomorrow: only tomorrow's line, so today's numbers can't leak in.
    assert "Wetter jetzt" not in sys_prompt and "Wetter heute" not in sys_prompt
    assert "Wetter morgen: Leichter Regen, 3 bis 8 °C, Regenwahrscheinlichkeit 70 %." in sys_prompt
    assert "answer only from the weather lines below" in sys_prompt
    assert "Never say percentages of clouds." in sys_prompt
    assert [t["function"]["name"] for t in fo.calls[0]["tools"]] == ["start_timer"]


def test_answer_weather_string_values_in_prompt(answer_env):
    srv, fo = answer_env([say("Morgen regnet es."), say("A mutex is a lock.")])
    ctx = {"weather": {"now": "3 °C cloudy", "tomorrow": "5 °C, rain, 80 %"}}
    code, _body = ask(srv, "Explain a mutex tomorrow.", "en", ctx)
    assert code == 200
    sys_prompt = fo.calls[0]["messages"][0]["content"]
    assert "Weather now" not in sys_prompt   # asked about tomorrow only
    assert "Weather tomorrow: 5 °C, rain, 80 %" in sys_prompt
    code, _body = ask(srv, "Explain a mutex.", "en", ctx)
    sys_prompt = fo.calls[1]["messages"][0]["content"]
    assert "Weather now: 3 °C cloudy" in sys_prompt and "Weather tomorrow" not in sys_prompt


def test_weather_lines_de_metric():
    assert dv.weather_lines(BOARD_CTX, "de") == [
        "Wetter jetzt: Bewölkt, 4 °C, gefühlt 1 °C, Wind 12 km/h.",
        "Wetter heute: Bewölkt, 2 bis 6 °C.",   # 20 % is below RAIN_MENTION_PCT
        "Wetter morgen: Leichter Regen, 3 bis 8 °C, Regenwahrscheinlichkeit 70 %.",
    ]


def test_weather_lines_en_imperial():
    ctx = {"units": "imperial", "weather": {
        "temp": 39, "feels": 34, "cond": "Overcast", "wind": 8,
        "today": {"hi": 43, "lo": 36, "cond": "Partly cloudy", "precip": 20},
        "tomorrow": {"hi": 46, "lo": 37, "cond": "Light rain", "precip": 70}}}
    assert dv.weather_lines(ctx, "en") == [
        "Weather now: overcast, 39 °F, feels like 34 °F, wind 8 mph.",
        "Weather today: partly cloudy, 36 to 43 °F.",
        "Weather tomorrow: light rain, 37 to 46 °F, 70 % chance of rain.",
    ]
    # The threshold itself is mentioned.
    ctx["weather"]["today"]["precip"] = dv.RAIN_MENTION_PCT
    assert dv.weather_lines(ctx, "en")[1].endswith(f"{dv.RAIN_MENTION_PCT} % chance of rain.")


def test_weather_days_for_question():
    assert dv.weather_days_for("Wie wird das Wetter morgen?") == ("tomorrow",)
    assert dv.weather_days_for("Will it rain tomorrow?") == ("tomorrow",)
    assert dv.weather_days_for("Wie ist das Wetter?") == ("now", "today")
    assert dv.weather_days_for("Guten Morgen, wie ist das Wetter?") == ("now", "today")
    assert dv.weather_days_for(None) == ("now", "today")
    lines = dv.weather_lines(BOARD_CTX, "en", ("tomorrow",))
    assert len(lines) == 1 and lines[0].startswith("Weather tomorrow:")


def test_memory_history_same_language_only():
    mem = dv.Memory(clock=Clock())
    mem.add("Wie spät ist es?", "Es ist acht.", "de")
    mem.add("What day is it?", "It is Wednesday.", "en")
    assert mem.history("en") == [("What day is it?", "It is Wednesday.")]
    assert mem.history("de") == [("Wie spät ist es?", "Es ist acht.")]
    assert len(mem.history()) == 2


def test_weather_lines_missing_fields_strings_and_unknown_cond():
    ctx = {"weather": {"today": {"hi": 6}, "tomorrow": "5 °C, rain, 80 %"}}
    assert dv.weather_lines(ctx, "de") == ["Wetter heute: 6 °C.", "Wetter morgen: 5 °C, rain, 80 %"]
    long = {"weather": {"today": "x" * 120}}
    assert dv.weather_lines(long, "en") == ["Weather today: " + "x" * 80]
    unknown = {"weather": {"now": {"cond": "Mystery sky", "temp": 4}}}
    assert dv.weather_lines(unknown, "de") == ["Wetter jetzt: Mystery sky, 4 °C."]
    assert dv.weather_lines(unknown, "en") == ["Weather now: mystery sky, 4 °C."]


def test_weather_lines_absent():
    assert dv.weather_lines({}, "de") == [] and dv.weather_lines(None, "en") == []
    assert dv.weather_lines({"weather": "x"}, "en") == []
    assert "Wetter" not in dv.build_system_prompt("de", None)


def test_num_rejects_nan_inf_and_bool():
    assert dv._num(float("nan")) is None and dv._num(float("inf")) is None
    assert dv._num(True) is None and dv._num(3) == 3.0


def test_weather_lines_nan_and_inf_skipped_not_raised():
    ctx = {"weather": {"temp": float("nan"), "feels": 1,
                       "today": {"hi": float("inf"), "lo": 2, "cond": "Overcast",
                                 "precip": float("nan")}}}
    joined = " ".join(dv.weather_lines(ctx, "de"))
    assert "nan" not in joined.lower() and "inf" not in joined.lower()
    assert "gefühlt 1 °C" in joined and "2 °C" in joined


def test_weather_days_greetings_are_not_tomorrow():
    assert dv.weather_days_for("Morgen, wie wird das Wetter heute?") == ("now", "today")
    assert dv.weather_days_for("Wie war es heute Morgen?") == ("now", "today")
    assert dv.weather_days_for("Wie war es heute früh?") == ("now", "today")
    assert dv.weather_days_for("Regnet es morgen?") == ("tomorrow",)
    assert dv.weather_days_for("Wie wird das Wetter morgen?") == ("tomorrow",)


def test_rain_question_includes_low_chance():
    ctx = {"weather": {"tomorrow": {"hi": 8, "lo": 3, "cond": "Light rain", "precip": 20}}}
    assert "Regenwahrscheinlichkeit 20 %" in dv.build_system_prompt("de", ctx, "Regnet es morgen?")
    assert "Regenwahrscheinlichkeit" not in dv.build_system_prompt(
        "de", ctx, "Wie wird das Wetter morgen?")
    assert "20 % chance of rain" in dv.build_system_prompt("en", ctx, "Will it rain tomorrow?")


@pytest.mark.parametrize("src,want", [
    ("3 bis 8 °C", "3 bis 8 Grad"),
    ("Heute 20 %", "Heute 20 Prozent"),
    ("70% Regen", "70 Prozent Regen"),
    ("Wind 12 km/h", "Wind 12 Kilometer pro Stunde"),
    ("Wind 8 mph", "Wind 8 Meilen pro Stunde"),
    ("Gefühlt -3 °C", "Gefühlt minus 3 Grad"),
    ("36 °F", "36 Grad Fahrenheit"),
    ("Bereich 3-8 °C", "Bereich 3 bis 8 Grad"),
    ("Bereich 3–8 °C", "Bereich 3 bis 8 Grad"),
    ("Es sind −3 °C", "Es sind minus 3 Grad"),
    ("Es sind 4  °C", "Es sind 4 Grad"),
])
def test_speech_text_de(src, want):
    assert dv.speech_text(src, "de") == want


@pytest.mark.parametrize("src,want", [
    ("3 to 8 °C", "3 to 8 degrees"),
    ("20 %", "20 percent"),
    ("70%", "70 percent"),
    ("12 km/h", "12 kilometers per hour"),
    ("8 mph", "8 miles per hour"),
    ("-3 °C", "minus 3 degrees"),
    ("39 °F", "39 degrees Fahrenheit"),
    ("3-8 °C", "3 to 8 degrees"),
    ("−3 °C", "minus 3 degrees"),
])
def test_speech_text_en(src, want):
    assert dv.speech_text(src, "en") == want


def test_answer_tts_spells_units_display_unchanged(answer_env):
    tts = FakeTts()
    srv, _fo = answer_env([say("Morgen 3 bis 8 °C, Regenwahrscheinlichkeit 70 %.")], tts=tts)
    code, body = ask(srv, "Wie wird das Wetter morgen?", "de")
    assert code == 200 and body["answer"] == "Morgen 3 bis 8 °C, Regenwahrscheinlichkeit 70 %."
    assert tts.calls[-1][0] == "Morgen 3 bis 8 Grad, Regenwahrscheinlichkeit 70 Prozent."
    assert body["audio_b64"] is not None


def test_warm_tts_both_voices_and_errors_logged_by_type(capsys):
    tts = FakeTts()
    dv.warm_tts(tts).join(5)
    assert tts.calls == [("Hallo.", "de"), ("Hello.", "en")]
    bad = FakeTts(fail=True)
    dv.warm_tts(bad).join(5)
    err = capsys.readouterr().err
    assert "TTS warm-up failed (de): RuntimeError" in err and "piper broke" not in err


@pytest.mark.parametrize("text", [
    "Wie wird das Wetter morgen?", "Regnet es morgen?", "What's the weather like?",
    "Will it rain tomorrow?", "Brauche ich einen Schirm?", "Wie viel Grad hat es heute?",
    "Wie warm wird es morgen?", "Gibt es Gewitter?", "Wird es windig?", "Ist es sonnig?",
    "Schneit es?", "Gibt es Nebel?", "Hagelschauer heute?", "Will there be a storm?",
    "Is it windy?", "Is it sunny?", "Forecast for today?", "Is it cold outside?",
    "Regnet es morgen?", "What's the weather like?", "Wie ist das Wetter?",
    "Wird es heute Regen?", "Sommerwetter?", "Regen?", "Regnerisch heute?", "Gibt es Regenschirm-Wetter?",
    "Wie warm ist die Sonne?",  # accepted: documented false positive
])
def test_is_weather_question_true(text):
    assert dv.is_weather_question(text)


@pytest.mark.parametrize("text", [
    "Erklär mir einen Mutex", "Warmwasser im Haus", "Was ist ein Regenbogen?",
    "Wie spät ist es?", "Set a timer for two minutes",
    "Wie warm soll Milch sein?", "Wie viel Grad hat ein rechter Winkel?",
    "Regenbogen", "Erklär mir den Regenbogen heute",
    "Wie aktualisiere ich Windows?", "Is Windows 11 good?",
])
def test_is_weather_question_false_positives(text):
    assert not dv.is_weather_question(text)


def test_weather_answer_today_and_tomorrow_de_en():
    assert dv.weather_answer(BOARD_CTX, "de", "Wie ist das Wetter?") == "Heute ist es bewölkt, mit einer Höchsttemperatur von 6 und einer Tiefsttemperatur von 2 °C."
    assert dv.weather_answer(BOARD_CTX, "en", "What's the weather?") == "Today it will be overcast, with a high of 6 and a low of 2 °C."
    assert dv.weather_answer(BOARD_CTX, "de", "Wie wird das Wetter morgen?") == \
        "Morgen regnet es leicht, mit einer Höchsttemperatur von 8 und einer Tiefsttemperatur von 3 °C. Die Niederschlagswahrscheinlichkeit liegt bei 70 %."
    assert dv.weather_answer(BOARD_CTX, "en", "What's the weather tomorrow?") == \
        "Tomorrow there will be light rain, with a high of 8 and a low of 3 °C. There's a 70 % chance of rain."


def test_weather_answer_rain_likely_and_unlikely():
    assert dv.weather_answer(BOARD_CTX, "de", "Regnet es morgen?") == "Ja, morgen wird es wahrscheinlich regnen. Die Niederschlagswahrscheinlichkeit liegt bei 70 %."
    assert dv.weather_answer(BOARD_CTX, "en", "Will it rain tomorrow?") == "Yes, it will probably rain tomorrow. There's a 70 % chance of rain."
    assert dv.weather_answer(BOARD_CTX, "de", "Regnet es heute?") == "Nein, heute wird es nicht regnen. Die Niederschlagswahrscheinlichkeit liegt bei 20 %."
    assert dv.weather_answer(BOARD_CTX, "en", "Will it rain today?") == "No, it won't rain today. There's a 20 % chance of rain."


def test_weather_answer_rain_without_precip_falls_back_to_day_sentence():
    ctx = {"weather": {"tomorrow": {"hi": 8, "lo": 3, "cond": "Light rain"}}}
    assert dv.weather_answer(ctx, "de", "Regnet es morgen?") == "Morgen regnet es leicht, mit einer Höchsttemperatur von 8 und einer Tiefsttemperatur von 3 °C."


def test_weather_answer_missing_day_and_today_only():
    ctx = {"weather": {"today": {"hi": 6, "lo": 2, "cond": "Overcast"}}}
    assert dv.weather_answer(ctx, "de", "Wie wird das Wetter morgen?") == "Dafür habe ich keine Wetterdaten."
    assert dv.weather_answer(ctx, "en", "What's the weather tomorrow?") == "I don't have weather data for that."
    assert dv.weather_answer(ctx, "de", "Wie ist das Wetter heute?") == "Heute ist es bewölkt, mit einer Höchsttemperatur von 6 und einer Tiefsttemperatur von 2 °C."


def test_weather_answer_imperial():
    ctx = {"units": "imperial", "weather": {"tomorrow": {"hi": 46, "lo": 37, "cond": "Light rain", "precip": 0}}}
    assert dv.weather_answer(ctx, "en", "What's the weather tomorrow?") == "Tomorrow there will be light rain, with a high of 46 and a low of 37 °F."
    assert dv.weather_answer(ctx, "de", "Wie wird das Wetter morgen?") == "Morgen regnet es leicht, mit einer Höchsttemperatur von 46 und einer Tiefsttemperatur von 37 °F."


def test_answer_weather_no_llm_memory_and_speech(answer_env):
    tts = FakeTts()
    srv, fo = answer_env([say("Ein Mutex ist ein Schloss.")], tts=tts)
    code, body = ask(srv, "Wie wird das Wetter morgen?", "de", BOARD_CTX)
    assert code == 200 and body["answer"] == "Morgen regnet es leicht, mit einer Höchsttemperatur von 8 und einer Tiefsttemperatur von 3 °C. Die Niederschlagswahrscheinlichkeit liegt bei 70 %."
    assert body["timer_seconds"] is None and body["audio_b64"] is not None
    assert fo.calls == []  # no Ollama call
    assert tts.calls[-1][0] == "Morgen regnet es leicht, mit einer Höchsttemperatur von 8 und einer Tiefsttemperatur von 3 Grad. Die Niederschlagswahrscheinlichkeit liegt bei 70 Prozent."
    code, _body = ask(srv, "Erklär mir einen Mutex.", "de")  # memory holds the weather turn
    msgs = fo.calls[0]["messages"]
    assert {"role": "user", "content": "Wie wird das Wetter morgen?"} in msgs
    assert {"role": "assistant", "content": "Morgen regnet es leicht, mit einer Höchsttemperatur von 8 und einer Tiefsttemperatur von 3 °C. Die Niederschlagswahrscheinlichkeit liegt bei 70 %."} in msgs


def test_answer_weather_without_context_uses_llm(answer_env):
    srv, fo = answer_env([say("Keine Ahnung.")])
    code, body = ask(srv, "Wie wird das Wetter morgen?", "de", {"city": "Wien"})
    assert code == 200 and body["answer"] == "Keine Ahnung." and len(fo.calls) == 1


CTX_WED = {**BOARD_CTX, "weekday": "Wednesday"}


@pytest.mark.parametrize("lang,q", [
    ("de", "Wie wird das Wetter übermorgen?"), ("de", "Wie wird es uebermorgen?"),
    ("en", "What's the weather the day after tomorrow?"),
    ("de", "Wie wird das Wetter am Wochenende?"), ("en", "Weather for the weekend?"),
    ("de", "Wie ist das Wetter nächste Woche?"), ("en", "Will it rain next week?"),
    ("de", "Wetter am Samstag?"), ("de", "Regnet es am Montag?"),
    ("en", "Will it rain on Saturday?"), ("en", "Weather on Monday?"),
])
def test_unknown_day_gets_missing_sentence(lang, q):
    assert dv.question_days(q, CTX_WED) is None
    assert dv.weather_answer(CTX_WED, lang, q) == dv.MISSING_WEATHER[lang]


def test_weekday_from_board_maps_today_and_tomorrow():
    # Board says Wednesday: Mittwoch is today, Donnerstag (Thursday) is tomorrow.
    assert dv.weather_answer(CTX_WED, "de", "Wie wird das Wetter am Mittwoch?") == \
        "Heute ist es bewölkt, mit einer Höchsttemperatur von 6 und einer Tiefsttemperatur von 2 °C."
    assert dv.weather_answer(CTX_WED, "de", "Wie wird das Wetter am Donnerstag?") == \
        "Morgen regnet es leicht, mit einer Höchsttemperatur von 8 und einer Tiefsttemperatur von 3 °C. Die Niederschlagswahrscheinlichkeit liegt bei 70 %."
    assert dv.weather_answer(CTX_WED, "en", "Will it be sunny on Thursday?") == \
        "Tomorrow there will be light rain, with a high of 8 and a low of 3 °C. There's a 70 % chance of rain."
    assert dv.question_days("Wetter am Mittwoch?", CTX_WED) == ("today",)
    assert dv.question_days("Wetter am Donnerstag?", CTX_WED) == ("tomorrow",)


def test_weekday_without_board_weekday_is_unknown():
    assert dv.question_days("Wetter am Donnerstag?", BOARD_CTX) is None


def test_am_morgen_and_heute_morgen_are_today_not_tomorrow():
    assert dv.question_days("Wie wird das Wetter am Morgen?") == ("now", "today")
    assert dv.weather_answer(BOARD_CTX, "de", "Wie wird das Wetter am Morgen?") == \
        "Heute ist es bewölkt, mit einer Höchsttemperatur von 6 und einer Tiefsttemperatur von 2 °C."
    assert dv.weather_answer(BOARD_CTX, "de", "Wie war es heute Morgen?") == \
        "Heute ist es bewölkt, mit einer Höchsttemperatur von 6 und einer Tiefsttemperatur von 2 °C."


def test_string_valued_days_used_as_is():
    ctx = {"weather": {"now": "3 °C cloudy"}}
    assert dv.weather_answer(ctx, "de", "Wie ist das Wetter?") == "Jetzt: 3 °C cloudy."
    ctx = {"weather": {"tomorrow": "5 °C, rain, 80 %"}}
    assert dv.weather_answer(ctx, "en", "What's the weather tomorrow?") == "Tomorrow: 5 °C, rain, 80 %."


def test_round_half_up_helper():
    assert dv._r(2.5) == 3 and dv._r(37.5) == 38 and dv._r(-2.5) == -2 and dv._r(0.49) == 0
    assert dv.weather_lines({"weather": {"temp": 2.5}}, "en") == ["Weather now: 3 °C."]


class FakeSupertonic:
    sample_rate = 44100

    def __init__(self):
        self.calls = []

    def synthesize(self, text, voice_style, total_steps=8, speed=1.05, max_chunk_length=None,
                   silence_duration=0.3, lang=None):
        self.calls.append((text, lang, voice_style))
        return np.full((1, 1000), 0.1, dtype=np.float32), 0.0


def test_speech_segments_pauses():
    assert dv.speech_segments("Heute 3 bis 8 Grad, Regen zu 70 Prozent.") == [
        ("Heute 3 bis 8 Grad,", 0.06), ("Regen zu 70 Prozent.", 0.0)]
    assert dv.speech_segments("Ja!") == [("Ja!", 0.0)]
    assert dv.speech_segments("") == []


def test_speech_segments_merge_short_pieces():
    assert dv.speech_segments("Hallo, wie geht es dir? Gut.") == [("Hallo, wie geht es dir? Gut.", 0.0)]
    assert dv.speech_segments("Ja, gut. Heute ist es warm heute.") == [
        ("Ja, gut. Heute ist es warm heute.", 0.0)]
    # a trailing short piece joins the previous segment, which then ends the speech (no pause)
    assert dv.speech_segments("Heute ist es kalt, und morgen regnet es. Ja.") == [
        ("Heute ist es kalt,", 0.06), ("und morgen regnet es. Ja.", 0.0)]


def test_speech_segments_numbers_are_not_cut():
    assert dv.speech_segments("Es sind 3,5 Grad heute warm.") == [("Es sind 3,5 Grad heute warm.", 0.0)]
    assert dv.speech_segments("Die Zahl ist 12.5 heute genau.") == [("Die Zahl ist 12.5 heute genau.", 0.0)]


def test_speech_segments_abbreviations_are_not_cut():
    assert dv.speech_segments("Heute regnet es bei uns z. B. in Wien. Morgen wird es wieder regnen.") == [
        ("Heute regnet es bei uns z. B. in Wien.", 0.15), ("Morgen wird es wieder regnen.", 0.0)]
    for abbr in ("Nr.", "ca.", "bzw.", "usw.", "Dr.", "e.g.", "i.e.", "etc."):
        text = f"Das gilt hier {abbr} für heute und morgen."
        assert len(dv.speech_segments(text)) == 1, abbr


class PaddedSupertonic:
    """Each call returns 0.35 s silence + 0.5 s speech (0.1) + 0.6 s silence, like the real model."""
    sample_rate = 44100

    def __init__(self, on_call=None):
        self.calls = []
        self.on_call = on_call

    def synthesize(self, text, voice_style, total_steps=8, speed=1.05, max_chunk_length=None,
                   silence_duration=0.3, lang=None):
        self.calls.append(text)
        if self.on_call:
            self.on_call(len(self.calls))
        wav = np.concatenate([np.zeros(int(0.35 * 44100), np.float32),
                              np.full(int(0.5 * 44100), 0.1, np.float32),
                              np.zeros(int(0.6 * 44100), np.float32)])
        return wav.reshape(1, -1), 0.0


def _zero_runs_between_speech(audio):
    nz = np.flatnonzero(audio)
    return [int(g) for g in (np.diff(nz) - 1) if g > 0]


def test_trim_silence_keeps_margin_only():
    wav = np.concatenate([np.zeros(1000), np.full(500, 0.5), np.zeros(1000)]).astype(np.float32)
    out = dv.trim_silence(wav, 10000)  # 10 ms window = 100 samples, margin = 200 samples
    assert len(out) == 200 + 500 + 200
    assert dv.trim_silence(np.zeros(500, np.float32), 10000).size == 0


def test_supertonic_gaps_equal_configured_pauses_within_25ms():
    eng = PaddedSupertonic()
    text = "Heute ist es sehr kalt, morgen wird es wärmer. Bis bald dann."
    audio, rate = dv.SupertonicVoice(eng, "S").synthesize(text, "de")
    assert eng.calls == ["Heute ist es sehr kalt,", "morgen wird es wärmer.", "Bis bald dann."]
    gaps = _zero_runs_between_speech(audio)
    assert len(gaps) == 2
    for gap, pause in zip(gaps, (dv.PAUSE_CLAUSE, dv.PAUSE_SENTENCE)):
        assert abs(gap - pause * rate) <= 0.025 * rate
    nz = np.flatnonzero(audio)
    assert nz[0] <= 0.025 * rate and (len(audio) - 1 - nz[-1]) <= 0.025 * rate  # no lead/trail


def test_supertonic_merged_short_pieces_one_call():
    eng = PaddedSupertonic()
    dv.SupertonicVoice(eng, "S").synthesize("Ja, gut. Heute ist es warm heute.", "de")
    assert eng.calls == ["Ja, gut. Heute ist es warm heute."]


def test_supertonic_stops_before_next_segment_when_cancelled():
    ev = threading.Event()
    eng = PaddedSupertonic(on_call=lambda n: ev.set() if n == 1 else None)
    dv.SupertonicVoice(eng, "S").synthesize(
        "Heute ist es sehr kalt, morgen wird es wärmer. Bis bald dann.", "de", cancel=ev)
    assert len(eng.calls) == 1


class SlowTts:
    def __init__(self):
        self.saw = None
        self.done = threading.Event()

    def synthesize(self, text, lang, lock_timeout=None, cancel=None):
        self.saw = cancel.wait(2.0)  # True once speak() gave up on this synth
        self.done.set()
        return np.zeros(1600, np.float32), 16000


def test_speak_timeout_sets_cancel():
    tts = SlowTts()
    assert dv.speak(tts, "Hallo.", "de", timeout=0.05) is None
    assert tts.done.wait(3) and tts.saw is True


def test_unknown_day_prompt_gets_no_data_line_not_today_lines():
    ctx = {**BOARD_CTX, "weekday": "Wednesday"}
    for lang, q, line in (
            ("de", "Brauche ich übermorgen eine Jacke?", "Keine Wetterdaten für den gefragten Tag."),
            ("de", "Wie warm wird es am Samstag?", "Keine Wetterdaten für den gefragten Tag."),
            ("en", "Do I need a coat the day after tomorrow?", "No weather data for the day asked.")):
        prompt = dv.build_system_prompt(lang, ctx, q)
        assert line in prompt
        assert "Wetter heute" not in prompt and "Wetter jetzt" not in prompt
        assert "Wetter morgen" not in prompt and "Weather today" not in prompt
        assert "Weather now" not in prompt and "Weather tomorrow" not in prompt
    assert dv.weather_days_for("Brauche ich übermorgen eine Jacke?", ctx) == ()
    assert dv.weather_days_for("Wie wird das Wetter morgen?", ctx) == ("tomorrow",)


def test_german_weekday_name_on_board_maps_days():
    ctx = {"weekday": "Mittwoch"}
    assert dv.question_days("Wetter am Mittwoch?", ctx) == ("today",)
    assert dv.question_days("Wetter am Donnerstag?", ctx) == ("tomorrow",)
    assert dv.question_days("Wetter am Samstag?", ctx) is None


def test_speech_text_range_only_for_standalone_numbers():
    assert dv.speech_text("Am 2026-12-02 regnet es 3-8 °C", "de") == "Am 2026-12-02 regnet es 3 bis 8 Grad"
    assert dv.speech_text("Am 2026-12-02 regnet es 3-8 °C", "en") == "Am 2026-12-02 regnet es 3 to 8 degrees"


def test_run_tool_get_weather_removed_and_timer_kept():
    res, t = dv.run_tool("get_weather", {"day": "now"})
    assert "error" in res and t is None
    res, t = dv.run_tool("delete_everything", {})
    assert "error" in res and t is None
    assert dv.run_tool("start_timer", {"seconds": 5}) == ({"ok": True, "seconds": 5}, 5)


@pytest.mark.parametrize("bad", [-5, 999999, 0, True, "abc", None, 1.5])
def test_answer_bad_timer_rejected(answer_env, bad):
    srv, fo = answer_env([tool_call("start_timer", {"seconds": bad}), say("Das geht leider nicht.")])
    code, body = ask(srv, "Stell einen Timer auf minus fünf Sekunden", "de")
    assert code == 200 and body["timer_seconds"] is None
    assert "error" in json.loads(fo.calls[1]["messages"][-1]["content"])


def test_timer_args_as_string_json():
    assert dv.run_tool("start_timer", '{"seconds": 60}', None) == ({"ok": True, "seconds": 60}, 60)
    assert dv.run_tool("start_timer", {"seconds": 86400}, None)[1] == 86400
    assert dv.run_tool("start_timer", {"seconds": 86401}, None)[1] is None


class Clock:
    def __init__(self):
        self.t = 1000.0

    def __call__(self):
        return self.t


def test_memory_keeps_three_and_expires():
    clk = Clock()
    m = dv.Memory(clock=clk)
    for i in range(4):
        m.add(f"q{i}", f"a{i}", "de")
        clk.t += 10
    assert m.history() == [("q1", "a1"), ("q2", "a2"), ("q3", "a3")]
    clk.t += 300 - 25  # q1 at 1010 is now older than 300 s
    assert m.history() == [("q2", "a2"), ("q3", "a3")]
    clk.t += 1000
    assert m.history() == [] and m.last_language() is None


def test_answer_history_sent(answer_env):
    mem = dv.Memory(clock=Clock())
    srv, fo = answer_env([say("Canberra."), say("Wellington.")], memory=mem)
    ask(srv, "Was ist die Hauptstadt von Australien?", "de")
    code, body = ask(srv, "Und von Neuseeland?", "de")
    assert code == 200 and body["answer"] == "Wellington."
    msgs = fo.calls[1]["messages"]
    assert msgs[1:] == [
        {"role": "user", "content": "Was ist die Hauptstadt von Australien?"},
        {"role": "assistant", "content": "Canberra."},
        {"role": "system", "content": "Answer the next question in German."},
        {"role": "user", "content": "Und von Neuseeland?"},
    ]
    # No history: no reminder, the system prompt already names the language.
    assert [m["role"] for m in fo.calls[0]["messages"]] == ["system", "user"]


def test_tts_voice_choice(tmp_path):
    loaded = []

    class Chunk:
        sample_rate = 22050
        audio_float_array = np.zeros(100, dtype=np.float32)

    class Voice:
        def synthesize(self, text):
            return iter([Chunk(), Chunk()])

    def loader(path):
        loaded.append(path)
        return Voice()

    tts = dv.Tts(str(tmp_path), loader, de_engine="piper")
    audio, rate = tts.synthesize("Hallo", "de")
    assert rate == 22050 and len(audio) == 200
    tts.synthesize("Hello", "en")
    tts.synthesize("Bonjour", "fr")
    tts.synthesize("Nochmal", "de")
    assert loaded == [str(tmp_path / "de_DE-kerstin-medium.onnx"),
                      str(tmp_path / "en_US-lessac-high.onnx")]  # lazy, once per voice


def test_short_utterance_reuses_language(answer_env):
    tts = FakeTts()
    srv, fo = answer_env([say("Canberra."), say("Wellington."), say("Yes.")], tts=tts)
    ask(srv, "Was ist die Hauptstadt von Australien?", "de")
    code, body = ask(srv, "And Neuseeland?", "en")  # 2 words, whisper said en
    assert code == 200 and body["language"] == "de"
    assert "German" in fo.calls[1]["messages"][0]["content"]
    code, body = ask(srv, "Is that really true?", "en")  # 4 words: own language
    assert body["language"] == "en" and tts.calls[-1][1] == "en"


def test_answer_ollama_down_502(answer_env):
    srv, _fo = answer_env([], url=f"http://127.0.0.1:{free_port()}")
    code, body = ask(srv)
    assert code == 502 and body == {"error": "llm unavailable"}


def test_answer_bad_ollama_reply_502(answer_env):
    srv, _fo = answer_env([say("")])
    code, body = ask(srv)
    assert code == 502 and body == {"error": "llm unavailable"}


def test_answer_tts_failure_null_audio(answer_env, capsys):
    srv, _fo = answer_env([say("Geheime Antwort.")], tts=FakeTts(fail=True))
    code, body = ask(srv, "Geheime Frage hier bitte?")
    assert code == 200 and body["audio_b64"] is None and body["answer"] == "Geheime Antwort."
    err = capsys.readouterr().err
    assert "tts failed: RuntimeError" in err and "Geheim" not in err


def test_answer_audio_capped(answer_env):
    import base64

    srv, _fo = answer_env([say("Lang.")], tts=FakeTts(secs=20.0))
    code, body = ask(srv)
    assert code == 200 and len(base64.b64decode(body["audio_b64"])) == 2 * 16000 * 15


def test_to_pcm16k_normalizes_to_half_scale():
    # Peak is normalized to 0.5 (-6 dBFS), so an overdriven input comes out at half scale, not clipped.
    pcm = dv.to_pcm16k(np.array([2.0, -2.0, 0.0], dtype=np.float32), 16000)
    assert list(np.frombuffer(pcm, dtype="<i2")) == [16383, -16383, 0]
    assert dv.to_pcm16k(np.zeros(0, dtype=np.float32), 22050) == b""


def test_resample_fft_length_rate_and_tone():
    t = np.arange(22050) / 22050.0
    tone = np.sin(2 * np.pi * 440.0 * t)
    out = dv.resample_fft(tone, 22050)
    assert len(out) == 16000
    spec = np.abs(np.fft.rfft(out))
    assert np.argmax(spec) == 440  # 1 s at 16 kHz: bin index == Hz
    assert dv.resample_fft(tone, 16000) is tone  # same rate: untouched


def test_to_pcm16k_resampled_length_peak_no_clip():
    rng = np.random.default_rng(1)
    raw = (rng.standard_normal(22050) * 3.0).astype(np.float32)  # overdriven, 1 s at 22.05 kHz
    pcm = dv.to_pcm16k(raw, 22050)
    s = np.frombuffer(pcm, dtype="<i2")
    assert len(s) == 16000  # 16 kHz, 1 s
    assert int(np.max(np.abs(s))) == int(0.5 * 32767)  # peak exactly at -6 dBFS
    assert int(np.max(np.abs(s))) < 32767  # no clipping


def test_to_pcm16k_silence_stays_silent():
    pcm = dv.to_pcm16k(np.zeros(44100, dtype=np.float32), 44100)
    assert len(pcm) == 2 * 16000 and not any(np.frombuffer(pcm, dtype="<i2"))
    tiny = dv.to_pcm16k(np.full(16000, 1e-6, dtype=np.float32), 16000)
    assert not any(np.frombuffer(tiny, dtype="<i2"))  # below the normalize threshold: left alone


def test_tts_default_german_is_supertonic(tmp_path, monkeypatch):
    for k in ("DESKHUB_VOICE_DE_ENGINE", "DESKHUB_VOICE_DE_VOICE", "DESKHUB_VOICE_SUPERTONIC_DIR"):
        monkeypatch.delenv(k, raising=False)
    calls = []

    class Sup:
        sample_rate = 44100

        def synthesize(self, text, lang):
            calls.append(("synth", lang, text))
            return np.full(44100, 0.2, dtype=np.float32), 44100

    def sup_loader(model_dir, voice):
        calls.append(("load", model_dir, voice))
        return Sup()

    piper_paths = []

    def piper_loader(path):
        piper_paths.append(path)
        raise AssertionError("piper must not load for default German")

    tts = dv.Tts(str(tmp_path), piper_loader, supertonic_loader=sup_loader)
    audio, rate = tts.synthesize("Hallo", "de")
    assert rate == 44100 and len(audio) == 44100
    assert calls == [("load", dv.SUPERTONIC_DIR, "F1"), ("synth", "de", "Hallo")]
    assert piper_paths == []


def test_tts_english_is_piper_lessac_high(tmp_path):
    class Chunk:
        sample_rate = 22050
        audio_float_array = np.zeros(100, dtype=np.float32)

    class Voice:
        def synthesize(self, text):
            return iter([Chunk()])

    paths = []

    def piper_loader(path):
        paths.append(path)
        return Voice()

    def sup_loader(model_dir, voice):
        raise AssertionError("supertonic must not load for English")

    tts = dv.Tts(str(tmp_path), piper_loader, supertonic_loader=sup_loader)
    tts.synthesize("Hello", "en")
    assert paths == [str(tmp_path / "en_US-lessac-high.onnx")]


def test_tts_env_engine_and_voice_fallback(tmp_path, monkeypatch):
    monkeypatch.setenv("DESKHUB_VOICE_DE_ENGINE", "piper")
    monkeypatch.delenv("DESKHUB_VOICE_DE_VOICE", raising=False)
    tts = dv.Tts(str(tmp_path), lambda p: None, supertonic_loader=lambda d, v: None)
    assert tts.de_engine == "piper" and tts.de_voice == "de_DE-kerstin-medium"
    monkeypatch.setenv("DESKHUB_VOICE_DE_ENGINE", "bogus")
    tts = dv.Tts(str(tmp_path), lambda p: None, supertonic_loader=lambda d, v: None)
    assert tts.de_engine == "supertonic" and tts.de_voice == "F1"  # unknown engine: default
    monkeypatch.setenv("DESKHUB_VOICE_DE_ENGINE", "supertonic")
    monkeypatch.setenv("DESKHUB_VOICE_DE_VOICE", "M2")
    monkeypatch.setenv("DESKHUB_VOICE_SUPERTONIC_DIR", "/models/st")
    tts = dv.Tts(str(tmp_path), lambda p: None, supertonic_loader=lambda d, v: None)
    assert tts.de_voice == "M2" and tts.supertonic_dir == "/models/st"


def test_tts_supertonic_missing_files_fail_without_download(tmp_path):
    # The package would fetch missing files itself; the service must refuse before that.
    with pytest.raises(FileNotFoundError):
        dv.supertonic_load(str(tmp_path), "F1")


def test_weather_de_covers_every_firmware_string():
    import pathlib
    import re

    src = pathlib.Path(__file__).resolve().parents[2] / "firmware" / "main" / "weather_data.c"
    text = src.read_text(encoding="utf-8")
    body = text.split("const char *weather_text(int code)", 1)[1].split("\n}\n", 1)[0]
    firmware = re.findall(r'return "([^"]+)";', body)
    assert len(firmware) >= 20
    missing = [s for s in firmware if s not in dv.WEATHER_DE]
    assert missing == []
    assert dv.WEATHER_DE["Overcast"] == "bewölkt" and dv.WEATHER_DE["Storm with hail"] == "Gewitter mit Hagel"


def test_cond_text_de_map_and_en_lowercase():
    assert dv.cond_text("Storm with hail", "de") == "Gewitter mit Hagel"
    assert dv.cond_text("Storm with hail", "en") == "storm with hail"
    assert dv.cond_text("Mystery sky", "de") == "Mystery sky"  # unknown German: unchanged


def test_answer_413(answer_env):
    srv, fo = answer_env([])
    code, body = post(srv, "/v1/answer", b"x" * (16 * 1024 + 1))
    assert code == 413 and fo.calls == []


def test_answer_bad_json_400(answer_env):
    srv, _fo = answer_env([])
    assert post(srv, "/v1/answer", b"{nope")[0] == 400
    assert post(srv, "/v1/answer", json.dumps({"text": " "}).encode())[0] == 400


def test_answer_busy_503(answer_env):
    srv, fo = answer_env([])
    assert srv.answer_lock.acquire(blocking=False)
    try:
        code, body = ask(srv)
    finally:
        srv.answer_lock.release()
    assert code == 503 and body == {"error": "busy"} and fo.calls == []


def test_answer_does_not_block_transcribe(answer_env):
    srv, _fo = answer_env([])
    with srv.answer_lock:
        code, _ = post(srv, body=b"\0" * 6400)
    assert code == 200


def test_answers_off_404():
    srv = dv.make_server(("127.0.0.1", 0), TOKEN, FakeModel(), answers=False, tts=FakeTts())
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        assert ask(srv)[0] == 404
    finally:
        srv.shutdown()
        srv.server_close()


def test_answer_never_logs_text(answer_env, capsys):
    srv, _fo = answer_env([say("Antwortgeheimnis.")])
    ask(srv, "Fragegeheimnis ist hier?")
    err = capsys.readouterr().err
    assert "voice: answer language=de" in err
    assert "geheimnis" not in err.lower()


def test_strip_for_tts():
    assert dv.strip_for_tts("# Hi\n- **one**\n2. `two` [link](http://x) ✅🎉") == "Hi one two link"


# --- 40 s deadline across the whole answer (fake clock; the app gives up after 45 s) ---


def timed_chat(timeouts):
    def chat(cfg, messages, tools=None, timeout=dv.OLLAMA_TIMEOUT):
        timeouts.append(timeout)
        return dv.ollama_chat(cfg, messages, tools=tools, timeout=timeout)

    return chat


def test_deadline_round2_gets_rest_and_tts_skipped(answer_env, monkeypatch):
    monkeypatch.setattr(dv, "parse_timer", lambda *a, **k: None)  # LLM tool path
    clk = Clock()
    tts = FakeTts()
    timeouts = []
    steps = {1: 30.0, 2: 8.0}  # round 1 takes 30 s, round 2 8 s: 2 s left, under 3 s for TTS

    def on_call(n):
        clk.t += steps[n]

    srv, fo = answer_env([tool_call("start_timer", {"seconds": 120}), say("Timer gestartet.")],
                         tts=tts, on_call=on_call, clock=clk, chat=timed_chat(timeouts))
    code, body = ask(srv, "Stell einen Timer auf zwei Minuten", "de")
    assert code == 200 and body["timer_seconds"] == 120 and body["answer"] == "Timer gestartet."
    assert body["audio_b64"] is None and tts.calls == []
    assert timeouts == [30, pytest.approx(10.0)]  # min(40, 30), then the 10 s left


def test_deadline_no_budget_for_round2_502(answer_env, monkeypatch):
    monkeypatch.setattr(dv, "parse_timer", lambda *a, **k: None)  # LLM tool path
    clk = Clock()

    def on_call(n):
        clk.t += 39.5

    srv, fo = answer_env([tool_call("start_timer", {"seconds": 60}), say("never")],
                         on_call=on_call, clock=clk)
    code, body = ask(srv, "Set a timer for one minute", "en")
    assert code == 502 and body == {"error": "llm unavailable"}
    assert len(fo.calls) == 1
    assert not srv.answer_lock.locked()


def test_deadline_slow_ollama_times_out(answer_env, monkeypatch):
    import time

    monkeypatch.setattr(dv, "ANSWER_DEADLINE", 0.5)
    monkeypatch.setattr(dv, "MIN_ROUND_SECS", 0.1)
    srv, fo = answer_env([say("too late")], on_call=lambda n: time.sleep(2))
    t0 = time.monotonic()
    code, body = ask(srv)
    assert code == 502 and body == {"error": "llm unavailable"}
    assert time.monotonic() - t0 < 1.5


def test_answer_tts_deadline_skips_audio_and_frees_lock(answer_env, monkeypatch, capsys):
    import time
    from types import SimpleNamespace

    release = threading.Event()  # the voice blocks until the test releases it (bounded below)

    class BlockingVoice:
        def synthesize(self, text):
            release.wait(5)
            yield SimpleNamespace(audio_float_array=np.zeros(2205, dtype=np.float32),
                                  sample_rate=22050)

    tts = dv.Tts(voice_dir="/nonexistent", loader=lambda path: BlockingVoice(), de_engine="piper")
    monkeypatch.setattr(dv, "MIN_TTS_SECS", 0.0)
    clk = Clock()

    def on_call(n):
        clk.t += dv.ANSWER_DEADLINE - 0.8  # 0.8 s left at TTS time -> TTS budget 0.3 s

    srv, fo = answer_env([say("Die Antwort."), say("Zweite.")], tts=tts, on_call=on_call,
                         clock=clk)
    try:
        t0 = time.monotonic()
        code, body = ask(srv)
        assert time.monotonic() - t0 < 1.5
        assert code == 200 and body["answer"] == "Die Antwort."
        assert body["audio_b64"] is None and body["timer_seconds"] is None
        assert "voice: tts skipped: deadline" in capsys.readouterr().err
        assert not srv.answer_lock.locked()
        # the first synth still holds the Tts lock: the next request must also stay in budget
        t0 = time.monotonic()
        code, body = ask(srv)
        assert time.monotonic() - t0 < 1.5
        assert code == 200 and body["answer"] == "Zweite." and body["audio_b64"] is None
        assert not srv.answer_lock.locked()
    finally:
        release.set()


def test_weather_phrase_maps_cover_every_firmware_string():
    import pathlib
    import re

    src = pathlib.Path(__file__).resolve().parents[2] / "firmware" / "main" / "weather_data.c"
    text = src.read_text(encoding="utf-8")
    body = text.split("const char *weather_text(int code)", 1)[1].split("\n}\n", 1)[0]
    firmware = re.findall(r'return "([^"]+)";', body)
    assert len(firmware) >= 20
    assert [s for s in firmware if s not in dv.WEATHER_DE_PHRASE] == []
    assert [s for s in firmware if s not in dv.WEATHER_EN_PHRASE] == []
    assert dv.WEATHER_DE_PHRASE["Light rain"] == "regnet es{in} leicht"
    assert dv.WEATHER_EN_PHRASE["Clear"] == "it will be clear"
    assert [s for s in firmware if s not in dv.WEATHER_EN_NOW] == []
    assert dv.WEATHER_EN_NOW["Rain"] == "it's raining"


def test_weather_answer_only_now_de_en():
    ctx = {"city": "Wien", "weather": {"now": {"cond": "Clear", "temp": 4}}}
    assert dv.weather_answer(ctx, "de", "Wie ist das Wetter?") == "Gerade ist es in Wien klar, bei 4 °C."
    assert dv.weather_answer(ctx, "en", "What's the weather?") == "Right now it's clear in Wien at 4 °C."
    ctx = {"city": "Wien", "weather": {"now": {"cond": "Rain", "temp": 4}}}
    assert dv.weather_answer(ctx, "en", "What's the weather?") == "Right now it's raining in Wien at 4 °C."
    ctx = {"city": "Wien", "weather": {"now": {"cond": "Thunderstorm", "temp": 4}}}
    assert dv.weather_answer(ctx, "en", "What's the weather?") == \
        "Right now there are thunderstorms in Wien at 4 °C."


def test_weather_answer_today_fallback_cond_and_one_temperature():
    ctx = {"city": "Wien", "weather": {"now": {"cond": "Overcast", "temp": 4},
                                       "today": {"hi": 6, "lo": 2}}}
    assert dv.weather_answer(ctx, "de", "Wie ist das Wetter?") == \
        "Heute ist es in Wien bewölkt, mit einer Höchsttemperatur von 6 und einer Tiefsttemperatur von 2 °C."
    ctx = {"city": "Wien", "weather": {"today": {"hi": 6, "cond": "Clear"}}}
    assert dv.weather_answer(ctx, "de", "Wie ist das Wetter heute?") == \
        "Heute ist es in Wien klar, mit einer Höchsttemperatur von 6 °C."
    assert dv.weather_answer(ctx, "en", "What's the weather today?") == \
        "In Wien today it will be clear, with a high of 6 °C."


def test_weather_answer_city_in_tomorrow_en():
    ctx = {"city": "Wien", "weather": {"tomorrow": {"hi": 8, "lo": 3, "cond": "Light rain"}}}
    assert dv.weather_answer(ctx, "en", "What's the weather tomorrow?") == \
        "In Wien tomorrow there will be light rain, with a high of 8 and a low of 3 °C."


def test_weather_answer_unknown_cond_and_missing_fields():
    ctx = {"weather": {"tomorrow": {"hi": 8, "lo": 3, "cond": "Mystery sky"}}}
    assert dv.weather_answer(ctx, "de", "Wie wird das Wetter morgen?") == \
        "Morgen: Mystery sky, mit einer Höchsttemperatur von 8 und einer Tiefsttemperatur von 3 °C."
    assert dv.weather_answer(ctx, "en", "What's the weather tomorrow?") == \
        "Tomorrow: Mystery sky, with a high of 8 and a low of 3 °C."
    ctx = {"weather": {"today": {"hi": 6, "cond": "Mystery sky"}}}
    assert dv.weather_answer(ctx, "de", "Wie ist das Wetter heute?") == \
        "Heute: Mystery sky, mit einer Höchsttemperatur von 6 °C."
    assert dv.weather_answer({"weather": {"tomorrow": {"cond": "Rain"}}}, "de",
                             "Wie wird das Wetter morgen?") == "Morgen regnet es."
    assert dv.weather_answer({"weather": {"tomorrow": {"cond": "Rain"}}}, "en",
                             "What's the weather tomorrow?") == "Tomorrow there will be rain."
    assert dv.weather_answer({"weather": {"tomorrow": {"precip": 70}}}, "de",
                             "Wie wird das Wetter morgen?") == "Dafür habe ich keine Wetterdaten."


# --- timer fast path (no LLM), confirmation wording, TTS cache, German lexicon ---


@pytest.mark.parametrize("text,lang,want", [
    ("Stell einen Timer auf 5 Minuten", "de", 300),
    ("Timer für 5 Minuten", "de", 300),
    ("Stell einen Timer auf fünf Minuten.", "de", 300),
    ("STELL EINEN TIMER AUF 3 MINUTEN", "de", 180),
    ("Stell einen Timer auf eine Minute", "de", 60),
    ("Stell einen Timer auf einundzwanzig Sekunden", "de", 21),
    ("Timer auf fünfundzwanzig Minuten", "de", 1500),
    ("Stell einen Timer auf zwanzig Minuten", "de", 1200),
    ("Stell einen Timer auf 1 Stunde 30 Minuten", "de", 5400),
    ("Stell einen Timer auf zwei Minuten und dreißig Sekunden", "de", 150),
    ("Stell einen Timer auf eine halbe Stunde", "de", 1800),
    ("Stell einen Timer auf eineinhalb Stunden", "de", 5400),
    ("Stell einen Timer auf anderthalb Minuten", "de", 90),
    ("Stell einen Timer auf 1,5 Minuten", "de", 90),
    ("Timer 2 Std", "de", 7200),
    ("Stell den Timer auf 90 Sekunden", "de", 90),
    ("Set a timer for 5 minutes", "en", 300),
    ("set a 5 minute timer", "en", 300),
    ("Set a timer for twenty five seconds", "en", 25),
    ("Set a timer for twenty-five minutes", "en", 1500),
    ("Set a timer for one hour", "en", 3600),
    ("Timer for half an hour", "en", 1800),
    ("Set a timer for an hour and a half", "en", 5400),
    ("Set a 1.5 hour timer", "en", 5400),
    ("Set a timer for 1 hour 30 minutes", "en", 5400),
    ("Countdown 90 seconds", "en", 90),
    ("Set a timer for 2 min, please.", "en", 120),
    # negatives: the LLM path decides
    ("Wie lange läuft der Timer noch?", "de", None),
    ("Stopp den Timer", "de", None),
    ("Wie viel Zeit hat der Timer noch", "de", None),
    ("Timer stoppen", "de", None),
    ("Stell einen Timer auf 5", "de", None),
    ("Stell einen Timer auf 0 Minuten", "de", None),
    ("Stell einen Timer auf 25 Stunden", "de", None),
    ("Stell einen Timer auf -5 Minuten", "de", None),
    ("Wie wird das Wetter in 5 Minuten?", "de", None),
    ("Regnet es in 5 Minuten?", "de", None),
    ("Cancel the timer", "en", None),
    ("Set a timer for 5 minutes and cancel it", "en", None),
    ("Set a timer for minus five minutes", "en", None),
    ("Set a timer for 1-2 minutes", "en", None),
    ("Set a timer, you choose the length", "en", None),
    ("", "en", None),
    # ranges, alternatives, dash variants (hyphen, non-breaking hyphen, en dash, minus sign)
    ("Timer für zwei bis drei Minuten", "de", None),
    ("Timer zwischen 5 und 10 Minuten", "de", None),
    ("Stell einen Timer auf 5‐10 Minuten", "de", None),
    ("Stell einen Timer auf 5‑" + "10 Minuten", "de", None),
    ("Set a timer for 5-10 minutes", "en", None),
    ("Set a timer for 5 – 10 minutes", "en", None),
    ("Set a timer for 5 to 10 minutes", "en", None),
    ("Set a timer for 5 or 10 minutes", "en", None),
    ("Timer −5 Minuten", "de", None),
    ("Timer ‑5 Minuten", "de", None),
    ("Stell einen Timer auf zwei Minuten und 5", "de", None),
    ("Stell einen Timer auf zwei und drei Minuten", "de", None),
    # thousands separator is not a decimal
    ("Stell einen Timer auf 1.000 Minuten", "de", None),
    # questions and "Stell den Wecker"
    ("Timer auf 5 Minuten?", "de", None),
    ("Stell den Wecker auf 5 Minuten früher", "de", None),
    ("Ab 5 Minuten", "de", None),
    # stop / negation words
    ("Stell den 5-Minuten-Timer ab", "de", None),
    ("Timer 5 Minuten aus", "de", None),
    ("Turn off the 5 minute timer", "en", None),
    ("Stell den Timer nicht auf 5 Minuten", "de", None),
    ("Kein Timer, 5 Minuten", "de", None),
    ("Do not set a timer for 5 minutes", "en", None),
    ("Set a timer for 5 minutes, don't start yet", "en", None),
    ("Cancel the 5 minute timer", "en", None),
    ("Stop the timer 5 minutes", "en", None),
    # positives around those rules
    ("Timer fünf Minuten", "de", 300),
    ("Stell einen Timer auf zwei Minuten", "de", 120),
    ("Setz einen Timer auf 3 Minuten", "de", 180),
    ("Mach einen Timer auf 2 Minuten", "de", 120),
    ("Set a 5-minute timer", "en", 300),
    ("Start a timer for 5 minutes", "en", 300),
    ("Begin a 10 second countdown", "en", 10),
])
def test_parse_timer_table(text, lang, want):
    assert dv.parse_timer(text, lang) == want


def test_timer_confirmation_wording():
    de = dv.timer_confirmation
    assert de(300, "de") == "Timer für 5 Minuten, ab jetzt."
    assert de(60, "de") == "Timer für 1 Minute, ab jetzt."
    assert de(3600, "de") == "Timer für 1 Stunde, ab jetzt."
    assert de(90, "de") == "Timer für 1 Minute und 30 Sekunden, ab jetzt."
    assert de(5400, "de") == "Timer für 1 Stunde und 30 Minuten, ab jetzt."
    assert dv.timer_confirmation(300, "en") == "5 minute timer, starting now."
    assert dv.timer_confirmation(90, "en") == "1 minute 30 second timer, starting now."
    assert dv.timer_confirmation(3600, "en") == "1 hour timer, starting now."


def _no_llm(*_a, **_k):
    raise AssertionError("LLM must not be called")


def test_answer_timer_fast_path_never_calls_llm(monkeypatch):
    monkeypatch.setattr(dv, "ollama_chat", _no_llm)
    cfg = dv.llm_config()
    ans, secs, used = dv.answer_question(cfg, "Stell einen Timer auf 5 Minuten", "de", {},
                                         dv.Memory(), chat=_no_llm)
    assert (ans, secs, used) == ("Timer für 5 Minuten, ab jetzt.", 300, ["start_timer"])
    ans, secs, _used = dv.answer_question(cfg, "Set a timer for 90 seconds", "en", {},
                                          dv.Memory(), chat=_no_llm)
    assert (ans, secs) == ("1 minute 30 second timer, starting now.", 90)


class _Chunk:
    def __init__(self, audio):
        self.audio_float_array = audio
        self.sample_rate = 16000


class _CountingVoice:
    def __init__(self):
        self.calls = []

    def synthesize(self, text):
        self.calls.append(text)
        return [_Chunk(np.linspace(-0.2, 0.2, 1600, dtype=np.float32))]


def test_tts_cache_hit_returns_same_pcm_without_second_synth(tmp_path):
    voice = _CountingVoice()
    tts = dv.Tts(str(tmp_path), lambda path: voice, de_engine="piper")
    a = tts.synthesize("Timer für 5 Minuten, ab jetzt.", "de")
    b = tts.synthesize("Timer für 5 Minuten, ab jetzt.", "de")
    assert voice.calls == ["Timer für 5 Minuten, ab jetzt."]
    assert a[1] == b[1] and np.array_equal(a[0], b[0])
    assert dv.to_pcm16k(*a) == dv.to_pcm16k(*b)


def test_tts_cache_evicts_oldest_past_max(tmp_path):
    voice = _CountingVoice()
    tts = dv.Tts(str(tmp_path), lambda path: voice, de_engine="piper")
    for i in range(dv.TTS_CACHE_MAX + 1):
        tts.synthesize(f"Satz {i}.", "de")
    tts.synthesize("Satz 0.", "de")  # evicted: synthesized again
    assert voice.calls.count("Satz 0.") == 2
    tts.synthesize(f"Satz {dv.TTS_CACHE_MAX}.", "de")  # newest: still cached
    assert voice.calls.count(f"Satz {dv.TTS_CACHE_MAX}.") == 1


def test_timer_prewarm_fills_cache_with_speech_text(tmp_path, monkeypatch):
    monkeypatch.setattr(dv, "PREWARM_GAP_SECS", 0)  # timing only: keeps the join below short
    voice = _CountingVoice()
    tts = dv.Tts(str(tmp_path), lambda path: voice, de_engine="piper")
    dv.prewarm_timer_tts(tts).join(5)
    assert len(voice.calls) == 2 * len(dv.PREWARM_TIMER_MINUTES)
    n = len(voice.calls)
    tts.synthesize(dv.speech_text(dv.timer_confirmation(300, "de"), "de"), "de")
    assert len(voice.calls) == n


@pytest.mark.parametrize("src,want", [
    ("Timer für 5 Minuten", "Taimer für 5 Minuten"),
    ("Dein Timer läuft.", "Dein Taimer läuft."),
    ("Timers", "Taimers"),
    ("Timern", "Taimern"),
    ("TIMER", "Taimer"),
    ("Timerwert", "Timerwert"),
])
def test_speech_text_de_timer_lexicon(src, want):
    assert dv.speech_text(src, "de") == want


def test_speech_text_timer_lexicon_en_unchanged():
    assert dv.speech_text("Timer set for 5 minutes", "en") == "Timer set for 5 minutes"


def test_cancelled_synth_is_not_cached(tmp_path):
    voice = _CountingVoice()
    tts = dv.Tts(str(tmp_path), lambda path: voice, de_engine="piper")
    text = "Timer für 5 Minuten, ab jetzt."
    cancel = threading.Event()
    cancel.set()
    tts.synthesize(text, "de", cancel=cancel)
    assert tts.cache_bytes == 0 and not tts.is_cached(text, "de")
    tts.synthesize(text, "de")  # not a cache hit: synthesized again
    assert voice.calls == [text, text]
    assert tts.is_cached(text, "de")


def test_cache_capped_by_bytes(tmp_path, monkeypatch):
    monkeypatch.setattr(dv, "TTS_CACHE_MAX_BYTES", 13000)  # two 6400-byte results fit
    voice = _CountingVoice()
    tts = dv.Tts(str(tmp_path), lambda path: voice, de_engine="piper")
    for i in range(3):
        tts.synthesize(f"Satz {i}.", "de")
    assert len(tts.cache) == 2 and tts.cache_bytes <= 13000
    assert not tts.is_cached("Satz 0.", "de") and tts.is_cached("Satz 2.", "de")


def test_live_synth_gets_voice_within_one_prewarm_item(tmp_path, monkeypatch):
    import time

    monkeypatch.setattr(dv, "PREWARM_TIMER_MINUTES", (1, 2, 3))  # 6 items, 0.2 s each
    monkeypatch.setattr(dv, "PREWARM_GAP_SECS", 0)  # no gap: only the live count can yield
    starts = []

    class SlowVoice(_CountingVoice):
        def synthesize(self, text):
            starts.append((text, time.monotonic()))
            time.sleep(0.2)
            return super().synthesize(text)

    voice = SlowVoice()
    tts = dv.Tts(str(tmp_path), lambda path: voice, de_engine="piper")
    thread = dv.prewarm_timer_tts(tts)
    deadline = time.monotonic() + 5
    while not voice.calls and time.monotonic() < deadline:
        time.sleep(0.01)  # prewarm is running
    t0 = time.monotonic()
    tts.synthesize("Ein Live Satz für heute.", "de")
    live_start = next(t for text, t in starts if text == "Ein Live Satz für heute.")
    assert live_start - t0 < 0.35, "the live answer waited for more than one prewarm item"
    thread.join(10)
    assert not thread.is_alive()


def test_prewarm_waits_for_busy_voice_without_blocking(tmp_path, monkeypatch):
    import time

    monkeypatch.setattr(dv, "PREWARM_RETRY_SECS", 0.01)
    monkeypatch.setattr(dv, "PREWARM_GAP_SECS", 0)
    voice = _CountingVoice()
    tts = dv.Tts(str(tmp_path), lambda path: voice, de_engine="piper")
    tts.lock.acquire()  # a live answer holds the voice
    try:
        thread = dv.prewarm_timer_tts(tts)
        time.sleep(0.1)
        assert voice.calls == [] and thread.is_alive()  # waiting, not synthesizing
    finally:
        tts.lock.release()
    thread.join(10)
    assert not thread.is_alive()
    assert len(voice.calls) == 2 * len(dv.PREWARM_TIMER_MINUTES)


# --- streamed answers: POST /v1/answer with Accept: application/x-ndjson ---


class FakeOllamaStream:
    """Fake streaming /api/chat. Each POST pops one script (a list of items): a dict is written
    as one NDJSON line (its message), a threading.Event is waited for (5 s at most; a timeout is
    counted in gate_timeouts), "close" drops the connection without done. A script that runs out
    ends with a done line. `finished` is set when the handler returns (also on a broken pipe)."""

    def __init__(self, scripts, delay=0.0):
        import time
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

        self.scripts = list(scripts)
        self.calls = []
        self.lines_sent = 0
        self.gate_timeouts = 0
        self.finished = threading.Event()
        fake = self

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def _line(self, model, message, done):
                out = json.dumps({"model": model, "message": message, "done": done}) + "\n"
                self.wfile.write(out.encode("utf-8"))
                self.wfile.flush()
                fake.lines_sent += 1

            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                fake.calls.append({"path": self.path, **body})
                script = fake.scripts.pop(0)
                self.send_response(200)
                self.send_header("Content-Type", "application/x-ndjson")
                self.send_header("Connection", "close")
                self.end_headers()
                self.close_connection = True
                try:
                    for item in script:
                        if isinstance(item, threading.Event):
                            if not item.wait(5):
                                fake.gate_timeouts += 1
                            continue
                        if item == "close":
                            return
                        if delay:
                            time.sleep(delay)
                        self._line(body["model"], item, False)
                    self._line(body["model"], {"role": "assistant", "content": ""}, True)
                except OSError:
                    pass
                finally:
                    fake.finished.set()

        self.srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()
        self.url = f"http://127.0.0.1:{self.srv.server_address[1]}"

    def close(self):
        self.srv.shutdown()
        self.srv.server_close()


@pytest.fixture
def stream_env():
    made = []

    def make(scripts, tts=None, delay=0.0, url=None, memory=None, chat_stream=None):
        fo = FakeOllamaStream(scripts, delay)
        llm = {"url": url or fo.url, "model": "qwen2.5:3b", "keep_alive": "30m"}
        extra = {"chat_stream": chat_stream} if chat_stream is not None else {}
        srv = dv.make_server(("127.0.0.1", 0), TOKEN, FakeModel(), llm=llm,
                             tts=tts or FakeTts(), memory=memory, **extra)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        made.append((srv, fo))
        return srv, fo

    yield make
    for srv, fo in made:
        srv.shutdown()
        srv.server_close()
        fo.close()


def stream_ask(srv, text, language="de", context=None, on_line=None):
    """POST /v1/answer like the app. Returns (status, response headers, lines). A JSON reply
    comes back as one line. on_line(obj) returning True closes the connection early."""
    import http.client

    conn = http.client.HTTPConnection("127.0.0.1", srv.server_address[1], timeout=10)
    body = json.dumps({"text": text, "language": language, "context": context}).encode()
    conn.request("POST", "/v1/answer", body=body, headers={
        "Authorization": "Bearer " + TOKEN, "Content-Type": "application/json",
        "Accept": "application/x-ndjson"})
    resp = conn.getresponse()
    headers = dict(resp.getheaders())
    lines = []
    if headers.get("Content-Type") != "application/x-ndjson":
        lines.append(json.loads(resp.read().decode("utf-8")))
    else:
        while True:
            raw = resp.readline()
            if not raw:
                break
            obj = json.loads(raw.decode("utf-8"))
            lines.append(obj)
            if on_line is not None and on_line(obj):
                break
    conn.close()
    return resp.status, headers, lines


NDJSON = "application/x-ndjson"
KATZEN = "Erzähl mir etwas über Katzen bitte"


def test_stream_timer_fast_path_no_llm(stream_env):
    srv, fo = stream_env([])
    status, headers, lines = stream_ask(srv, "Set a timer for two minutes", "en")
    assert status == 200 and headers["Content-Type"] == NDJSON
    assert headers["Transfer-Encoding"] == "chunked"
    assert lines[-1] == {"answer": dv.timer_confirmation(120, "en"), "language": "en", "timer_seconds": 120}
    assert len(lines) >= 2 and all(set(x) == {"audio_b64"} for x in lines[:-1])
    assert fo.calls == []


def test_stream_weather_fast_path_no_llm(stream_env):
    srv, fo = stream_env([])
    q = "Wie wird das Wetter heute?"
    status, _h, lines = stream_ask(srv, q, "de", BOARD_CTX)
    assert status == 200
    assert lines[-1]["answer"] == dv.weather_answer(BOARD_CTX, "de", q)
    assert lines[-1]["timer_seconds"] is None and fo.calls == []


def test_stream_first_audio_sent_before_llm_finishes(stream_env):
    import base64

    gate = threading.Event()
    script = [{"role": "assistant", "content": "Heute ist es sehr kalt, morgen wird es wärmer. "},
              gate, {"role": "assistant", "content": "Bis bald dann."}]
    srv, fo = stream_env([script])

    def on_line(obj):
        if "audio_b64" in obj:
            gate.set()  # the LLM may go on only once the first clip arrived
        return False

    status, _h, lines = stream_ask(srv, KATZEN, on_line=on_line)
    assert fo.gate_timeouts == 0, "first audio line came only after the LLM finished"
    audio = [x for x in lines if "audio_b64" in x]
    assert len(audio) == 3
    assert lines[-1] == {"answer": "Heute ist es sehr kalt, morgen wird es wärmer. Bis bald dann.",
                         "language": "de", "timer_seconds": None}
    assert fo.calls[0]["stream"] is True and fo.calls[0]["tools"]
    pcm = [base64.b64decode(x["audio_b64"]) for x in audio]
    assert len(pcm[1]) > len(pcm[0])  # later clips carry the pause before them


def test_stream_tool_call_round_two_without_tools(stream_env, monkeypatch):
    monkeypatch.setattr(dv, "parse_timer", lambda *a, **k: None)  # LLM tool path
    srv, fo = stream_env([
        [{"role": "assistant", "content": "",
          "tool_calls": [{"function": {"name": "start_timer", "arguments": {"seconds": 120}}}]}],
        [{"role": "assistant", "content": "Timer for two minutes started."}],
    ])
    status, _h, lines = stream_ask(srv, "Set a timer for two minutes", "en")
    assert status == 200
    assert lines[-1] == {"answer": "Timer for two minutes started.", "language": "en", "timer_seconds": 120}
    assert len([x for x in lines if "audio_b64" in x]) == 1
    assert len(fo.calls) == 2 and "tools" not in fo.calls[1]
    assert fo.calls[1]["messages"][-1]["role"] == "tool"


def test_stream_error_line_after_audio_started(stream_env):
    srv, fo = stream_env([[{"role": "assistant", "content": "Heute ist es sehr kalt, morgen wird es wärmer. "},
                           "close"]])
    status, headers, lines = stream_ask(srv, KATZEN)
    assert status == 200 and headers["Content-Type"] == NDJSON
    assert [set(x) for x in lines[:2]] == [{"audio_b64"}, {"audio_b64"}]
    assert lines[2] == {"error": "llm unavailable"} and len(lines) == 3


def test_stream_llm_down_before_text_is_plain_json_502(stream_env):
    srv, fo = stream_env([], url=f"http://127.0.0.1:{free_port()}")
    status, headers, lines = stream_ask(srv, KATZEN)
    assert status == 502 and headers["Content-Type"] == "application/json; charset=utf-8"
    assert lines == [{"error": "llm unavailable"}]


def test_stream_client_disconnect_stops_llm_stream(stream_env):
    script = [{"role": "assistant", "content": "Dies ist ein Satz mit vielen Wörtern. "}] * 300
    srv, fo = stream_env([script], delay=0.02)
    status, _h, lines = stream_ask(srv, KATZEN, on_line=lambda x: "audio_b64" in x)
    assert len(lines) == 1
    assert fo.finished.wait(5), "the Ollama stream kept running after the client left"
    assert fo.lines_sent < 300


def test_stream_setup_error_releases_answer_lock(stream_env, monkeypatch):
    srv, fo = stream_env([])
    real = dv.resolve_language

    def broken(*a, **k):
        raise RuntimeError("setup broke")

    monkeypatch.setattr(dv, "resolve_language", broken)
    status, _h, lines = stream_ask(srv, "Set a timer for two minutes", "en")
    assert status == 500 and lines == [{"error": "answer failed"}]
    monkeypatch.setattr(dv, "resolve_language", real)
    status, _h, lines = stream_ask(srv, "Set a timer for two minutes", "en")
    assert status == 200, "answer_lock stayed held after the setup error"


class BlockingTts:
    """Synth that waits until its cancel event is set (or 5 s) and records whether it was."""

    def __init__(self):
        self.started = threading.Event()
        self.done = threading.Event()
        self.saw = None

    def synthesize(self, text, lang, lock_timeout=None, cancel=None):
        self.started.set()
        self.saw = cancel.wait(5)
        self.done.set()
        return np.zeros(1600, np.float32), 16000


def test_stream_client_disconnect_cancels_running_synth(stream_env):
    import http.client

    tts = BlockingTts()
    srv, fo = stream_env([[{"role": "assistant", "content": "Heute ist es sehr kalt, morgen wird es wärmer. "}]],
                         tts=tts)
    conn = http.client.HTTPConnection("127.0.0.1", srv.server_address[1], timeout=10)
    body = json.dumps({"text": KATZEN, "language": "de", "context": None}).encode()
    conn.request("POST", "/v1/answer", body=body, headers={
        "Authorization": "Bearer " + TOKEN, "Content-Type": "application/json",
        "Accept": "application/x-ndjson"})
    assert tts.started.wait(5), "synth never started"
    conn.close()  # the client leaves while the synth is running
    assert tts.done.wait(5), "synth was not cancelled"
    assert tts.saw is True


class StuckStream:
    """Chat stream that produces nothing until released (the LLM went silent)."""

    def __init__(self):
        self.release = threading.Event()

    def __call__(self, cfg, messages, **kw):
        self.release.wait(10)
        yield {"role": "assistant", "content": "Hallo."}


def test_stream_silent_llm_ends_at_deadline_with_plain_error(stream_env, monkeypatch):
    monkeypatch.setattr(dv, "ANSWER_DEADLINE", 2)  # round budget ~2 s; consumer waits deadline + 1 s
    stuck = StuckStream()
    srv, fo = stream_env([], chat_stream=stuck)
    try:
        status, headers, lines = stream_ask(srv, KATZEN)
    finally:
        stuck.release.set()
    assert status == 502 and lines == [{"error": "llm unavailable"}]


class Boom(BaseException):
    pass


def boom_stream(cfg, messages, **kw):
    raise Boom()


@pytest.mark.filterwarnings("ignore::pytest.PytestUnhandledThreadExceptionWarning")  # the thread dies on purpose
def test_stream_producer_end_sentinel_even_on_base_exception(stream_env):
    srv, fo = stream_env([], chat_stream=boom_stream)
    status, headers, lines = stream_ask(srv, KATZEN)
    assert status == 500 and lines == [{"error": "answer failed"}]


def test_stream_text_before_tool_call_is_spoken_and_kept(stream_env, monkeypatch):
    monkeypatch.setattr(dv, "parse_timer", lambda *a, **k: None)  # LLM tool path
    mem = dv.Memory()
    tts = FakeTts()
    srv, fo = stream_env([
        [{"role": "assistant", "content": "Ich starte den Timer für zwei Minuten. "},
         {"role": "assistant", "content": "",
          "tool_calls": [{"function": {"name": "start_timer", "arguments": {"seconds": 120}}}]}],
        [{"role": "assistant", "content": "Der Timer läuft jetzt."}],
    ], tts=tts, memory=mem)
    status, _h, lines = stream_ask(srv, "Set a timer for two minutes", "de")
    assert status == 200
    full = "Ich starte den Timer für zwei Minuten. Der Timer läuft jetzt."
    assert lines[-1] == {"answer": full, "language": "de", "timer_seconds": 120}
    assert len([x for x in lines if "audio_b64" in x]) == 2
    assert [c[0].startswith("Ich starte") for c in tts.calls] == [True, False]
    assert mem.history("de") == [("Set a timer for two minutes", full)]


def test_stream_disconnect_frees_answer_lock_while_llm_is_stuck(stream_env):
    release = threading.Event()

    def stuck(cfg, messages, **kw):
        yield {"role": "assistant", "content": "Heute ist es sehr kalt, morgen wird es wärmer. "}
        release.wait(10)  # the LLM goes silent after the first sentence
        yield {"role": "assistant", "content": "Bis bald dann."}

    srv, fo = stream_env([], chat_stream=stuck)
    try:
        _status, _h, lines = stream_ask(srv, KATZEN, on_line=lambda x: "audio_b64" in x)
        assert len(lines) == 1
        assert srv.answer_lock.acquire(timeout=2), "answer_lock held while the LLM is stuck"
        srv.answer_lock.release()
    finally:
        release.set()


def test_stream_cancelled_end_sends_no_result_and_frees_lock(stream_env, monkeypatch):
    proceed = threading.Event()

    def cancelled(llm, text, lang, ctx, memory, chat_stream, deadline, clock, result, cancel):
        yield "Heute ist es sehr kalt."
        proceed.wait(5)
        cancel.set()  # the client left after the piece: the answer ends without a result
        return

    def on_line(obj):
        if "audio_b64" in obj:
            proceed.set()
        return False

    monkeypatch.setattr(dv, "answer_stream", cancelled)
    srv, fo = stream_env([])
    status, _h, lines = stream_ask(srv, KATZEN, on_line=on_line)
    assert status == 200
    assert lines and all(set(x) == {"audio_b64"} for x in lines), "no error or answer line after cancel"
    assert srv.answer_lock.acquire(timeout=2)
    srv.answer_lock.release()


class PiperLike:
    """English voice stand-in: 0.3 s silence before and after a smooth 300 Hz tone (like Piper's
    own lead and trail), 22050 Hz."""

    def voice_key(self, lang):
        return ("piper", "en_US-lessac-high")

    def synthesize(self, text, lang, lock_timeout=None, cancel=None):
        rate = 22050
        n = int(0.5 * rate)
        t = np.arange(n) / rate
        tone = (0.1 * np.sin(np.pi * np.arange(n) / n) * np.sin(2 * np.pi * 300 * t)).astype(np.float32)
        wav = np.concatenate([np.zeros(int(0.3 * rate), np.float32), tone,
                              np.zeros(int(0.3 * rate), np.float32)])
        return wav, rate


def test_stream_piper_sentence_gap_is_pause_not_clip_silence(stream_env):
    import base64

    srv, fo = stream_env([[{"role": "assistant", "content": "Hello my dear friend. Good morning to you all."}]],
                         tts=PiperLike())
    status, _h, lines = stream_ask(srv, KATZEN, language="en")
    audio = [np.frombuffer(base64.b64decode(x["audio_b64"]), "<i2") for x in lines if "audio_b64" in x]
    assert len(audio) == 2
    first, second = audio
    last_speech = np.flatnonzero(np.abs(first) > 50)[-1]
    first_speech = np.flatnonzero(np.abs(second) > 50)[0]
    gap = (len(first) - 1 - last_speech) + first_speech  # samples of silence between the speech
    assert abs(gap / 16000 - dv.PAUSE_SENTENCE) <= 0.03, gap / 16000


class UnevenTts:
    """Voice stand-in with uneven silence: 0.2 s lead, 0.05 s trail, a 440 Hz tone, 22050 Hz."""

    def synthesize(self, text, lang, lock_timeout=None, cancel=None):
        rate = 22050
        tone = (0.3 * np.sin(2 * np.pi * 440 * np.arange(int(0.5 * rate)) / rate)).astype(np.float32)
        wav = np.concatenate([np.zeros(int(0.2 * rate), np.float32), tone,
                              np.zeros(int(0.05 * rate), np.float32)])
        return wav, rate


def test_stream_boundary_silence_matches_pause_for_any_clip_lead_and_trail(stream_env):
    import base64

    srv, fo = stream_env([[{"role": "assistant",
                            "content": "Hello my dear friend. Good morning to you all, my friend."}]],
                         tts=UnevenTts())
    status, _h, lines = stream_ask(srv, KATZEN, language="en")
    clips = [np.frombuffer(base64.b64decode(x["audio_b64"]), "<i2") for x in lines if "audio_b64" in x]
    assert len(clips) == 3
    gaps = []
    for a, b in zip(clips, clips[1:]):
        last = np.flatnonzero(np.abs(a.astype(np.int32)) > 300)[-1]
        first = np.flatnonzero(np.abs(b.astype(np.int32)) > 300)[0]
        gaps.append(((len(a) - 1 - last) + first) / 16000)
    assert abs(gaps[0] - dv.PAUSE_SENTENCE) <= 0.03, gaps  # after "friend."
    assert abs(gaps[1] - dv.PAUSE_CLAUSE) <= 0.03, gaps    # after "all,"


def test_loudness_first_clip_sets_gain_later_clips_scaled_only_when_over():
    loud = dv.Loudness()
    assert loud.pcm(np.zeros(100, np.float32)) == b"" and loud.gain is None  # silence: no gain yet
    first = np.full(1600, 0.2, np.float32)  # gain 0.5 / 0.2
    p1 = np.frombuffer(loud.pcm(first), "<i2")
    assert abs(int(p1.max()) - round(0.5 * 32767)) <= 1
    quiet = np.full(1600, 0.1, np.float32)  # 0.25 after the gain: not raised to TTS_PEAK
    p2 = np.frombuffer(loud.pcm(quiet), "<i2")
    assert abs(int(p2.max()) - round(0.25 * 32767)) <= 1
    hot = np.full(1600, 0.4, np.float32)  # 1.0 after the gain: scaled down to TTS_PEAK
    p3 = np.frombuffer(loud.pcm(hot), "<i2")
    assert abs(int(p3.max()) - round(0.5 * 32767)) <= 1


def test_cutter_cuts_only_after_three_words_and_not_at_text_end():
    c = dv._Cutter()
    assert c.feed("Ja. ") == []  # one word before the cut: wait
    assert c.feed("Heute ist es 12.") == []  # a cut at the end may be "12.5": wait
    assert c.feed("5 Grad heute. ") == ["Ja. Heute ist es 12.5 Grad heute."]
    assert c.flush() == []
    c2 = dv._Cutter()
    assert c2.feed("Ein Satz ohne Ende") == []
    assert c2.flush() == ["Ein Satz ohne Ende"]


# --- /v1/boardlog ---

def post_boardlog(srv, body=b"", token=TOKEN):
    url = f"http://127.0.0.1:{srv.server_address[1]}/v1/boardlog"
    h = {"Content-Type": "application/json"}
    if token:
        h["Authorization"] = "Bearer " + token
    req = urllib.request.Request(url, data=body, headers=h, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=5) as r:
            return r.status, r.read()
    except urllib.error.HTTPError as e:
        return e.code, e.read()


@pytest.fixture
def boardlog_srv(tmp_path):
    srv = dv.make_server(("127.0.0.1", 0), TOKEN, FakeModel(), FakeDetector(), ["de", "en"],
                         boardlog_dir=str(tmp_path / "boardlog"))
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield srv
    srv.shutdown()
    srv.server_close()


def test_boardlog_401_writes_nothing(boardlog_srv, tmp_path):
    body = json.dumps({"lines": ["secret"], "from": 0}).encode()
    code, _ = post_boardlog(boardlog_srv, body, token="nope")
    assert code == 401
    assert not (tmp_path / "boardlog").exists()


def test_boardlog_append_stamps_and_cleans(boardlog_srv, tmp_path, capsys):
    body = json.dumps({"lines": ["boot ok", "x\ty\x07z"], "from": 0}).encode()
    code, raw = post_boardlog(boardlog_srv, body)
    assert code == 204 and raw == b""
    code, _ = post_boardlog(boardlog_srv, json.dumps({"lines": ["next"], "from": 2}).encode())
    assert code == 204
    lines = (tmp_path / "boardlog" / "board.log").read_text(encoding="utf-8").splitlines()
    assert len(lines) == 3
    assert all(re.match(r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ ", l) for l in lines)
    assert [l.split(" ", 1)[1] for l in lines] == ["boot ok", "x y z", "next"]
    # Line content never reaches the journal (stderr): only the request line and sizes.
    err = capsys.readouterr().err
    assert "boot ok" not in err and "next" not in err
    assert "POST /v1/boardlog 204" in err


def test_boardlog_bad_bodies_are_400(boardlog_srv):
    for body in (
        b"not json",
        b"[]",
        json.dumps({"lines": "text", "from": 0}).encode(),
        json.dumps({"lines": [1], "from": 0}).encode(),
        json.dumps({"lines": []}).encode(),
        json.dumps({"lines": [], "from": -1}).encode(),
        json.dumps({"lines": [], "from": True}).encode(),
    ):
        code, raw = post_boardlog(boardlog_srv, body)
        assert code == 400, body
        assert json.loads(raw)["error"]


def test_boardlog_lone_surrogate_is_replaced(boardlog_srv, tmp_path):
    # json.dumps escapes the lone surrogate; json.loads gives it back as one character.
    body = json.dumps({"lines": ["a\ud800b"], "from": 0}).encode()
    code, _ = post_boardlog(boardlog_srv, body)
    assert code == 204
    line = (tmp_path / "boardlog" / "board.log").read_text(encoding="utf-8").splitlines()[0]
    assert line.endswith(" a?b")


def test_boardlog_encode_error_is_400(boardlog_srv, monkeypatch):
    def broken(*a, **kw):
        raise ValueError("bad text")

    monkeypatch.setattr(dv, "append_boardlog", broken)
    code, raw = post_boardlog(boardlog_srv, json.dumps({"lines": ["x"], "from": 0}).encode())
    assert code == 400 and json.loads(raw) == {"error": "bad text"}


def test_boardlog_body_cap(boardlog_srv):
    code, raw = post_boardlog(boardlog_srv, b" " * (dv.BOARDLOG_MAX_BODY + 1))
    assert code == 413 and json.loads(raw) == {"error": "too large"}


def test_boardlog_rotates_and_cuts_long_lines(tmp_path):
    d = str(tmp_path)
    for _ in range(3):
        dv.append_boardlog(d, ["x" * 80], max_bytes=250)
    assert len((tmp_path / "board.log.1").read_text().splitlines()) == 2
    assert len((tmp_path / "board.log").read_text().splitlines()) == 1
    dv.append_boardlog(d, ["y" * 2000], max_bytes=10_000)
    last = (tmp_path / "board.log").read_text().splitlines()[-1]
    assert len(last.split(" ", 1)[1]) == dv.BOARDLOG_LINE_MAX


def test_boardlog_default_dir(monkeypatch, tmp_path):
    monkeypatch.setenv("DESKHUB_VOICE_STATE_DIR", str(tmp_path))
    assert dv.default_boardlog_dir() == str(tmp_path / "boardlog")
    monkeypatch.delenv("DESKHUB_VOICE_STATE_DIR")
    assert dv.default_boardlog_dir() == "/var/lib/deskhub-voice/boardlog"


@pytest.mark.parametrize("text, want", [
    ("Computer, wie spät ist es?", "wie spät ist es?"),
    ("Computer, Computer, Computer.", ""),
    ("Computer", ""),
    ("  Computer!  ", ""),
    ("Computer, Computer, wetter?", "wetter?"),
    ("Komputer, öffne den Timer", "öffne den Timer"),
    ("Kompjuter. Wie spät?", "Wie spät?"),
    ("Computa, Computa spiel Musik", "spiel Musik"),
    ("Compjuter … wie viel Uhr?", "wie viel Uhr?"),
    ("Komputer: wie spät?", "wie spät?"),
    ("Computer — wie spät?", "wie spät?"),
    ("Computer-Spiel starten", "Computer-Spiel starten"),
    ("Computer's Zeit", "Computer's Zeit"),
    ("\"Computer\", wie spät ist es?", "wie spät ist es?"),
    ("COMPUTER, what time is it?", "what time is it?"),
    ("Mein Computer ist langsam", "Mein Computer ist langsam"),
    ("wie spät ist es? Computer", "wie spät ist es? Computer"),
    ("Computerwissenschaft ist toll", "Computerwissenschaft ist toll"),
    ("Hallo", "Hallo"),
    ("", ""),
])
def test_strip_wake_word(text, want):
    assert dv.strip_wake_word(text) == want


class WakeModel:
    def __init__(self, text):
        self.text = text

    def transcribe(self, audio, **kw):
        return iter([Seg(self.text)]), None


@pytest.mark.parametrize("spoken, want", [
    ("Computer, Computer, Computer.", ""),
    ("Computer, wie spät ist es?", "wie spät ist es?"),
    ("Mein Computer ist langsam", "Mein Computer ist langsam"),
])
def test_transcribe_strips_wake_word(monkeypatch, spoken, want):
    monkeypatch.delenv("DESKHUB_VOICE_LANGS", raising=False)
    srv = dv.make_server(("127.0.0.1", 0), TOKEN, WakeModel(spoken), None, ["en"])
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        code, body = post(srv, body=b"\x10\x00" * 32000)
    finally:
        srv.shutdown()
        srv.server_close()
    assert code == 200
    assert body == {"text": want, "language": "en"}


def test_transcribe_debug_keeps_raw_text(monkeypatch, tmp_path):
    monkeypatch.delenv("DESKHUB_VOICE_LANGS", raising=False)
    srv = dv.make_server(("127.0.0.1", 0), TOKEN, WakeModel("Computer, wie spät ist es?"),
                         None, ["en"], str(tmp_path))
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        code, body = post(srv, body=b"\x10\x00" * 32000)
    finally:
        srv.shutdown()
        srv.server_close()
    assert code == 200 and body["text"] == "wie spät ist es?"
    saved = [p for p in tmp_path.iterdir() if p.suffix == ".json"]
    assert saved and "Computer, wie spät ist es?" in saved[0].read_text(encoding="utf-8")
