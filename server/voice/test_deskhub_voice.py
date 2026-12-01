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
