import json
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

    def synthesize(self, text, lang, lock_timeout=None):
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
    assert [t["function"]["name"] for t in c["tools"]] == ["start_timer", "get_weather"]
    sys_prompt = c["messages"][0]["content"]
    assert c["messages"][0]["role"] == "system" and "German" in sys_prompt
    assert "Wien" in sys_prompt and "Tuesday" in sys_prompt and "2026-12-01 10:00" in sys_prompt
    assert c["messages"][-1] == {"role": "user", "content": "Wie spät ist es jetzt bitte?"}
    assert tts.calls == [("Es ist zehn Uhr.", "de")]


def test_answer_start_timer(answer_env):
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


def test_answer_get_weather(answer_env):
    ctx = {"weather": {"now": "3 °C cloudy", "tomorrow": "5 °C, rain, 80 %"}}
    srv, fo = answer_env([tool_call("get_weather", {"day": "tomorrow"}), say("Morgen regnet es bei 5 Grad.")])
    code, body = ask(srv, "Wie wird das Wetter morgen?", "de", ctx)
    assert code == 200 and body["answer"] == "Morgen regnet es bei 5 Grad." and body["timer_seconds"] is None
    tool_msg = fo.calls[1]["messages"][-1]
    assert json.loads(tool_msg["content"]) == {"day": "tomorrow", "weather": "5 °C, rain, 80 %"}


def test_get_weather_missing_and_unknown_tool():
    assert dv.run_tool("get_weather", {"day": "today"}, {"weather": {"now": "x"}}) == ({"error": "no weather data"}, None)
    assert dv.run_tool("get_weather", {"day": "now"}, None) == ({"error": "no weather data"}, None)
    assert "error" in dv.run_tool("get_weather", {"day": "monday"}, {"weather": {"monday": "x"}})[0]
    res, t = dv.run_tool("delete_everything", {}, None)
    assert "error" in res and t is None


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

    tts = dv.Tts(str(tmp_path), loader)
    audio, rate = tts.synthesize("Hallo", "de")
    assert rate == 22050 and len(audio) == 200
    tts.synthesize("Hello", "en")
    tts.synthesize("Bonjour", "fr")
    tts.synthesize("Nochmal", "de")
    assert loaded == [str(tmp_path / "de_DE-thorsten-medium.onnx"),
                      str(tmp_path / "en_US-lessac-medium.onnx")]  # lazy, once per voice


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


def test_to_pcm16k_clamps():
    pcm = dv.to_pcm16k(np.array([2.0, -2.0, 0.0], dtype=np.float32), 16000)
    assert list(np.frombuffer(pcm, dtype="<i2")) == [32767, -32767, 0]
    assert dv.to_pcm16k(np.zeros(0, dtype=np.float32), 22050) == b""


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


def test_deadline_round2_gets_rest_and_tts_skipped(answer_env):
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


def test_deadline_no_budget_for_round2_502(answer_env):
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

    tts = dv.Tts(voice_dir="/nonexistent", loader=lambda path: BlockingVoice())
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
