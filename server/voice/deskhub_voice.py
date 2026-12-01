"""deskhub voice service: short German or English PCM recording -> text, question -> answer.

Backend: faster-whisper on the CPU, or a local whisper.cpp whisper-server (GPU) when
DESKHUB_VOICE_WHISPER_URL is set, with the CPU path as fallback.
Answers: local Ollama chat model with timer/weather tools, spoken by Piper.

LAN-only plain HTTP. POST /v1/transcribe with raw s16le 16 kHz mono PCM;
POST /v1/answer with JSON {text, language, context}.
"""
import base64
import hmac
import io
import json
import os
import re
import secrets
import sys
import threading
import time
import urllib.request
import wave
from collections import deque
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import numpy as np

MAX_BODY = 400_000
MIN_BODY = 3200
READ_TIMEOUT = 15
DEBUG_KEEP_SECS = 24 * 3600
DEBUG_NAME = re.compile(r"^\d{8}T\d{6}Z-[0-9a-f]{4}\.(wav|json)$")


def pcm_to_float32(data: bytes) -> np.ndarray:
    if len(data) % 2:
        data = data[:-1]
    if not data:
        return np.zeros(0, dtype=np.float32)
    return np.frombuffer(data, dtype="<i2").astype(np.float32) / 32768.0


SETTLE_SAMPLES = 800  # 50 ms: mic power-up pop
TARGET_PEAK = 0.9
MAX_GAIN = 20.0


def prepare_audio(audio: np.ndarray) -> np.ndarray:
    """Drop the first 50 ms (mic pop), then peak-normalize to 0.9 (99.9th percentile of |x|).

    Gain is capped at 20x; never attenuates unless the peak is above the target.
    Empty or silent input is returned unchanged.
    """
    if len(audio) > SETTLE_SAMPLES:
        audio = audio[SETTLE_SAMPLES:]
    if len(audio) == 0:
        return audio
    peak = float(np.percentile(np.abs(audio), 99.9))
    if peak <= 1e-6:
        return audio
    gain = min(TARGET_PEAK / peak, MAX_GAIN)
    if gain == 1.0:
        return audio
    return np.clip(audio * gain, -1.0, 1.0).astype(np.float32)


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


def transcribe(model, audio, langs=None, detector=None, info=None):
    """Return (text, language). With several langs a small detector model picks one.

    If info is a dict it is filled with detector probabilities and timings (debug only).
    """
    langs = langs or ["de"]
    t0 = time.monotonic()
    all_probs = None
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
    if info is not None:
        probs = [(l, float(p)) for l, p in (all_probs or [])]
        info["probs_allowed"] = {l: round(p, 4) for l, p in probs if l in langs}
        info["probs_top3"] = {
            l: round(p, 4) for l, p in sorted(probs, key=lambda x: -x[1])[:3]
        }
        info["detect_ms"] = int((t1 - t0) * 1000)
        info["total_ms"] = int((time.monotonic() - t0) * 1000)
    print(
        f"voice: language={picked} detect_ms={int((t1 - t0) * 1000)} "
        f"ms={int((time.monotonic() - t0) * 1000)}",
        file=sys.stderr,
        flush=True,
    )
    return text, picked


WHISPER_TIMEOUT = 10  # a call takes ~3.3 s; two GPU calls + CPU fallback must fit the app's 60 s
SPAN_PRE = 3200   # 0.2 s kept before the first speech
SPAN_POST = 4800  # 0.3 s kept after the last speech
# whisper-server's verbose_json "language" is the full name (whisper_lang_str_full), not the code.
# Table from whisper.cpp v1.9.6 src/whisper.cpp g_lang.
WHISPER_LANG_NAMES = (
    "english=en,chinese=zh,german=de,spanish=es,russian=ru,korean=ko,french=fr,"
    "japanese=ja,portuguese=pt,turkish=tr,polish=pl,catalan=ca,dutch=nl,arabic=ar,"
    "swedish=sv,italian=it,indonesian=id,hindi=hi,finnish=fi,vietnamese=vi,hebrew=he,"
    "ukrainian=uk,greek=el,malay=ms,czech=cs,romanian=ro,danish=da,hungarian=hu,tamil=ta,"
    "norwegian=no,thai=th,urdu=ur,croatian=hr,bulgarian=bg,lithuanian=lt,latin=la,"
    "maori=mi,malayalam=ml,welsh=cy,slovak=sk,telugu=te,persian=fa,latvian=lv,bengali=bn,"
    "serbian=sr,azerbaijani=az,slovenian=sl,kannada=kn,estonian=et,macedonian=mk,"
    "breton=br,basque=eu,icelandic=is,armenian=hy,nepali=ne,mongolian=mn,bosnian=bs,"
    "kazakh=kk,albanian=sq,swahili=sw,galician=gl,marathi=mr,punjabi=pa,sinhala=si,"
    "khmer=km,shona=sn,yoruba=yo,somali=so,afrikaans=af,occitan=oc,georgian=ka,"
    "belarusian=be,tajik=tg,sindhi=sd,gujarati=gu,amharic=am,yiddish=yi,lao=lo,uzbek=uz,"
    "faroese=fo,haitian creole=ht,pashto=ps,turkmen=tk,nynorsk=nn,maltese=mt,sanskrit=sa,"
    "luxembourgish=lb,myanmar=my,tibetan=bo,tagalog=tl,malagasy=mg,assamese=as,tatar=tt,"
    "hawaiian=haw,lingala=ln,hausa=ha,bashkir=ba,javanese=jw,sundanese=su,cantonese=yue"
)
LANG_CODE = dict(x.split("=") for x in WHISPER_LANG_NAMES.split(","))


def lang_code(lang: str) -> str:
    """'english' -> 'en'; a code passes through; anything else stays as given (not allowed)."""
    lang = lang.strip().lower()
    return LANG_CODE.get(lang, lang)


def speech_timestamps(audio):
    """Silero VAD (faster-whisper, onnx only, no Whisper model): list of {"start","end"} samples."""
    from faster_whisper.vad import get_speech_timestamps

    return get_speech_timestamps(audio)


def to_wav(audio) -> bytes:
    """Float [-1, 1] mono 16 kHz -> in-memory s16 WAV."""
    pcm = (np.clip(audio, -1.0, 1.0) * 32767.0).astype("<i2").tobytes()
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(16000)
        w.writeframes(pcm)
    return buf.getvalue()


def multipart(fields: dict, wav: bytes):
    """Return (body, content_type) for a form with the given text fields plus file=<wav>."""
    boundary = "----deskhub" + secrets.token_hex(16)
    parts = []
    for name, value in fields.items():
        parts.append(
            f'--{boundary}\r\nContent-Disposition: form-data; name="{name}"\r\n\r\n{value}\r\n'.encode()
        )
    parts.append(
        f'--{boundary}\r\nContent-Disposition: form-data; name="file"; filename="audio.wav"\r\n'
        "Content-Type: audio/wav\r\n\r\n".encode()
        + wav
        + b"\r\n"
    )
    parts.append(f"--{boundary}--\r\n".encode())
    return b"".join(parts), "multipart/form-data; boundary=" + boundary


def whisper_post(url, wav: bytes, language: str):
    """POST to whisper-server /inference (verbose_json). Return (language code, text).

    Raises OSError (connection, timeout, non-200 via HTTPError) or ValueError (bad JSON/shape).
    """
    body, ctype = multipart(
        {"response_format": "verbose_json", "language": language, "temperature": "0.0"}, wav
    )
    req = urllib.request.Request(
        url.rstrip("/") + "/inference", data=body, headers={"Content-Type": ctype}, method="POST"
    )
    with urllib.request.urlopen(req, timeout=WHISPER_TIMEOUT) as r:
        if r.status != 200:
            raise ValueError("status")
        res = json.loads(r.read().decode("utf-8"))
    if not isinstance(res, dict) or "error" in res:
        raise ValueError("error response")
    lang = res.get("language")
    segs = res.get("segments")
    if isinstance(segs, list) and segs:
        text = " ".join(str(s.get("text", "")).strip() for s in segs)
    else:
        text = res.get("text")
    if not isinstance(lang, str) or not isinstance(text, str):
        raise ValueError("shape")
    return lang_code(lang), text.strip()


def transcribe_gpu(url, audio, langs, info=None):
    """Silence gate (VAD), then whisper-server with language=auto; retry in langs[0] if the
    detected language is not allowed. Return (text, language). Errors propagate (caller falls back).
    """
    t0 = time.monotonic()
    ts = speech_timestamps(audio)
    t1 = time.monotonic()
    calls = 0
    if not ts:
        text, lang = "", langs[0]
    else:
        start = max(0, int(ts[0]["start"]) - SPAN_PRE)
        end = min(len(audio), int(ts[-1]["end"]) + SPAN_POST)
        wav = to_wav(audio[start:end])
        lang, text = whisper_post(url, wav, "auto")
        calls = 1
        if lang not in langs:
            _l, text = whisper_post(url, wav, langs[0])
            lang = langs[0]
            calls = 2
    t2 = time.monotonic()
    if info is not None:
        info["vad_ms"] = int((t1 - t0) * 1000)
        info["gpu_ms"] = int((t2 - t1) * 1000)
        info["gpu_calls"] = calls
        info["total_ms"] = int((t2 - t0) * 1000)
    print(
        f"voice: backend=gpu language={lang} calls={calls} vad_ms={int((t1 - t0) * 1000)} "
        f"ms={int((t2 - t0) * 1000)}",
        file=sys.stderr,
        flush=True,
    )
    return text, lang


def prune_debug(dirpath, now=None) -> None:
    cutoff = (time.time() if now is None else now) - DEBUG_KEEP_SECS
    for name in os.listdir(dirpath):
        if not DEBUG_NAME.match(name):
            continue
        path = os.path.join(dirpath, name)
        try:
            if os.stat(path).st_mtime < cutoff:
                os.remove(path)
        except OSError:
            pass


def prune_loop(dirpath, interval=3600) -> None:
    """Prune once now, then every interval seconds (daemon thread), so 24 h holds without traffic."""
    def run():
        while True:
            try:
                prune_debug(dirpath)
            except Exception as e:
                print(f"voice: debug prune failed: {type(e).__name__}", file=sys.stderr, flush=True)
            time.sleep(interval)

    threading.Thread(target=run, daemon=True, name="debug-prune").start()


def save_debug(dirpath, pcm: bytes, text, lang, info, total_ms=None) -> None:
    """Write <ts>-<hex>.wav + .json (mode 0600), then prune files older than 24 h."""
    os.makedirs(dirpath, mode=0o700, exist_ok=True)
    os.chmod(dirpath, 0o700)
    pcm = pcm[: len(pcm) // 2 * 2]
    stem = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ") + "-" + secrets.token_hex(2)
    wav_path = os.path.join(dirpath, stem + ".wav")
    json_path = os.path.join(dirpath, stem + ".json")
    meta = {
        "language": lang,
        "probs_allowed": info.get("probs_allowed", {}),
        "probs_top3": info.get("probs_top3", {}),
        "duration_s": round(len(pcm) / 2 / 16000, 3),
        "bytes": len(pcm),
        "detect_ms": info.get("detect_ms"),
        "total_ms": total_ms if total_ms is not None else info.get("total_ms"),
        "text": text,
    }
    for key in ("backend", "vad_ms", "gpu_ms", "gpu_calls", "gpu_error"):
        if key in info:
            meta[key] = info[key]
    fd = os.open(wav_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "wb") as f, wave.open(f, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(16000)
        w.writeframes(pcm)
    fd = os.open(json_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        json.dump(meta, f, ensure_ascii=False)
    prune_debug(dirpath)


# --- /v1/answer: local LLM answer (Ollama) + Piper speech ---

ANSWER_MAX_BODY = 16 * 1024
OLLAMA_TIMEOUT = 30
ANSWER_DEADLINE = 40  # s for the whole /v1/answer; the app gives up after 45 s
MIN_ROUND_SECS = 1.0  # less left: no Ollama round (502)
MIN_TTS_SECS = 3.0    # less left: no speech (audio null)
MEMORY_TURNS = 3
MEMORY_TTL = 300  # s
SHORT_WORDS = 3   # fewer words reuse the previous turn's language
TIMER_MAX = 86400
TTS_RATE = 16000
TTS_MAX_SECS = 15
WEATHER_DAYS = ("now", "today", "tomorrow")
PIPER_VOICES = {"de": "de_DE-thorsten-medium", "en": "en_US-lessac-medium"}

TOOLS = [
    {
        "type": "function",
        "function": {
            "name": "start_timer",
            "description": "Start a countdown timer on the desk display. Only when the user "
                           "explicitly asks for a timer.",
            "parameters": {
                "type": "object",
                "properties": {"seconds": {"type": "integer",
                                           "description": "Timer length in seconds (1-86400)"}},
                "required": ["seconds"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "get_weather",
            "description": "Get the weather at the user's location for now, today or tomorrow.",
            "parameters": {
                "type": "object",
                "properties": {"day": {"type": "string", "enum": list(WEATHER_DAYS)}},
                "required": ["day"],
            },
        },
    },
]


class LlmError(Exception):
    pass


def llm_config() -> dict:
    return {
        "url": os.environ.get("DESKHUB_VOICE_OLLAMA_URL", "http://127.0.0.1:11434"),
        "model": os.environ.get("DESKHUB_VOICE_LLM", "qwen2.5:3b"),
        "keep_alive": os.environ.get("DESKHUB_VOICE_OLLAMA_KEEP_ALIVE", "30m"),
    }


def build_system_prompt(lang, ctx) -> str:
    language = "German" if lang == "de" else "English"
    lines = [
        "You are the voice assistant of a small desk display.",
        f"Answer in {language}, the language of the question.",
        "Answer in one short sentence, at most 25 words. Your answer is spoken aloud and shown on a small screen.",
        "For weather, give only the condition and the temperatures, rounded, without percentages unless asked.",
        "Never use markdown, lists or emoji.",
        "Give the correct fact directly. Never state something and then correct it in the same answer.",
        "If you are not sure about a fact, say so instead of guessing.",
        "Only start a timer when the user explicitly asks for one.",
        "Never invent weather: use the get_weather tool for any weather question.",
    ]
    if isinstance(ctx, dict):
        for key, label in (("now", "Local date and time"), ("weekday", "Weekday"),
                           ("city", "User's city")):
            val = ctx.get(key)
            if isinstance(val, (str, int, float)) and not isinstance(val, bool) and str(val).strip():
                lines.append(f"{label}: {str(val).strip()[:80]}")
    return "\n".join(lines)


def tool_start_timer(args):
    """Return (result, timer_seconds or None)."""
    sec = args.get("seconds") if isinstance(args, dict) else None
    if isinstance(sec, float) and sec.is_integer():
        sec = int(sec)
    if isinstance(sec, str) and sec.strip().isdigit():
        sec = int(sec.strip())
    if not isinstance(sec, int) or isinstance(sec, bool) or not 1 <= sec <= TIMER_MAX:
        return {"error": f"seconds must be a whole number from 1 to {TIMER_MAX}"}, None
    return {"ok": True, "seconds": sec}, sec


def tool_get_weather(args, ctx):
    day = args.get("day") if isinstance(args, dict) else None
    if day not in WEATHER_DAYS:
        return {"error": "day must be now, today or tomorrow"}
    weather = ctx.get("weather") if isinstance(ctx, dict) else None
    if not isinstance(weather, dict) or weather.get(day) in (None, "", {}):
        return {"error": "no weather data"}
    return {"day": day, "weather": weather[day]}


def run_tool(name, args, ctx):
    """Return (result dict, timer_seconds or None). Unknown tools give an error result."""
    if isinstance(args, str):
        try:
            args = json.loads(args)
        except ValueError:
            args = {}
    if name == "start_timer":
        return tool_start_timer(args)
    if name == "get_weather":
        return tool_get_weather(args, ctx), None
    return {"error": f"unknown tool {str(name)[:40]}"}, None


def ollama_chat(cfg, messages, tools=None, options=None, timeout=OLLAMA_TIMEOUT) -> dict:
    """POST /api/chat (stream false); return the reply message dict. Raises LlmError."""
    body = {
        "model": cfg["model"],
        "messages": messages,
        "stream": False,
        "keep_alive": cfg["keep_alive"],
        "options": options or {"temperature": 0.3, "num_predict": 120, "num_ctx": 2048},
    }
    if tools:
        body["tools"] = tools
    req = urllib.request.Request(
        cfg["url"].rstrip("/") + "/api/chat",
        data=json.dumps(body, ensure_ascii=False).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            raw = r.read()
        res = json.loads(raw.decode("utf-8"), strict=False)
    except (OSError, ValueError) as e:  # URLError/HTTPError/timeout are OSError
        raise LlmError(type(e).__name__) from e
    msg = res.get("message") if isinstance(res, dict) else None
    if not isinstance(msg, dict):
        raise LlmError("shape")
    return msg


def warm_llm(cfg) -> None:
    """Load the model in the background so the first question is fast; errors ignored."""
    def run():
        try:
            ollama_chat(cfg, [{"role": "user", "content": "hi"}],
                        options={"num_predict": 1, "num_ctx": 2048}, timeout=120)
            print("deskhub-voice: LLM warm", file=sys.stderr, flush=True)
        except Exception as e:
            print(f"deskhub-voice: LLM warm-up failed: {type(e).__name__}", file=sys.stderr, flush=True)

    threading.Thread(target=run, daemon=True, name="llm-warm").start()


class Memory:
    """Last few question/answer turns, RAM only, dropped after ttl seconds."""

    def __init__(self, turns=MEMORY_TURNS, ttl=MEMORY_TTL, clock=time.monotonic):
        self.lock = threading.Lock()
        self.turns = deque(maxlen=turns)  # (ts, question, answer, language)
        self.ttl = ttl
        self.clock = clock

    def _prune(self):
        cutoff = self.clock() - self.ttl
        while self.turns and self.turns[0][0] < cutoff:
            self.turns.popleft()

    def add(self, question, answer, language):
        with self.lock:
            self._prune()
            self.turns.append((self.clock(), question, answer, language))

    def history(self) -> list:
        with self.lock:
            self._prune()
            return [(q, a) for _ts, q, a, _l in self.turns]

    def last_language(self):
        with self.lock:
            self._prune()
            return self.turns[-1][3] if self.turns else None


def resolve_language(text, lang, memory) -> str:
    lang = lang.strip().lower() if isinstance(lang, str) and lang.strip() else "en"
    if len(text.split()) < SHORT_WORDS:
        prev = memory.last_language()
        if prev:
            return prev
    return lang


def round_timeout(deadline, clock) -> float:
    """Seconds left for one Ollama round; LlmError when there is no useful budget left."""
    if deadline is None:
        return OLLAMA_TIMEOUT
    left = deadline - clock()
    if left < MIN_ROUND_SECS:
        raise LlmError("deadline")
    return min(left, OLLAMA_TIMEOUT)


def answer_question(cfg, text, lang, ctx, memory, chat=ollama_chat, deadline=None,
                    clock=time.monotonic):
    """Return (answer, timer_seconds or None, tool names). Raises LlmError.

    deadline (clock() time): each Ollama round gets only the time that is left.
    """
    messages = [{"role": "system", "content": build_system_prompt(lang, ctx)}]
    for q, a in memory.history():
        messages.append({"role": "user", "content": q})
        messages.append({"role": "assistant", "content": a})
    if messages[1:]:
        # Right before the question: a small model otherwise follows the history's language.
        language = "German" if lang == "de" else "English"
        messages.append({"role": "system", "content": f"Answer the next question in {language}."})
    messages.append({"role": "user", "content": text})
    msg = chat(cfg, messages, tools=TOOLS, timeout=round_timeout(deadline, clock))
    timer = None
    used = []
    calls = msg.get("tool_calls")
    if isinstance(calls, list) and calls:
        messages.append(msg)
        for call in calls:
            fn = call.get("function") if isinstance(call, dict) else None
            fn = fn if isinstance(fn, dict) else {}
            name = fn.get("name")
            result, t = run_tool(name, fn.get("arguments"), ctx)
            used.append(str(name)[:40])
            if t is not None:
                timer = t
            messages.append({"role": "tool", "tool_name": str(name or ""),
                             "content": json.dumps(result, ensure_ascii=False)})
        msg = chat(cfg, messages, timeout=round_timeout(deadline, clock))
    content = msg.get("content")
    answer = strip_for_tts(content) if isinstance(content, str) else ""
    if not answer:
        raise LlmError("empty")
    return answer, timer, used


MD_LINK = re.compile(r"\[([^\]]*)\]\([^)]*\)")
MD_CHARS = re.compile(r"[*_`#>|~]+")
EMOJI = re.compile(
    "[\U0001F000-\U0001FAFF\U00002600-\U000027BF\U0001F1E6-\U0001F1FF"
    "\U00002B00-\U00002BFF️‍]+"
)
LIST_MARK = re.compile(r"(?m)^\s*(?:[-+•]|\d+[.)])\s+")


def strip_for_tts(text: str) -> str:
    """Drop markdown, list markers and emoji; collapse whitespace."""
    text = MD_LINK.sub(r"\1", text)
    text = LIST_MARK.sub("", text)
    text = MD_CHARS.sub("", text)
    text = EMOJI.sub("", text)
    return re.sub(r"\s+", " ", text).strip()


def to_pcm16k(audio, rate) -> bytes:
    """Float mono at rate -> s16le 16 kHz (numpy linear resample), clamped, capped at 15 s."""
    audio = np.asarray(audio, dtype=np.float32).reshape(-1)
    audio = audio[: int(TTS_MAX_SECS * rate)]
    if len(audio) == 0:
        return b""
    if rate != TTS_RATE:
        n = min(int(round(len(audio) * TTS_RATE / rate)), TTS_MAX_SECS * TTS_RATE)
        x = np.arange(n, dtype=np.float64) * (rate / TTS_RATE)
        audio = np.interp(x, np.arange(len(audio)), audio).astype(np.float32)
    audio = audio[: TTS_MAX_SECS * TTS_RATE]
    return (np.clip(audio, -1.0, 1.0) * 32767.0).astype("<i2").tobytes()


def piper_load(path):
    from piper import PiperVoice

    return PiperVoice.load(path)


class Tts:
    """Piper voices per language (de -> thorsten, anything else -> lessac), loaded on first use."""

    def __init__(self, voice_dir=None, loader=piper_load):
        self.voice_dir = voice_dir or os.environ.get(
            "DESKHUB_VOICE_PIPER_DIR", "/var/lib/deskhub-voice/piper")
        self.loader = loader
        self.voices = {}
        self.lock = threading.Lock()

    @staticmethod
    def voice_name(lang) -> str:
        return PIPER_VOICES["de"] if lang == "de" else PIPER_VOICES["en"]

    def synthesize(self, text, lang, lock_timeout=None):
        """Return (float32 mono audio, sample rate). lock_timeout: s to wait for an earlier synth."""
        name = self.voice_name(lang)
        wait = -1 if lock_timeout is None else max(0.0, lock_timeout)
        if not self.lock.acquire(timeout=wait):
            raise TimeoutError("tts busy")
        try:
            voice = self.voices.get(name)
            if voice is None:
                voice = self.loader(os.path.join(self.voice_dir, name + ".onnx"))
                self.voices[name] = voice
            chunks = list(voice.synthesize(text))
        finally:
            self.lock.release()
        if not chunks:
            return np.zeros(0, dtype=np.float32), TTS_RATE
        audio = np.concatenate([np.asarray(c.audio_float_array, dtype=np.float32) for c in chunks])
        return audio, int(chunks[0].sample_rate)


def speak(tts, text, lang, timeout=None):
    """Return base64 s16le 16 kHz PCM, or None on any TTS failure (logged by type only).

    timeout: s budget (None = unbounded). Past it, the synth thread is left to finish and
    its result is discarded.
    """
    if tts is None:
        return None
    result = {}

    def work():
        try:
            if timeout is None:
                audio, rate = tts.synthesize(text, lang)
            else:
                audio, rate = tts.synthesize(text, lang, lock_timeout=timeout)
            pcm = to_pcm16k(audio, rate)
            result["audio"] = base64.b64encode(pcm).decode("ascii") if pcm else None
        except Exception as e:
            result["error"] = type(e).__name__

    worker = threading.Thread(target=work, daemon=True)
    worker.start()
    worker.join(timeout)
    if worker.is_alive():
        print("voice: tts skipped: deadline", file=sys.stderr, flush=True)
        return None
    if result.get("error") == "TimeoutError":   # an earlier synth still holds the voice
        print("voice: tts skipped: deadline", file=sys.stderr, flush=True)
        return None
    if "error" in result:
        print(f"voice: tts failed: {result['error']}", file=sys.stderr, flush=True)
        return None
    return result.get("audio")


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


def make_server(bind, token, model, detector=None, langs=None, debug_dir=None,
                whisper_url=None, cpu_loader=None, answers=True, llm=None, tts=None,
                memory=None, chat=ollama_chat, clock=time.monotonic) -> ThreadingHTTPServer:
    """whisper_url set: GPU backend first; the CPU models (model/detector, or cpu_loader(langs)
    when model is None) are only used, and then loaded, on a GPU failure.

    answers: serve /v1/answer with the Ollama settings llm (default from env), tts (default
    Piper from env) and memory (default a fresh Memory, shared by all requests). Each answer
    must finish within ANSWER_DEADLINE seconds of clock().
    """
    langs = langs or ["de"]
    lock = threading.Lock()
    answer_lock = threading.Lock()
    llm = llm or llm_config()
    tts = tts if tts is not None else Tts()
    memory = memory if memory is not None else Memory()
    cpu = {"model": model, "detector": detector}

    def run(audio, info):
        """Return (text, language, backend). Called with the busy lock held."""
        if whisper_url:
            try:
                text, lang = transcribe_gpu(whisper_url, audio, langs, info)
                return text, lang, "gpu"
            except Exception as e:
                print(f"voice: gpu backend failed: {type(e).__name__}, using CPU",
                      file=sys.stderr, flush=True)
                if info is not None:
                    info["gpu_error"] = type(e).__name__
        if cpu["model"] is None:
            t = time.monotonic()
            cpu["model"], cpu["detector"] = (cpu_loader or load_model)(langs)
            print(f"voice: CPU models loaded in {int((time.monotonic() - t) * 1000)} ms",
                  file=sys.stderr, flush=True)
        text, lang = transcribe(cpu["model"], audio, langs, cpu["detector"], info)
        return text, lang, "cpu"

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
            if self.path == "/v1/transcribe":
                return self._transcribe()
            if self.path == "/v1/answer" and answers:
                return self._answer()
            self._send(404, {"error": "not found"}, close=True)
            return 0

        def _read_body(self, max_body):
            """Auth + Content-Length + body. Return (data, nbytes); data is None after an
            error reply was sent."""
            if not check_auth(self.headers.get("Authorization"), token):
                self._send(401, {"error": "unauthorized"}, close=True)
                return None, 0
            cl = self.headers.get("Content-Length")
            if cl is None:
                self._send(411, {"error": "length required"})
                return None, 0
            try:
                n = int(cl)
                if n < 0:
                    raise ValueError
            except ValueError:
                self._send(400, {"error": "bad content-length"})
                return None, 0
            if n > max_body:
                self._send(413, {"error": "too large"})
                return None, 0
            try:
                data = self.rfile.read(n)
            except OSError:
                self._send(400, {"error": "read failed"})
                return None, 0
            if len(data) != n:
                self._send(400, {"error": "short body"})
                return None, len(data)
            return data, n

        def _answer(self):
            data, n = self._read_body(ANSWER_MAX_BODY)
            if data is None:
                return n
            try:
                req = json.loads(data.decode("utf-8"))
            except ValueError:
                self._send(400, {"error": "bad json"})
                return n
            text = req.get("text") if isinstance(req, dict) else None
            if not isinstance(text, str) or not text.strip():
                self._send(400, {"error": "text required"})
                return n
            ctx = req.get("context")
            ctx = ctx if isinstance(ctx, dict) else None
            if not answer_lock.acquire(blocking=False):
                self._send(503, {"error": "busy"})
                return n
            reply = (500, {"error": "answer failed"})
            try:
                t0 = time.monotonic()
                deadline = clock() + ANSWER_DEADLINE
                text = text.strip()
                lang = resolve_language(text, req.get("language"), memory)
                try:
                    answer, timer, used = answer_question(llm, text, lang, ctx, memory, chat,
                                                          deadline, clock)
                except LlmError as e:
                    print(f"voice: llm failed: {e}", file=sys.stderr, flush=True)
                    reply = (502, {"error": "llm unavailable"})
                    return n
                t1 = time.monotonic()
                memory.add(text, answer, lang)
                if deadline - clock() >= MIN_TTS_SECS:
                    audio = speak(tts, answer, lang, timeout=deadline - clock() - 0.5)
                else:
                    audio = None
                    print("voice: tts skipped: deadline", file=sys.stderr, flush=True)
                t2 = time.monotonic()
                print(
                    f"voice: answer language={lang} tools={','.join(used) or '-'} "
                    f"timer={'yes' if timer else 'no'} audio={'yes' if audio else 'no'} "
                    f"llm_ms={int((t1 - t0) * 1000)} tts_ms={int((t2 - t1) * 1000)}",
                    file=sys.stderr,
                    flush=True,
                )
                reply = (200, {"answer": answer, "language": lang, "timer_seconds": timer,
                               "audio_b64": audio})
            except Exception as e:
                print(f"voice: answer failed: {type(e).__name__}", file=sys.stderr, flush=True)
                reply = (500, {"error": "answer failed"})
            finally:
                # Free before replying: the client may send its next question the moment it
                # has this answer.
                answer_lock.release()
                self._send(*reply)
            return n

        def _transcribe(self):
            data, n = self._read_body(MAX_BODY)
            if data is None:
                return n
            if n < MIN_BODY:
                self._send(200, {"text": ""})
                return n
            if not lock.acquire(blocking=False):
                self._send(503, {"error": "busy"})
                return n
            try:
                info = {} if debug_dir else None
                ts = time.monotonic()
                text, lang, backend = run(prepare_audio(pcm_to_float32(data)), info)
                if info is not None:
                    info["backend"] = backend
                total_ms = int((time.monotonic() - ts) * 1000)
                self._send(200, {"text": text, "language": lang})
                if debug_dir:
                    try:
                        save_debug(debug_dir, data, text, lang, info, total_ms)
                    except Exception as e:
                        print(f"voice: debug save failed: {type(e).__name__}",
                              file=sys.stderr, flush=True)
            except Exception:
                self._send(500, {"error": "transcription failed"})
            finally:
                lock.release()
            return n

    srv = ThreadingHTTPServer(bind, Handler)
    srv.daemon_threads = True
    srv.busy_lock = lock
    srv.answer_lock = answer_lock
    srv.memory = memory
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
    debug_dir = os.environ.get("DESKHUB_VOICE_DEBUG_DIR", "").strip() or None
    whisper_url = os.environ.get("DESKHUB_VOICE_WHISPER_URL", "").strip() or None
    if whisper_url:
        model, detector = None, None
        try:
            speech_timestamps(np.zeros(16000, dtype=np.float32))  # load the silero VAD now
        except Exception as e:
            print(f"deskhub-voice: VAD warm-up failed: {type(e).__name__}", file=sys.stderr, flush=True)
        print(f"deskhub-voice: backend GPU whisper.cpp at {whisper_url} "
              "(CPU faster-whisper loads only on fallback)", file=sys.stderr, flush=True)
    else:
        model, detector = load_model(langs)
        print(f"deskhub-voice: backend CPU faster-whisper "
              f"{os.environ.get('DESKHUB_VOICE_MODEL', 'small')}", file=sys.stderr, flush=True)
    answers = os.environ.get("DESKHUB_VOICE_ANSWERS", "1").strip() != "0"
    llm = llm_config()
    srv = make_server((host or "0.0.0.0", int(port)), token, model, detector, langs, debug_dir,
                      whisper_url, answers=answers, llm=llm)
    if answers:
        print(f"deskhub-voice: answers ON: {llm['model']} at {llm['url']}", file=sys.stderr, flush=True)
        warm_llm(llm)
    if debug_dir:
        print(f"deskhub-voice: debug saving ON: {debug_dir} (audio+text kept 24 h)",
              file=sys.stderr, flush=True)
        prune_loop(debug_dir)
    print(f"deskhub-voice: listening on {bind}", file=sys.stderr, flush=True)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    return 0


if __name__ == "__main__":
    sys.exit(main())
