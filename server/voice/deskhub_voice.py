"""deskhub voice service: short German or English PCM recording -> text, question -> answer.

Backend: faster-whisper on the CPU, or a local whisper.cpp whisper-server (GPU) when
DESKHUB_VOICE_WHISPER_URL is set, with the CPU path as fallback.
Answers: local Ollama chat model with timer/weather tools, spoken by Supertonic (German)
or Piper (English, or German when DESKHUB_VOICE_DE_ENGINE=piper).

LAN-only plain HTTP. POST /v1/transcribe with raw s16le 16 kHz mono PCM;
POST /v1/answer with JSON {text, language, context}.
"""
import base64
import hmac
import io
import json
import math
import os
import queue
import re
import secrets
import select
import socket
import sys
import threading
import time
import urllib.request
import wave
from collections import OrderedDict, deque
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


# Wake word spellings Whisper produces for "Computer" (German and English speech).
WAKE_WORDS = ("computer", "komputer", "kompjuter", "computa", "compjuter")
_WAKE_QUOTES = "\"'„“”‚‘’«»"
# A hyphen or apostrophe right after the word means another word ("Computer-Spiel", "Computer's").
_WAKE_RE = re.compile(
    r"[\s.,!?…:;–—‐‑\-" + _WAKE_QUOTES + r"]*"
    r"(?:" + "|".join(WAKE_WORDS) + r")(?![\w'’\-‐‑])"
    r"[\s.,!?…:;–—‐‑" + _WAKE_QUOTES + r"]*",
    re.IGNORECASE)


def strip_wake_word(text: str) -> str:
    """Remove leading wake words ("Computer, Computer, wie spaet ist es?") with the
    punctuation and spaces around them. Only at the start: "Mein Computer" is unchanged."""
    s = text
    while True:
        m = _WAKE_RE.match(s)
        if not m:
            return s.strip()
        s = s[m.end():]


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
RAIN_MENTION_PCT = 50  # rain chance goes into the weather lines only from this %
MEMORY_TURNS = 3
MEMORY_TTL = 300  # s
SHORT_WORDS = 3   # fewer words reuse the previous turn's language
TIMER_MAX = 86400
TTS_CACHE_MAX = 64  # TTS results kept in RAM (timer confirmations, repeated answers)
TTS_CACHE_MAX_BYTES = 32 * 1024 * 1024  # float32 audio; the oldest go first past this
TTS_RATE = 16000
TTS_MAX_SECS = 15
TTS_PEAK = 0.5  # -6 dBFS: every answer leaves the service at the same level
WEATHER_DAYS = ("now", "today", "tomorrow")
PIPER_VOICES = {"de": "de_DE-kerstin-medium", "en": "en_US-lessac-high"}
DE_ENGINES = ("supertonic", "piper")
DE_DEFAULT_VOICE = {"supertonic": "F1", "piper": PIPER_VOICES["de"]}
SUPERTONIC_MODEL = "supertonic-3"
SUPERTONIC_DIR = "/var/lib/deskhub-voice/supertonic"
SUPERTONIC_STEPS = 8
SUPERTONIC_SPEED = 1.05
# German condition words for firmware/main/weather_data.c weather_text(); unknown ones stay as is.
WEATHER_DE = {
    "Clear": "klar",
    "Mostly clear": "überwiegend klar",
    "Partly cloudy": "teilweise bewölkt",
    "Overcast": "bewölkt",
    "Fog": "Nebel",
    "Drizzle": "Nieselregen",
    "Freezing drizzle": "gefrierender Nieselregen",
    "Light rain": "leichter Regen",
    "Rain": "Regen",
    "Heavy rain": "starker Regen",
    "Freezing rain": "gefrierender Regen",
    "Light snow": "leichter Schneefall",
    "Snow": "Schneefall",
    "Heavy snow": "starker Schneefall",
    "Snow grains": "Schneegriesel",
    "Showers": "Regenschauer",
    "Heavy showers": "starke Regenschauer",
    "Snow showers": "Schneeschauer",
    "Thunderstorm": "Gewitter",
    "Storm with hail": "Gewitter mit Hagel",
    "Unknown": "unbekannt",
}

# German verb phrase per firmware weather_text() string; {in} becomes " in <city>" or "".
WEATHER_DE_PHRASE = {
    "Clear": "ist es{in} klar",
    "Mostly clear": "ist es{in} überwiegend klar",
    "Partly cloudy": "ist es{in} teilweise bewölkt",
    "Overcast": "ist es{in} bewölkt",
    "Fog": "ist es{in} neblig",
    "Drizzle": "nieselt es{in}",
    "Freezing drizzle": "gibt es{in} gefrierenden Nieselregen",
    "Light rain": "regnet es{in} leicht",
    "Rain": "regnet es{in}",
    "Heavy rain": "regnet es{in} stark",
    "Freezing rain": "gibt es{in} gefrierenden Regen",
    "Light snow": "schneit es{in} leicht",
    "Snow": "schneit es{in}",
    "Heavy snow": "schneit es{in} stark",
    "Snow grains": "gibt es{in} Schneegriesel",
    "Showers": "gibt es{in} Regenschauer",
    "Heavy showers": "gibt es{in} starke Regenschauer",
    "Snow showers": "gibt es{in} Schneeschauer",
    "Thunderstorm": "gibt es{in} Gewitter",
    "Storm with hail": "gibt es{in} Gewitter mit Hagel",
    "Unknown": "ist es{in} unbekannt",
}
# English future-form phrase per firmware weather_text() string: adjectives "it will be X", nouns "there will be X".
WEATHER_EN_PHRASE = {
    "Clear": "it will be clear",
    "Mostly clear": "it will be mostly clear",
    "Partly cloudy": "it will be partly cloudy",
    "Overcast": "it will be overcast",
    "Fog": "it will be foggy",
    "Drizzle": "it will be drizzly",
    "Freezing drizzle": "there will be freezing drizzle",
    "Light rain": "there will be light rain",
    "Rain": "there will be rain",
    "Heavy rain": "there will be heavy rain",
    "Freezing rain": "there will be freezing rain",
    "Light snow": "there will be light snow",
    "Snow": "there will be snow",
    "Heavy snow": "there will be heavy snow",
    "Snow grains": "there will be snow grains",
    "Showers": "there will be showers",
    "Heavy showers": "there will be heavy showers",
    "Snow showers": "there will be snow showers",
    "Thunderstorm": "there will be thunderstorms",
    "Storm with hail": "there will be thunderstorms with hail",
    "Unknown": "it will be unknown",
}
# English present-tense phrase for "Right now {phrase} in {city} at {temp} °C."
WEATHER_EN_NOW = {
    "Clear": "it's clear",
    "Mostly clear": "it's mostly clear",
    "Partly cloudy": "it's partly cloudy",
    "Overcast": "it's overcast",
    "Fog": "it's foggy",
    "Drizzle": "it's drizzling",
    "Freezing drizzle": "there's freezing drizzle",
    "Light rain": "there's light rain",
    "Rain": "it's raining",
    "Heavy rain": "it's raining heavily",
    "Freezing rain": "there's freezing rain",
    "Light snow": "there's light snow",
    "Snow": "it's snowing",
    "Heavy snow": "it's snowing heavily",
    "Snow grains": "there are snow grains",
    "Showers": "there are showers",
    "Heavy showers": "there are heavy showers",
    "Snow showers": "there are snow showers",
    "Thunderstorm": "there are thunderstorms",
    "Storm with hail": "there are thunderstorms with hail",
    "Unknown": "the weather is unknown",
}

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
]


class LlmError(Exception):
    pass


def llm_config() -> dict:
    return {
        "url": os.environ.get("DESKHUB_VOICE_OLLAMA_URL", "http://127.0.0.1:11434"),
        "model": os.environ.get("DESKHUB_VOICE_LLM", "qwen2.5:3b"),
        "keep_alive": os.environ.get("DESKHUB_VOICE_OLLAMA_KEEP_ALIVE", "30m"),
    }


def build_system_prompt(lang, ctx, question=None) -> str:
    language = "German" if lang == "de" else "English"
    lines = [
        "You are the voice assistant of a small desk display.",
        f"Answer in {language}, the language of the question.",
        "Answer in one short sentence, at most 15 words. Your answer is spoken aloud and shown on a small screen.",
        "For weather, give only the condition and the low and high temperature. Mention the chance of rain "
        "only when asked about rain or when it is 50 % or more.",
        "When you start a timer, only confirm it in a few words, e.g. \"Timer auf fünf Minuten gestellt.\"",
        "Never use markdown, lists or emoji.",
        "Give the correct fact directly. Never state something and then correct it in the same answer.",
        "If you are not sure about a fact, say so instead of guessing.",
        "Only start a timer when the user explicitly asks for one.",
        "For weather questions, answer only from the weather lines below; if they don't cover "
        "the day asked, say you only know today and tomorrow.",
        "Never say percentages of clouds.",
    ]
    if isinstance(ctx, dict):
        for key, label in (("now", "Local date and time"), ("weekday", "Weekday"),
                           ("city", "User's city")):
            val = ctx.get(key)
            if isinstance(val, (str, int, float)) and not isinstance(val, bool) and str(val).strip():
                lines.append(f"{label}: {str(val).strip()[:80]}")
        days = weather_days_for(question, ctx)
        if not days:  # the question names a day the board has no data for: no today/now lines
            if has_weather(ctx):
                lines.append(NO_DATA_LINE[lang])
        else:
            lines.extend(weather_lines(ctx, lang, days, wants_rain(question)))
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


# Timer fast path: "Stell einen Timer auf 5 Minuten" is answered without the LLM.
DE_ARTICLES = {"ein", "eine", "einen", "einem", "einer", "eines"}
ARTICLES = DE_ARTICLES | {"a", "an"}
HALF_WORDS = {"halbe", "halben", "halber", "halbes", "half"}
DE_NUM_UNITS = {"null": 0, "eins": 1, "ein": 1, "eine": 1, "einen": 1, "einem": 1, "einer": 1,
                "eines": 1, "zwei": 2, "drei": 3, "vier": 4, "fünf": 5, "funf": 5, "sechs": 6,
                "sieben": 7, "acht": 8, "neun": 9}
DE_NUM_TEENS = {"zehn": 10, "elf": 11, "zwölf": 12, "zwolf": 12, "dreizehn": 13, "vierzehn": 14,
                "fünfzehn": 15, "funfzehn": 15, "sechzehn": 16, "siebzehn": 17, "achtzehn": 18,
                "neunzehn": 19}
DE_NUM_TENS = {"zwanzig": 20, "dreißig": 30, "dreissig": 30, "vierzig": 40, "fünfzig": 50,
               "funfzig": 50, "sechzig": 60, "siebzig": 70, "achtzig": 80, "neunzig": 90}
EN_NUM_WORDS = {"zero": 0, "one": 1, "two": 2, "three": 3, "four": 4, "five": 5, "six": 6,
                "seven": 7, "eight": 8, "nine": 9, "ten": 10, "eleven": 11, "twelve": 12,
                "thirteen": 13, "fourteen": 14, "fifteen": 15, "sixteen": 16, "seventeen": 17,
                "eighteen": 18, "nineteen": 19, "twenty": 20, "thirty": 30, "forty": 40,
                "fifty": 50, "sixty": 60, "seventy": 70, "eighty": 80, "ninety": 90}
TIMER_UNIT_SECS = {"sek": 1, "sekunde": 1, "sekunden": 1, "sec": 1, "secs": 1, "second": 1,
                   "seconds": 1, "min": 60, "mins": 60, "minute": 60, "minuten": 60,
                   "minutes": 60, "std": 3600, "stunde": 3600, "stunden": 3600,
                   "h": 3600, "hr": 3600, "hrs": 3600, "hour": 3600, "hours": 3600}
TIMER_WORD_RE = re.compile(r"\b(?:timer|countdown)\b")
TIMER_LEAD_RE = re.compile(r"\s*(?:timer|countdown)\b")  # "Timer fünf Minuten"
START_VERB_RE = re.compile(r"\b(?:stell\w*|start\w*|setz\w*|mach\w*|set|begin\w*)\b")
TIMER_STOP_RE = re.compile(
    r"\b(?:stopp\w*|stop\w*|abbrech\w*|lösch\w*|beend\w*|pausier\w*|cancel\w*|delete|end|"
    r"ab|aus|abschalt\w*|ausschalt\w*|off|nicht|kein\w*|don'?t|do not|not|"
    r"wie lange|wie viel\w*|wieviel\w*|how long|how much|remaining|verbleib\w*|übrig\w*|"
    r"restzeit|läuft|laufen|left|noch|minus)\b")
TIMER_BETWEEN_RE = re.compile(r"\b(?:bis|oder|zwischen|or|between)\b")
# hyphen-minus, hyphen, non-breaking hyphen, dashes, minus sign, fullwidth/small variants
DASH_CLASS = "[" + re.escape("-‐‑‒–—−﹣－") + "]"
DASH_BEFORE_DIGIT_RE = re.compile(DASH_CLASS + r"\s*\d")
DASH_BETWEEN_DIGITS_RE = re.compile(r"\d\s*" + DASH_CLASS + r"\s*\d")
DE_THOUSANDS_RE = re.compile(r"\d{1,3}(?:\.\d{3})+")  # "1.000" is one thousand, not 1.0


def _de_number(tok):
    """German number word 0-99 incl. compounds ("fünfundzwanzig"), else None."""
    if tok in DE_NUM_UNITS:
        return DE_NUM_UNITS[tok]
    if tok in DE_NUM_TEENS:
        return DE_NUM_TEENS[tok]
    if tok in DE_NUM_TENS:
        return DE_NUM_TENS[tok]
    for tens, value in DE_NUM_TENS.items():
        if tok.endswith(tens) and tok[:-len(tens)].endswith("und"):
            unit = tok[:-len(tens) - 3]
            if unit in DE_NUM_UNITS and 1 <= DE_NUM_UNITS[unit] <= 9:
                return value + DE_NUM_UNITS[unit]
    return None


def _timer_number(toks, i, lang):
    """(value, tokens used) for a number at toks[i], else None."""
    tok = toks[i]
    nxt = toks[i + 1] if i + 1 < len(toks) else ""
    if re.fullmatch(r"\d+(?:\.\d+)?", tok):
        return float(tok), 1
    if tok in ("eineinhalb", "anderthalb", "einhalb"):
        return 1.5, 1
    if tok in ARTICLES and nxt in HALF_WORDS:  # "eine halbe Stunde", "a half hour"
        return 0.5, 2
    if tok in HALF_WORDS:
        return 0.5, 1
    if lang == "de":
        value = _de_number(tok)
        return (value, 1) if value is not None else None
    if tok in ("a", "an"):
        return 1, 1
    if tok in EN_NUM_WORDS:  # "twenty five" / "twenty-five" (hyphen is split before)
        value = EN_NUM_WORDS[tok]
        if value >= 20 and value % 10 == 0 and nxt in EN_NUM_WORDS and 1 <= EN_NUM_WORDS[nxt] <= 9:
            return value + EN_NUM_WORDS[nxt], 2
        return value, 1
    return None


def _timer_segment(toks, i, lang):
    """(seconds, index after) for "number unit" at toks[i] (with "und a half" added), else None."""
    num = _timer_number(toks, i, lang)
    if num is None:
        return None
    value, j = num[0], i + num[1]
    if toks[i] in HALF_WORDS and j + 1 < len(toks) and toks[j] in ARTICLES \
            and toks[j + 1] in TIMER_UNIT_SECS:  # "half an hour"
        j += 1
    if j >= len(toks) or toks[j] not in TIMER_UNIT_SECS:
        return None
    unit = TIMER_UNIT_SECS[toks[j]]
    j += 1
    secs = value * unit
    if j + 2 < len(toks) and toks[j] in ("und", "and") and toks[j + 1] in ARTICLES \
            and toks[j + 2] in HALF_WORDS:  # "an hour and a half"
        secs += unit / 2
        j += 3
    return secs, j


def parse_timer(text, lang):
    """Seconds for a request to START a timer with a clear duration, else None (LLM path).
    No unit, questions about the timer, stop/cancel words and out-of-range values give None."""
    if not isinstance(text, str):
        return None
    raw = text.strip()
    if raw.endswith("?"):  # questions go to the model
        return None
    low = raw.lower().replace(",", ".")
    if DASH_BEFORE_DIGIT_RE.search(low) or DASH_BETWEEN_DIGITS_RE.search(low):  # "-5", "5-10"
        return None
    if lang == "de" and DE_THOUSANDS_RE.search(low):
        return None
    if TIMER_BETWEEN_RE.search(low):  # ranges and alternatives: not one duration
        return None
    if not (TIMER_LEAD_RE.match(low) or (START_VERB_RE.search(low) and TIMER_WORD_RE.search(low))):
        return None
    if TIMER_STOP_RE.search(low):
        return None
    low = re.sub(DASH_CLASS, " ", low)  # "5-Minuten-Timer" reads as "5 Minuten Timer"
    toks = re.findall(r"\d+(?:\.\d+)?|[^\W\d_]+", low)
    start = None
    for i in range(len(toks)):
        found = _timer_segment(toks, i, lang)
        if found is not None:
            start = i
            break
    if start is None:
        return None
    total, j = found
    consumed = set(range(start, j))
    while True:  # more of the same timer: "1 Stunde 30 Minuten", "zwei Minuten und dreißig Sekunden"
        k = j + 1 if j < len(toks) and toks[j] in ("und", "and") else j
        nxt = _timer_segment(toks, k, lang) if k < len(toks) else None
        if nxt is None:
            break
        if k != j:
            consumed.add(j)  # the connector
        total += nxt[0]
        consumed.update(range(k, nxt[1]))
        j = nxt[1]
    for idx, tok in enumerate(toks):  # any other number is a second duration or a range: unclear
        if idx not in consumed and tok not in ARTICLES and _timer_number(toks, idx, lang) is not None:
            return None
    if abs(total - round(total)) > 1e-9:
        return None
    secs = int(round(total))
    return secs if 1 <= secs <= TIMER_MAX else None


TIMER_UNIT_NAMES = {
    "de": (("Stunde", "Stunden"), ("Minute", "Minuten"), ("Sekunde", "Sekunden")),
    "en": (("hour", "hours"), ("minute", "minutes"), ("second", "seconds")),
}


def timer_confirmation(seconds, lang) -> str:
    """Spoken and shown confirmation: "Timer für 1 Minute und 30 Sekunden, ab jetzt." /
    "1 minute 30 second timer, starting now." """
    hours, rest = divmod(int(seconds), 3600)
    mins, secs = divmod(rest, 60)
    values = (hours, mins, secs)
    if lang == "de":
        names = TIMER_UNIT_NAMES["de"]
        parts = [f"{v} {sg if v == 1 else pl}" for v, (sg, pl) in zip(values, names) if v]
        joined = parts[0] if len(parts) == 1 else ", ".join(parts[:-1]) + " und " + parts[-1]
        return f"Timer für {joined}, ab jetzt."
    # English compound: "5 minute timer", "1 minute 30 second timer" (unit name stays singular)
    parts = [f"{v} {sg}" for v, (sg, _pl) in zip(values, TIMER_UNIT_NAMES["en"]) if v]
    return f"{' '.join(parts)} timer, starting now."


WEATHER_LABELS = {
    "de": {"now": "Wetter jetzt", "today": "Wetter heute", "tomorrow": "Wetter morgen",
           "feels": "gefühlt", "wind": "Wind", "rain": "Regenwahrscheinlichkeit", "to": "bis"},
    "en": {"now": "Weather now", "today": "Weather today", "tomorrow": "Weather tomorrow",
           "feels": "feels like", "wind": "wind", "rain": "chance of rain", "to": "to"},
}


def _num(v):
    """Finite number or None (bools, NaN and inf from the board are skipped)."""
    if isinstance(v, bool) or not isinstance(v, (int, float)):
        return None
    f = float(v)
    return f if math.isfinite(f) else None


def cond_text(cond, lang) -> str:
    """Board condition word in the answer language. German: map; English: lowercase.
    Unknown German words stay as sent."""
    cond = str(cond).strip()[:80]
    if lang == "de":
        return WEATHER_DE.get(cond, cond)
    return cond.lower()


def _r(x) -> int:
    """Round half up (2.5 -> 3, -2.5 -> -2): the one rounding for weather numbers."""
    return math.floor(x + 0.5)


GERMAN_WEEKDAYS = {"montag": "monday", "dienstag": "tuesday", "mittwoch": "wednesday",
                   "donnerstag": "thursday", "freitag": "friday", "samstag": "saturday",
                   "sonntag": "sunday"}
EN_WEEKDAYS = ("monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday")
UNKNOWN_DAY_RE = re.compile(
    r"\b(übermorgen|uebermorgen|day after tomorrow|wochenende|weekend|nächste woche|"
    r"naechste woche|next week)\b")
WEEKDAY_RE = re.compile(r"\b(" + "|".join(list(GERMAN_WEEKDAYS) + list(EN_WEEKDAYS)) + r")\b")


def _weekday_pair(ctx):
    """(today, tomorrow) English weekday names from the board's ctx["weekday"], or (None, None)."""
    wd = ctx.get("weekday") if isinstance(ctx, dict) else None
    wd = wd.strip().lower() if isinstance(wd, str) else ""
    wd = GERMAN_WEEKDAYS.get(wd, wd)  # German names too, in case the board ever sends them
    if wd not in EN_WEEKDAYS:
        return None, None
    return wd, EN_WEEKDAYS[(EN_WEEKDAYS.index(wd) + 1) % 7]


def question_days(question, ctx=None):
    """("today",), ("tomorrow",), ("now", "today") by default, or None when the question names a
    day the board has no data for (day after tomorrow, weekend, next week, other weekdays)."""
    q = str(question or "").lower()
    q = re.sub(r"\bguten morgen\b", " ", q)
    q = re.sub(r"^\s*morgen\s*[,!.]", " ", q)  # leading greeting "Morgen, ..."
    q = re.sub(r"\b(heute morgen|am morgen)\b", " heute ", q)  # time of day, not tomorrow
    if UNKNOWN_DAY_RE.search(q):
        return None
    m = WEEKDAY_RE.search(q)
    if m:
        name = GERMAN_WEEKDAYS.get(m.group(1), m.group(1))
        today_wd, tomorrow_wd = _weekday_pair(ctx)
        if name == today_wd:
            return ("today",)
        if name == tomorrow_wd:
            return ("tomorrow",)
        return None
    if re.search(r"\b(morgen|tomorrow)\b", q):
        return ("tomorrow",)
    return ("now", "today")


def weather_days_for(question, ctx=None) -> tuple:
    """Days whose weather line goes into the prompt: only the asked day, so a 3B model can't
    mix tomorrow's numbers into today's answer. () when the question names a day the board has
    no data for (then the prompt gets the no-data line, not today's numbers)."""
    days = question_days(question, ctx)
    if days is None:
        return ()
    return ("tomorrow",) if days == ("tomorrow",) else ("now", "today")


RAIN_RE = re.compile(r"regen|regnet|rain|niederschlag|schirm|umbrella")


def wants_rain(question) -> bool:
    return bool(RAIN_RE.search(str(question or "").lower()))


def weather_lines(ctx, lang, days=None, rain=False) -> list:
    """One plain line per day the board sent (now, today, tomorrow). The board sends values
    already in the user's units (°F/mph when units is imperial); this only labels them."""
    weather = ctx.get("weather") if isinstance(ctx, dict) else None
    if not isinstance(weather, dict):
        return []
    lang = "de" if lang == "de" else "en"
    L = WEATHER_LABELS[lang]
    imperial = ctx.get("units") == "imperial"
    unit = "°F" if imperial else "°C"
    out = []
    for day in WEATHER_DAYS:
        if days is not None and day not in days:
            continue
        w = weather.get(day)
        if day == "now" and not isinstance(w, (str, dict)):
            w = weather  # the board sends the current fields at the top level of weather
        if isinstance(w, str) and w.strip():
            out.append(f"{L[day]}: {w.strip()[:80]}")
            continue
        if not isinstance(w, dict):
            continue
        parts = []
        if isinstance(w.get("cond"), str) and w["cond"].strip():
            c = cond_text(w["cond"], lang)
            # German: capitalized as a sentence start ("Leichter Regen"); the 3B model mangled
            # the lowercase form ("Lichter Regen").
            parts.append(c[:1].upper() + c[1:] if lang == "de" else c)
        if day == "now":
            t = _num(w.get("temp"))
            if t is not None:
                parts.append(f"{_r(t)} {unit}")
            f = _num(w.get("feels"))
            if f is not None:
                parts.append(f"{L['feels']} {_r(f)} {unit}")
            wind = _num(w.get("wind"))
            if wind is not None:
                parts.append(f"{L['wind']} {_r(wind)} {'mph' if imperial else 'km/h'}")
        else:
            lo, hi = _num(w.get("lo")), _num(w.get("hi"))
            if lo is not None and hi is not None:
                parts.append(f"{_r(lo)} {L['to']} {_r(hi)} {unit}")
            elif hi is not None or lo is not None:
                parts.append(f"{_r(hi if hi is not None else lo)} {unit}")
            p = _num(w.get("precip"))
            # Only a likely rain chance: a 3B model otherwise reads out every percentage.
            if p is not None and (p >= RAIN_MENTION_PCT or rain):
                parts.append(f"{L['rain']} {_r(p)} %" if lang == "de"
                             else f"{_r(p)} % {L['rain']}")
        if parts:
            out.append(f"{L[day]}: {', '.join(parts)}.")
    return out


def _day_fields(weather, day):
    """Dict for a day, or None. "now" reads the top level when weather["now"] is absent."""
    w = weather.get(day)
    if day == "now" and not isinstance(w, (str, dict)):
        w = weather
    return w if isinstance(w, dict) else None


WEATHER_STEM_RE = re.compile(
    # compounds ("Sommerwetter", "Regenschirm") and bare stems; "Regenbogen" is excluded
    r"\b(?!regenbogen)\w*(?:wetter|regen|regn|schirm|gewitter|schnee|schneit|nebel|schauer|"
    r"hagel|weather|rain|snow|storm|forecast)\w*\b"
    r"|\b(?:wind(?!ows?\b)\w*|sonn(?:e|ig)\w*|sunny|windy|umbrella)\b", re.IGNORECASE)  # not "Windows"
# Bare temperature words count only together with a day word ("Wie warm soll Milch sein?" does not).
WEATHER_GATED_RE = re.compile(
    r"\b(grad|warm|kalt|cold|hot|temperaturen?|temperature|degrees)\b", re.IGNORECASE)
WEATHER_DAY_RE = re.compile(r"\b(heute|morgen|today|tomorrow|draußen|outside)\b", re.IGNORECASE)
MISSING_WEATHER = {"de": "Dafür habe ich keine Wetterdaten.",
                   "en": "I don't have weather data for that."}
NO_DATA_LINE = {"de": "Keine Wetterdaten für den gefragten Tag.",
                "en": "No weather data for the day asked."}
WA = {  # sentence words per language
    "de": {"tomorrow": "Morgen", "today": "Heute", "now": "Jetzt", "to": "bis", "today_lc": "heute", "tomorrow_lc": "morgen"},
    "en": {"tomorrow": "Tomorrow", "today": "Today", "now": "Now", "to": "to", "today_lc": "today", "tomorrow_lc": "tomorrow"},
}


def is_weather_question(text) -> bool:
    """Weather stems (Wetter, Regen, Schirm, Gewitter, Sonne, ...) always count. Temperature words
    (grad, warm, kalt, cold, hot, Temperatur, degrees) count only with a day word. "Regenbogen" and
    "Warmwasser" do not count."""
    s = str(text or "")
    if WEATHER_STEM_RE.search(s):
        return True
    return bool(WEATHER_GATED_RE.search(s) and WEATHER_DAY_RE.search(s))


def has_weather(ctx) -> bool:
    return isinstance(ctx, dict) and isinstance(ctx.get("weather"), dict) and bool(ctx["weather"])


def _city(ctx) -> str:
    city = ctx.get("city") if isinstance(ctx, dict) else None
    return city.strip()[:80] if isinstance(city, str) and city.strip() else ""


def _phrase(cond, lang, city):
    """Verb phrase for a board condition, e.g. "ist es in Wien klar" or "it will be clear"; None if no cond."""
    if not isinstance(cond, str) or not cond.strip():
        return None
    c = cond.strip()[:80]
    if lang == "de":
        return WEATHER_DE_PHRASE.get(c, "ist es{in} " + c).replace("{in}", f" in {city}" if city else "")
    return WEATHER_EN_PHRASE.get(c, "it will be " + c.lower())


def _mapped(cond, lang) -> bool:
    """True when the board condition has a phrase in the answer language."""
    table = WEATHER_DE_PHRASE if lang == "de" else WEATHER_EN_PHRASE
    return cond.strip()[:80] in table


def _text_day(weather, day):
    """A day sent as a plain string ("3 °C cloudy"): used as-is, like the prompt path does."""
    v = weather.get(day)
    return v.strip()[:80] if isinstance(v, str) and v.strip() else None


def _temps(d, lang, unit):
    """Temperature clause with a leading comma, or "" when the day has no temperature."""
    hi, lo = _num(d.get("hi")), _num(d.get("lo"))
    if lang == "de":
        if hi is not None and lo is not None:
            return (f", mit einer Höchsttemperatur von {_r(hi)} und einer Tiefsttemperatur von "
                    f"{_r(lo)} {unit}")
        if hi is not None:
            return f", mit einer Höchsttemperatur von {_r(hi)} {unit}"
        if lo is not None:
            return f", mit einer Tiefsttemperatur von {_r(lo)} {unit}"
        return ""
    if hi is not None and lo is not None:
        return f", with a high of {_r(hi)} and a low of {_r(lo)} {unit}"
    if hi is not None:
        return f", with a high of {_r(hi)} {unit}"
    if lo is not None:
        return f", with a low of {_r(lo)} {unit}"
    return ""


def _rain_note(p, lang):
    """Second sentence from RAIN_MENTION_PCT on; empty below it or without precip."""
    if p is None or p < RAIN_MENTION_PCT:
        return ""
    if lang == "de":
        return f" Die Niederschlagswahrscheinlichkeit liegt bei {_r(p)} %."
    return f" There's a {_r(p)} % chance of rain."


def _day_sentence(d, day, lang, city, unit, fallback_cond=None):
    """Sentence for "today" or "tomorrow" from one day dict; the condition falls back to fallback_cond.
    None when the day has neither a condition nor a temperature."""
    w = WA[lang]
    cond = d.get("cond") if isinstance(d.get("cond"), str) and d["cond"].strip() else fallback_cond
    temps = _temps(d, lang, unit)
    label = w[day]
    if isinstance(cond, str) and cond.strip() and not _mapped(cond, lang):
        # Unmapped condition: the word as sent, after the day label.
        return f"{label}: {cond.strip()[:80]}{temps}.{_rain_note(_num(d.get('precip')), lang)}"
    phrase = _phrase(cond, lang, city)
    if phrase is None and not temps:
        return None
    if lang == "de":
        where = label if phrase else f"{label} in {city}" if city else label
        head = f"{label} {phrase}" if phrase else where
    else:
        where = f"In {city} {w[day + '_lc']}" if city else label
        head = f"{where} {phrase}" if phrase else where
    return f"{head}{temps}.{_rain_note(_num(d.get('precip')), lang)}"


def _now_sentence(now, lang, unit, city):
    """"Gerade ist es in Wien klar, bei 4 °C." / "Right now it's clear in Wien at 4 °C."; None if empty."""
    t = _num(now.get("temp"))
    cond = now.get("cond") if isinstance(now.get("cond"), str) and now["cond"].strip() else None
    if lang == "de":
        phrase = _phrase(cond, "de", city)
        if phrase is None and t is None:
            return None
        head = f"Gerade {phrase}" if phrase else (f"Gerade in {city}" if city else "Gerade")
        return f"{head}, bei {_r(t)} {unit}." if t is not None else f"{head}."
    if cond is None and t is None:
        return None
    parts = ["Right now"]
    if cond is not None:
        c = cond.strip()[:80]
        parts.append(WEATHER_EN_NOW.get(c, "it's " + c.lower()))
    if city:
        parts.append(f"in {city}")
    text = " ".join(parts)
    if t is not None:
        text += f" at {_r(t)} {unit}"
    return text + "."


def _rain_answer(d, day, lang):
    """Yes/no rain answer from the day's precip; None without precip."""
    p = _num(d.get("precip")) if isinstance(d, dict) else None
    if p is None:
        return None
    likely = p >= RAIN_MENTION_PCT
    lc = WA[lang][day + "_lc"]
    if lang == "de":
        yes_no = "Ja" if likely else "Nein"
        verb = "wird es wahrscheinlich regnen" if likely else "wird es nicht regnen"
        return f"{yes_no}, {lc} {verb}. Die Niederschlagswahrscheinlichkeit liegt bei {_r(p)} %."
    if likely:
        return f"Yes, it will probably rain {lc}. There's a {_r(p)} % chance of rain."
    return f"No, it won't rain {lc}. There's a {_r(p)} % chance of rain."


def weather_answer(ctx, lang, question) -> str:
    """Fixed weather sentence from the board context; no LLM. Display keeps °C/°F and %.
    Days the board has no data for (day after tomorrow, weekend, other weekdays) get the
    missing-data sentence."""
    lang = "de" if lang == "de" else "en"
    w = WA[lang]
    weather = ctx["weather"]
    city = _city(ctx)
    unit = "°F" if ctx.get("units") == "imperial" else "°C"
    days = question_days(question, ctx)
    if days is None:
        return MISSING_WEATHER[lang]
    if days == ("tomorrow",):
        d = weather.get("tomorrow")
        if isinstance(d, str) and d.strip():
            return f"{w['tomorrow']}: {d.strip()[:80]}."
        if not isinstance(d, dict):
            return MISSING_WEATHER[lang]
        if wants_rain(question):
            s = _rain_answer(d, "tomorrow", lang)
            if s:
                return s
        return _day_sentence(d, "tomorrow", lang, city, unit) or MISSING_WEATHER[lang]
    today = weather.get("today")
    if wants_rain(question) and isinstance(today, dict):
        s = _rain_answer(today, "today", lang)
        if s:
            return s
    today_text = _text_day(weather, "today")
    if today_text:
        return f"{w['today']}: {today_text}."
    now = _day_fields(weather, "now")
    if isinstance(today, dict):
        s = _day_sentence(today, "today", lang, city, unit,
                          fallback_cond=now.get("cond") if now else None)
        if s:
            return s
    now_text = _text_day(weather, "now")
    if now_text:
        return f"{w['now']}: {now_text}."
    if now:
        s = _now_sentence(now, lang, unit, city)
        if s:
            return s
    return MISSING_WEATHER[lang]


def run_tool(name, args, ctx=None, lang="en"):
    """Return (result dict, timer_seconds or None). Unknown tools give an error result.
    ctx and lang are unused now that weather is in the prompt; kept for callers."""
    if isinstance(args, str):
        try:
            args = json.loads(args)
        except ValueError:
            args = {}
    if name == "start_timer":
        return tool_start_timer(args)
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


def warm_tts(tts):
    """Load the German and English voices in the background so the first answer is not slow.
    Returns the thread (tests join it). Errors are logged by type only.
    A question in the first seconds after start may wait for the voice to finish loading
    (the Tts lock is held while it loads)."""
    def run():
        for text, lang in (("Hallo.", "de"), ("Hello.", "en")):
            try:
                tts.synthesize(text, lang)
                print(f"deskhub-voice: TTS warm {lang}", file=sys.stderr, flush=True)
            except Exception as e:
                print(f"deskhub-voice: TTS warm-up failed ({lang}): {type(e).__name__}",
                      file=sys.stderr, flush=True)

    thread = threading.Thread(target=run, daemon=True, name="tts-warm")
    thread.start()
    return thread


PREWARM_TIMER_MINUTES = (1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 12, 15, 20, 25, 30, 45, 60)
PREWARM_RETRY_SECS = 1.0  # a busy voice: retry the prewarm item after this


PREWARM_GAP_SECS = 0.3  # between prewarm items: a live answer that waits gets the voice in between


def prewarm_timer_tts(tts, after=None, busy=None):
    """Synthesize the timer confirmations (both languages) into the Tts cache.
    Runs in a background thread that waits for `after` (the warm_tts thread) first.
    Before each item it waits while a live caller is waiting for or holding the voice, or while
    busy() says an answer is running (a Python lock is not fair: without this, prewarm would
    keep re-taking the voice and a live answer would wait for all items).
    Returns the thread. Errors are logged by type only."""
    def run():
        if after is not None:
            after.join()
        pending = [(speech_text(timer_confirmation(m * 60, lang), lang), lang)
                   for m in PREWARM_TIMER_MINUTES for lang in ("de", "en")]
        while pending:
            retry = []
            for text, lang in pending:
                if tts.is_cached(text, lang):
                    continue
                while tts.live_waiting() or (busy is not None and busy()):
                    time.sleep(0.05)  # a live answer goes first
                try:
                    tts.synthesize(text, lang, lock_timeout=0)  # never wait behind a live answer
                except TimeoutError:
                    retry.append((text, lang))  # voice in use: try this item again later
                except Exception as e:
                    print(f"deskhub-voice: timer prewarm failed ({lang}): {type(e).__name__}",
                          file=sys.stderr, flush=True)
                time.sleep(PREWARM_GAP_SECS)
            pending = retry
            if pending:
                time.sleep(PREWARM_RETRY_SECS)

    thread = threading.Thread(target=run, daemon=True, name="tts-prewarm")
    thread.start()
    return thread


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

    def history(self, language=None) -> list:
        """Turns in this language only (None: all): a small model copies earlier answers'
        language otherwise."""
        with self.lock:
            self._prune()
            return [(q, a) for _ts, q, a, l in self.turns if language is None or l == language]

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


def fixed_answer(text, lang, ctx):
    """(answer, timer_seconds, tool names) for questions answered without the LLM; else None."""
    if is_weather_question(text) and has_weather(ctx):
        return weather_answer(ctx, lang, text), None, ["weather"]
    timer = parse_timer(text, lang)
    if timer is not None:  # a clear timer request: no LLM call
        return timer_confirmation(timer, lang), timer, ["start_timer"]
    return None


def build_messages(lang, ctx, text, memory):
    """System prompt, the remembered turns of this language, then the question."""
    messages = [{"role": "system", "content": build_system_prompt(lang, ctx, text)}]
    for q, a in memory.history(lang):
        messages.append({"role": "user", "content": q})
        messages.append({"role": "assistant", "content": a})
    if messages[1:]:
        # Right before the question: a small model otherwise follows the history's language.
        language = "German" if lang == "de" else "English"
        messages.append({"role": "system", "content": f"Answer the next question in {language}."})
    messages.append({"role": "user", "content": text})
    return messages


def answer_question(cfg, text, lang, ctx, memory, chat=ollama_chat, deadline=None,
                    clock=time.monotonic):
    """Return (answer, timer_seconds or None, tool names). Raises LlmError.

    deadline (clock() time): each Ollama round gets only the time that is left.
    Weather questions with board weather get a fixed sentence: no Ollama call, no timer.
    """
    fixed = fixed_answer(text, lang, ctx)
    if fixed is not None:
        return fixed
    messages = build_messages(lang, ctx, text, memory)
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
            result, t = run_tool(name, fn.get("arguments"))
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


_SOCK_HOOK_WARNED = []  # the "no socket hook" notice is logged once per process


def ollama_chat_stream(cfg, messages, tools=None, options=None, timeout=OLLAMA_TIMEOUT,
                       deadline=None, clock=time.monotonic, cancel=None):
    """POST /api/chat with stream true; yield the message dict of each NDJSON line up to done.
    Before each read the socket timeout is what is left of the budget (at most timeout), and
    the stream stops early when cancel is set (closing the connection).
    Raises LlmError: connect or read failure, a bad line, the budget spent, or a stream that
    ends before done."""
    body = {
        "model": cfg["model"],
        "messages": messages,
        "stream": True,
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
        resp = urllib.request.urlopen(req, timeout=timeout)
    except (OSError, ValueError) as e:
        raise LlmError(type(e).__name__) from e
    with resp:
        while True:
            if cancel is not None and cancel.is_set():
                return  # the caller is gone: leaving the with-block closes the connection
            left = timeout if deadline is None else min(timeout, deadline - clock())
            if left <= 0:
                raise LlmError("deadline")
            try:
                resp.fp.raw._sock.settimeout(left)  # this read may wait at most what is left
            except AttributeError:
                if not _SOCK_HOOK_WARNED:
                    _SOCK_HOOK_WARNED.append(True)
                    print("voice: Ollama stream has no socket hook; reads use the round timeout",
                          file=sys.stderr, flush=True)
            try:
                raw = resp.readline()
            except (OSError, ValueError) as e:
                raise LlmError(type(e).__name__) from e
            if raw == b"":
                raise LlmError("truncated")
            if not raw.strip():
                continue
            try:
                obj = json.loads(raw.decode("utf-8"), strict=False)
            except ValueError as e:
                raise LlmError("json") from e
            if not isinstance(obj, dict):
                raise LlmError("shape")
            msg = obj.get("message")
            if isinstance(msg, dict):
                yield msg
            if obj.get("done") is True:
                return


class _Cutter:
    """Streamed answer text -> speakable pieces. A piece ends at the first cut (_sentence_cuts)
    that leaves at least SEGMENT_MIN_WORDS words. A cut at the very end of the text waits for
    more text, so "12." followed by "5" is not split."""

    def __init__(self):
        self.pending = ""

    def feed(self, chunk):
        self.pending += chunk
        out = []
        while True:
            cut = next((c for c in _sentence_cuts(self.pending)
                        if c < len(self.pending) and len(self.pending[:c].split()) >= SEGMENT_MIN_WORDS),
                       None)
            if cut is None:
                return out
            piece = strip_for_tts(self.pending[:cut])
            self.pending = self.pending[cut:]
            if piece:
                out.append(piece)

    def flush(self):
        piece = strip_for_tts(self.pending)
        self.pending = ""
        return [piece] if piece else []


def _spoken_round(chat_stream, cfg, messages, tools, deadline, clock, cancel):
    """One streamed Ollama round. Yields speakable pieces as the text arrives and returns
    (tool_calls, raw text). The tail is flushed only when the round has no tool calls."""
    cutter = _Cutter()
    calls = []
    parts = []
    stream = chat_stream(cfg, messages, tools=tools, timeout=round_timeout(deadline, clock),
                         deadline=deadline, clock=clock, cancel=cancel)
    for msg in stream:
        if cancel is not None and cancel.is_set():
            return [], ""
        if deadline is not None and clock() > deadline:
            raise LlmError("deadline")
        got = msg.get("tool_calls")
        if isinstance(got, list) and got:
            calls.extend(got)
        content = msg.get("content")
        if isinstance(content, str) and content:
            parts.append(content)
            yield from cutter.feed(content)
    # The tail is spoken even when the round asks for tools: it is part of the answer.
    yield from cutter.flush()
    return calls, "".join(parts)


def answer_stream(cfg, text, lang, ctx, memory, chat_stream=ollama_chat_stream, deadline=None,
                  clock=time.monotonic, result=None, cancel=None):
    """Generator of speakable pieces for one question, in order. Fills `result` with answer,
    timer and used (tool names) at the end. Fixed answers (weather, timer) yield their speech
    segments; LLM answers yield each sentence as soon as the stream has it. Tools run in round 1
    (streamed); round 2 streams without tools. Raises LlmError. Returns early once cancel is set."""
    result = {} if result is None else result
    fixed = fixed_answer(text, lang, ctx)
    if fixed is not None:
        answer, timer, used = fixed
        result.update(answer=answer, timer=timer, used=used)
        for seg, _pause in speech_segments(answer):
            yield seg
        return
    messages = build_messages(lang, ctx, text, memory)
    timer = None
    used = []
    calls, first = yield from _spoken_round(chat_stream, cfg, messages, TOOLS, deadline, clock, cancel)
    parts = [first]  # everything spoken, in order: the answer and memory get all of it
    if calls:
        messages.append({"role": "assistant", "content": first, "tool_calls": calls})
        for call in calls:
            fn = call.get("function") if isinstance(call, dict) else None
            fn = fn if isinstance(fn, dict) else {}
            name = fn.get("name")
            res, t = run_tool(name, fn.get("arguments"))
            used.append(str(name)[:40])
            if t is not None:
                timer = t
            messages.append({"role": "tool", "tool_name": str(name or ""),
                             "content": json.dumps(res, ensure_ascii=False)})
        _calls, second = yield from _spoken_round(chat_stream, cfg, messages, None, deadline, clock,
                                                  cancel)
        parts.append(second)
    if cancel is not None and cancel.is_set():
        return
    answer = strip_for_tts(" ".join(p for p in parts if p))
    if not answer:
        raise LlmError("empty")
    result.update(answer=answer, timer=timer, used=used)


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


def resample_fft(x, rate, to=TTS_RATE):
    """Bandlimited resample by FFT: keep the spectrum up to the new Nyquist, pad or cut the rest."""
    if rate == to:
        return x
    n = max(1, int(round(len(x) * to / rate)))
    spec = np.fft.rfft(x)
    keep = n // 2 + 1
    spec = spec[:keep] if len(spec) >= keep else np.pad(spec, (0, keep - len(spec)))
    return np.fft.irfft(spec, n) * (n / len(x))


def resample_16k(audio, rate) -> np.ndarray:
    """Float mono at rate -> float32 at TTS_RATE (FFT resample), capped at TTS_MAX_SECS."""
    audio = np.asarray(audio, dtype=np.float32).reshape(-1)
    audio = audio[: int(TTS_MAX_SECS * rate)]
    if len(audio) == 0:
        return audio
    audio = resample_fft(audio.astype(np.float64), rate).astype(np.float32)
    return audio[: TTS_MAX_SECS * TTS_RATE]


class Loudness:
    """Level of one streamed answer. The first audible clip sets the gain (TTS_PEAK at its peak);
    later clips keep that gain, and a clip that would go above TTS_PEAK is scaled down to it."""

    def __init__(self):
        self.gain = None

    def pcm(self, audio) -> bytes:
        audio = np.asarray(audio, dtype=np.float32).reshape(-1)
        peak = float(np.max(np.abs(audio))) if len(audio) else 0.0
        if self.gain is None:
            if peak < 1e-4:
                return b""  # silence before the first audible clip: no gain yet
            self.gain = TTS_PEAK / peak
        out = audio * np.float32(self.gain)
        top = float(np.max(np.abs(out))) if len(out) else 0.0
        if top > TTS_PEAK:
            out = out * np.float32(TTS_PEAK / top)
        return (np.clip(out, -1.0, 1.0) * 32767.0).astype("<i2").tobytes()


def to_pcm16k(audio, rate) -> bytes:
    """Float mono at rate -> s16le 16 kHz (FFT resample), peak-normalized to TTS_PEAK, capped at 15 s."""
    audio = resample_16k(audio, rate)
    if len(audio) == 0:
        return b""
    peak = float(np.max(np.abs(audio))) if len(audio) else 0.0
    if peak >= 1e-4:  # silence stays silent
        audio = audio * np.float32(TTS_PEAK / peak)
    return (np.clip(audio, -1.0, 1.0) * 32767.0).astype("<i2").tobytes()


def piper_load(path):
    from piper import PiperVoice

    return PiperVoice.load(path)


def supertonic_required_files(model_dir, voice):
    return [os.path.join(model_dir, p) for p in (
        "onnx/duration_predictor.onnx", "onnx/text_encoder.onnx",
        "onnx/vector_estimator.onnx", "onnx/vocoder.onnx",
        "onnx/tts.json", "onnx/unicode_indexer.json",
        os.path.join("voice_styles", voice + ".json"))]


def trim_silence(wav, rate) -> np.ndarray:
    """Cut leading and trailing silence: a 10 ms window counts as speech at >= 1 % of the peak.
    TRIM_MARGIN is kept on each side. A segment with no speech comes back empty."""
    wav = np.asarray(wav, dtype=np.float32).reshape(-1)
    if wav.size == 0:
        return wav
    mag = np.abs(wav)
    peak = float(mag.max())
    if peak < 1e-4:
        return wav[:0]
    win = max(1, int(round(TRIM_WINDOW * rate)))
    n = -(-wav.size // win)
    padded = np.zeros(n * win, dtype=np.float32)
    padded[:wav.size] = mag
    env = padded.reshape(n, win).max(axis=1)
    thr = TRIM_THRESHOLD * peak
    active = np.flatnonzero(env >= thr)
    first_win, last_win = int(active[0]), int(active[-1])
    # the edge windows are searched sample by sample, so the margin is measured from the speech
    head = np.flatnonzero(mag[first_win * win:(first_win + 1) * win] >= thr)
    tail = np.flatnonzero(mag[last_win * win:(last_win + 1) * win] >= thr)
    first = first_win * win + int(head[0])
    last = last_win * win + int(tail[-1])
    margin = int(round(TRIM_MARGIN * rate))
    return wav[max(0, first - margin):min(wav.size, last + 1 + margin)]


class SupertonicVoice:
    """A loaded Supertonic model with one voice style; synthesize -> (float audio, rate)."""

    def __init__(self, engine, style):
        self.engine = engine
        self.style = style

    def synthesize(self, text, lang, cancel=None):
        """One engine call per segment (speech_segments). Each segment's own lead and trail
        silence is trimmed (trim_silence), then the configured pause is added. The gap between
        two words is TRIM_MARGIN + inserted + TRIM_MARGIN = the pause. The loop stops before the
        next segment once cancel (threading.Event) is set, so the Tts lock is released early."""
        rate = int(self.engine.sample_rate)
        pieces = []
        for seg, pause in speech_segments(text):
            if cancel is not None and cancel.is_set():
                break
            wav, _duration = self.engine.synthesize(
                seg, self.style, total_steps=SUPERTONIC_STEPS, speed=SUPERTONIC_SPEED, lang=lang)
            piece = trim_silence(wav, rate)
            if not len(piece):
                continue   # nothing audible: no pause for it either
            pieces.append(piece)
            gap = max(0.0, pause - 2 * TRIM_MARGIN)
            if pause and gap:
                pieces.append(np.zeros(int(round(gap * rate)), dtype=np.float32))
        audio = np.concatenate(pieces) if pieces else np.zeros(0, dtype=np.float32)
        return audio, rate


def supertonic_load(model_dir, voice):
    """Load Supertonic from local files only. The package would download missing files itself,
    so check them first and fail instead of reaching for the network."""
    missing = [p for p in supertonic_required_files(model_dir, voice) if not os.path.isfile(p)]
    if missing:
        raise FileNotFoundError("supertonic model files missing")
    os.environ.setdefault("HF_HUB_OFFLINE", "1")  # never reach the network for model files
    from supertonic import TTS  # lazy: only needed when German uses Supertonic

    engine = TTS(model=SUPERTONIC_MODEL, model_dir=model_dir, auto_download=False,
                 intra_op_num_threads=4)
    return SupertonicVoice(engine, engine.get_voice_style(voice))


class Tts:
    """German: Supertonic (default) or Piper kerstin; English: Piper lessac-high.

    Voices load on first use. One synth at a time (lock); lock_timeout bounds the wait.
    """

    def __init__(self, voice_dir=None, loader=piper_load, de_engine=None, de_voice=None,
                 supertonic_dir=None, supertonic_loader=supertonic_load):
        self.voice_dir = voice_dir or os.environ.get(
            "DESKHUB_VOICE_PIPER_DIR", "/var/lib/deskhub-voice/piper")
        self.loader = loader
        self.supertonic_loader = supertonic_loader
        engine = (de_engine or os.environ.get("DESKHUB_VOICE_DE_ENGINE") or "supertonic").strip().lower()
        if engine not in DE_ENGINES:
            print("deskhub-voice: unknown DESKHUB_VOICE_DE_ENGINE, using supertonic",
                  file=sys.stderr, flush=True)
            engine = "supertonic"
        self.de_engine = engine
        self.de_voice = (de_voice or os.environ.get("DESKHUB_VOICE_DE_VOICE")
                         or DE_DEFAULT_VOICE[engine])
        self.supertonic_dir = supertonic_dir or os.environ.get(
            "DESKHUB_VOICE_SUPERTONIC_DIR", SUPERTONIC_DIR)
        self.voices = {}
        self.lock = threading.Lock()
        self.cache = OrderedDict()  # (engine, voice, final speech text) -> (audio, rate), LRU
        self.cache_bytes = 0
        self.live = 0  # live callers waiting for or holding the voice (prewarm yields to them)
        self.live_lock = threading.Lock()

    def voice_key(self, lang):
        """(engine, voice name) for a language."""
        if lang == "de":
            return self.de_engine, self.de_voice
        return "piper", PIPER_VOICES["en"]

    def is_cached(self, text, lang):
        """True when this text is already in the cache (no lock: a hint for prewarm only)."""
        engine, name = self.voice_key(lang)
        return (engine, name, text) in self.cache

    def _cache_put(self, key, res):
        """Caller holds self.lock. Keeps at most TTS_CACHE_MAX entries and TTS_CACHE_MAX_BYTES."""
        old = self.cache.pop(key, None)
        if old is not None:
            self.cache_bytes -= old[0].nbytes
        self.cache[key] = res
        self.cache_bytes += res[0].nbytes
        while self.cache and (len(self.cache) > TTS_CACHE_MAX or
                              self.cache_bytes > TTS_CACHE_MAX_BYTES):
            _k, dropped = self.cache.popitem(last=False)
            self.cache_bytes -= dropped[0].nbytes

    def live_waiting(self) -> int:
        """Live callers (any synth but lock_timeout=0) waiting for or holding the voice."""
        with self.live_lock:
            return self.live

    def _count_live(self, delta):
        with self.live_lock:
            self.live += delta

    def synthesize(self, text, lang, lock_timeout=None, cancel=None):
        """Counted as a live caller unless lock_timeout is 0 (prewarm), so prewarm yields to it."""
        live = lock_timeout != 0
        if live:
            self._count_live(1)
        try:
            return self._synthesize(text, lang, lock_timeout, cancel)
        finally:
            if live:
                self._count_live(-1)

    def _synthesize(self, text, lang, lock_timeout=None, cancel=None):
        """Return (float32 mono audio, sample rate). lock_timeout: s to wait for an earlier synth.
        cancel: threading.Event; Supertonic stops at the next segment once it is set.
        Results are cached (LRU, TTS_CACHE_MAX); a cached text is returned without a synth."""
        engine, name = self.voice_key(lang)
        key = (engine, name, text)
        wait = -1 if lock_timeout is None else max(0.0, lock_timeout)
        if not self.lock.acquire(timeout=wait):
            raise TimeoutError("tts busy")
        try:
            hit = self.cache.get(key)
            if hit is not None:
                self.cache.move_to_end(key)
                return hit
            voice = self.voices.get((engine, name))
            if voice is None:
                if engine == "supertonic":
                    voice = self.supertonic_loader(self.supertonic_dir, name)
                else:
                    voice = self.loader(os.path.join(self.voice_dir, name + ".onnx"))
                self.voices[(engine, name)] = voice
            if engine == "supertonic":
                if isinstance(voice, SupertonicVoice):
                    res = voice.synthesize(text, "de", cancel=cancel)
                else:
                    res = voice.synthesize(text, "de")
            else:
                chunks = list(voice.synthesize(text))
                if not chunks:
                    res = (np.zeros(0, dtype=np.float32), TTS_RATE)
                else:
                    audio = np.concatenate(
                        [np.asarray(c.audio_float_array, dtype=np.float32) for c in chunks])
                    res = (audio, int(chunks[0].sample_rate))
            if cancel is None or not cancel.is_set():  # a cut-off synth is not cached
                self._cache_put(key, res)
            return res
        finally:
            self.lock.release()


SPEECH_UNITS = {
    "de": (("°F", " Grad Fahrenheit"), ("°C", " Grad"), ("°", " Grad"),
           ("km/h", " Kilometer pro Stunde"), ("mph", " Meilen pro Stunde"), ("%", " Prozent")),
    "en": (("°F", " degrees Fahrenheit"), ("°C", " degrees"), ("°", " degrees"),
           ("km/h", " kilometers per hour"), ("mph", " miles per hour"), ("%", " percent")),
}


SPEECH_RANGE = {"de": " bis ", "en": " to "}
DE_SPEECH = {"timer": "Taimer", "timers": "Taimers", "timern": "Taimern"}  # German TTS only
DE_SPEECH_RE = re.compile(r"\b(?:timer|timers|timern)\b", re.IGNORECASE)


def speech_text(text, lang) -> str:
    """Spell out units, ranges and minus signs for the voice. The displayed answer is not changed."""
    lang = "de" if lang == "de" else "en"
    out = str(text).replace("−", "-")  # U+2212 minus is read like "-"
    if lang == "de":
        out = DE_SPEECH_RE.sub(lambda m: DE_SPEECH[m.group(0).lower()], out)
    # standalone 1-3 digit ranges only: "3-8" -> "3 bis 8", but "2026-12-02" stays
    out = re.sub(r"(?<![\d-])(\d{1,3})[-–](\d{1,3})(?![\d-])",
                 lambda m: f"{m.group(1)}{SPEECH_RANGE[lang]}{m.group(2)}", out)
    for sym, word in SPEECH_UNITS[lang]:
        out = re.sub(r"\s*" + re.escape(sym), word, out)
    out = re.sub(r"(?<!\S)-(?=\d)", "minus ", out)  # "-3", not a range
    return re.sub(r"\s+", " ", out).strip()


PAUSE_SENTENCE = 0.15  # s between segments after . ! ? (the voice's own lead/trail is trimmed)
PAUSE_CLAUSE = 0.06    # s between segments after , ;
SEGMENT_MIN_WORDS = 3  # shorter pieces are merged into the next segment (fewer engine calls)
TRIM_THRESHOLD = 0.005  # a 10 ms window counts as speech at >= 0.5 % of the segment peak
                        # (low, so quiet final consonants like "t"/"s" stay)
TRIM_WINDOW = 0.010
TRIM_MARGIN = 0.020    # kept on each side of the speech so consonants are not clipped
SPEECH_ABBREV = {"z.", "b.", "nr.", "ca.", "bzw.", "usw.", "dr.", "e.g.", "i.e.", "etc.",
                 "u.a.", "d.h.", "z.b."}


def _sentence_cuts(text) -> list:
    """Positions after . ! ? , ; that end a piece: followed by space or the end, not inside numbers
    ("3,5", "12.5") and not after a known abbreviation ("z. B.", "usw.")."""
    cuts = []
    for m in re.finditer(r"[.!?,;](?=\s|$)", text):
        if m.group() == ".":
            word = re.search(r"(\S*)$", text[:m.start()]).group(1).lower() + "."
            if word in SPEECH_ABBREV:
                continue
        cuts.append(m.end())
    return cuts


def speech_segments(text) -> list:
    """Split speech text into (segment, pause s after it). No pause after the last segment.
    Pieces under SEGMENT_MIN_WORDS words join the next piece (the last one joins the previous)."""
    text = str(text)
    bounds = [0] + _sentence_cuts(text)
    items = []
    for i, start in enumerate(bounds):
        end = bounds[i + 1] if i + 1 < len(bounds) else len(text)
        part = text[start:end].strip()
        if not part or not any(ch.isalnum() for ch in part):
            continue
        pause = PAUSE_SENTENCE if part[-1] in ".!?" else PAUSE_CLAUSE if part[-1] in ",;" else 0.0
        items.append((part, pause))
    segs = []
    carry = ""
    for part, pause in items:
        joined = f"{carry} {part}".strip() if carry else part
        if len(joined.split()) < SEGMENT_MIN_WORDS:
            carry = joined
            continue
        segs.append([joined, pause])
        carry = ""
    if carry:
        if segs:
            segs[-1] = [f"{segs[-1][0]} {carry}", 0.0]
        else:
            segs.append([carry, 0.0])
    if segs:
        segs[-1][1] = 0.0
    return [(s, p) for s, p in segs]


def speak(tts, text, lang, timeout=None):
    """Return base64 s16le 16 kHz PCM, or None on any TTS failure (logged by type only).

    timeout: s budget (None = unbounded). Past it, the synth thread is left to finish and
    its result is discarded.
    """
    if tts is None:
        return None
    res = _synth(tts, speech_text(text, lang), lang, timeout, threading.Event())
    if res is None:
        return None
    try:
        pcm = to_pcm16k(*res)
    except Exception as e:
        print(f"voice: tts failed: {type(e).__name__}", file=sys.stderr, flush=True)
        return None
    return base64.b64encode(pcm).decode("ascii") if pcm else None


def _synth(tts, text, lang, timeout, cancel, stop=None):
    """(float audio, rate) from tts.synthesize, or None on timeout, stop or failure (logged by
    type). The synth runs in a worker thread: past timeout, or once `stop` (the request's cancel)
    is set, the caller gives up and cancel is set, so Supertonic stops at its next segment."""
    result = {}

    def work():
        try:
            if timeout is None:
                result["res"] = tts.synthesize(text, lang, cancel=cancel)
            else:
                result["res"] = tts.synthesize(text, lang, lock_timeout=timeout, cancel=cancel)
        except Exception as e:
            result["error"] = type(e).__name__

    worker = threading.Thread(target=work, daemon=True)
    worker.start()
    end = None if timeout is None else time.monotonic() + timeout
    while worker.is_alive():
        if stop is not None and stop.is_set():
            cancel.set()
            return None
        if end is not None and time.monotonic() >= end:
            cancel.set()
            print("voice: tts skipped: deadline", file=sys.stderr, flush=True)
            return None
        worker.join(0.05)
    if result.get("error") == "TimeoutError":   # an earlier synth still holds the voice
        print("voice: tts skipped: deadline", file=sys.stderr, flush=True)
        return None
    if "error" in result:
        print(f"voice: tts failed: {result['error']}", file=sys.stderr, flush=True)
        return None
    return result.get("res")


def stream_clip(tts, text, lang, deadline, clock, cancel):
    """Float 16 kHz audio for one streamed piece; None when the request was cancelled, too little
    time is left or the synth failed. The request's cancel stops a running synth; a deadline miss
    only skips this piece (its own cancel event), so the answer goes on."""
    if cancel.is_set():
        return None
    if deadline - clock() < MIN_TTS_SECS:
        print("voice: tts skipped: deadline", file=sys.stderr, flush=True)
        return None
    res = _synth(tts, speech_text(text, lang), lang, deadline - clock() - 0.5, threading.Event(),
                 stop=cancel)
    if res is None:
        return None
    audio, rate = res
    return resample_16k(audio, rate)  # trim_clip_pcm trims the lead and trail after the gain


STREAM_TRIM_LEVEL = 300  # int16 units after the gain: |x| above this is speech (streamed clips)


def trim_clip_pcm(pcm: bytes) -> bytes:
    """Final s16le 16 kHz clip cut to its speech for the stream path, whatever the engine: a
    10 ms window with a sample above STREAM_TRIM_LEVEL counts as speech; the first and last such
    sample are found exactly, and TRIM_MARGIN is kept on each side. No speech: b""."""
    x = np.frombuffer(pcm, "<i2")
    mag = np.abs(x.astype(np.int32))
    win = max(1, int(round(0.010 * TTS_RATE)))
    n = -(-mag.size // win)
    padded = np.zeros(n * win, dtype=np.int32)
    padded[:mag.size] = mag
    active = np.flatnonzero(padded.reshape(n, win).max(axis=1) > STREAM_TRIM_LEVEL)
    if active.size == 0:
        return b""
    first_win, last_win = int(active[0]), int(active[-1])
    head = np.flatnonzero(mag[first_win * win:(first_win + 1) * win] > STREAM_TRIM_LEVEL)
    tail = np.flatnonzero(mag[last_win * win:(last_win + 1) * win] > STREAM_TRIM_LEVEL)
    first = first_win * win + int(head[0])
    last = last_win * win + int(tail[-1])
    margin = int(round(TRIM_MARGIN * TTS_RATE))
    return x[max(0, first - margin):min(mag.size, last + 1 + margin)].astype("<i2").tobytes()


def gap_after(piece) -> float:
    """Silence (s) that follows a streamed piece: its configured pause less the trim margin on
    each side of a Supertonic clip, so the gap heard on the board matches the one-shot path."""
    pause = PAUSE_SENTENCE if piece[-1:] in (".", "!", "?") else PAUSE_CLAUSE if piece[-1:] in (",", ";") else 0.0
    return max(0.0, pause - 2 * TRIM_MARGIN)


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


# --- /v1/boardlog: the board's log lines (desktop app forwards them) ---

BOARDLOG_MAX_BODY = 64 * 1024
BOARDLOG_MAX_ROTATE = 5 * 1024 * 1024  # board.log moves to board.log.1 before it would pass this
BOARDLOG_LINE_MAX = 1024  # characters per line
BOARDLOG_CONTROL = re.compile(r"[\x00-\x1f\x7f]")


def default_boardlog_dir() -> str:
    """$DESKHUB_VOICE_STATE_DIR/boardlog (default /var/lib/deskhub-voice/boardlog)."""
    state = os.environ.get("DESKHUB_VOICE_STATE_DIR", "").strip() or "/var/lib/deskhub-voice"
    return os.path.join(state, "boardlog")


_boardlog_lock = threading.Lock()


def append_boardlog(dirpath, lines, received=None, max_bytes=BOARDLOG_MAX_ROTATE) -> None:
    """Append lines to dirpath/board.log, each with the receive time (UTC, one stamp per
    request). Control characters become spaces and lines are cut at BOARDLOG_LINE_MAX."""
    os.makedirs(dirpath, exist_ok=True)
    stamp = (received or datetime.now(timezone.utc)).strftime("%Y-%m-%dT%H:%M:%SZ")
    out = "".join(
        f"{stamp} {BOARDLOG_CONTROL.sub(' ', line)[:BOARDLOG_LINE_MAX]}\n" for line in lines
    ).encode("utf-8", errors="replace")  # lone surrogates from JSON become "?"
    if not out:
        return
    path = os.path.join(dirpath, "board.log")
    with _boardlog_lock:
        try:
            size = os.path.getsize(path)
        except OSError:
            size = 0
        if size and size + len(out) > max_bytes:
            os.replace(path, path + ".1")
        with open(path, "ab") as f:
            f.write(out)


def make_server(bind, token, model, detector=None, langs=None, debug_dir=None,
                whisper_url=None, cpu_loader=None, answers=True, llm=None, tts=None,
                memory=None, chat=ollama_chat, chat_stream=ollama_chat_stream,
                clock=time.monotonic, boardlog_dir=None) -> ThreadingHTTPServer:
    """whisper_url set: GPU backend first; the CPU models (model/detector, or cpu_loader(langs)
    when model is None) are only used, and then loaded, on a GPU failure.

    answers: serve /v1/answer with the Ollama settings llm (default from env), tts (default
    Piper from env) and memory (default a fresh Memory, shared by all requests). Each answer
    must finish within ANSWER_DEADLINE seconds of clock().

    boardlog_dir: where /v1/boardlog appends (default default_boardlog_dir()).
    """
    langs = langs or ["de"]
    boardlog_dir = boardlog_dir or default_boardlog_dir()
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
            if self.path == "/v1/boardlog":
                return self._boardlog()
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
            if "application/x-ndjson" in (self.headers.get("Accept") or "").lower():
                return self._answer_stream(text.strip(), req.get("language"), ctx, n)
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

        def _stream_start(self):
            """200 NDJSON, chunked. Sent with the first spoken piece, so earlier errors stay JSON."""
            self.send_response(200)
            self.send_header("Content-Type", "application/x-ndjson")
            self.send_header("Transfer-Encoding", "chunked")
            self.send_header("Connection", "close")
            self.end_headers()
            self.close_connection = True
            self._status = 200

        def _stream_line(self, obj):
            line = (json.dumps(obj, ensure_ascii=False) + "\n").encode("utf-8")
            self.wfile.write(b"%x\r\n" % len(line) + line + b"\r\n")
            self.wfile.flush()

        def _stream_end(self):
            self.wfile.write(b"0\r\n\r\n")
            self.wfile.flush()

        def _answer_stream(self, text, language, ctx, n):
            """/v1/answer with Accept: application/x-ndjson. Caller holds answer_lock; it is
            released here before the final line. The LLM runs in a thread and hands over
            pieces; each piece is synthesized and sent while the LLM keeps streaming."""
            t0 = time.monotonic()
            cancel = threading.Event()  # set on client disconnect or when the LLM goes silent
            result = {}
            pieces = queue.Queue()
            held = [True]  # answer_lock is released exactly once, by release()

            def release():
                if held[0]:
                    held[0] = False
                    answer_lock.release()

            started = False
            loud = Loudness()
            clips = 0
            pad = 0.0  # silence owed before the next clip (pause after the previous piece)
            finished = threading.Event()  # ends the disconnect watch
            try:
                deadline = clock() + ANSWER_DEADLINE
                lang = resolve_language(text, language, memory)

                def produce():
                    end = ("error", RuntimeError("answer stopped"))  # if nothing else sets it
                    try:
                        for piece in answer_stream(llm, text, lang, ctx, memory, chat_stream,
                                                   deadline, clock, result, cancel):
                            pieces.put(("piece", piece))
                        end = ("done", None)
                    except Exception as e:
                        end = ("error", e)
                    finally:
                        pieces.put(end)  # the consumer always gets an end

                threading.Thread(target=produce, daemon=True, name="answer-llm").start()
                threading.Thread(target=self._watch_disconnect, args=(cancel, finished),
                                 daemon=True, name="answer-watch").start()
                timed_out = False
                while True:
                    if cancel.is_set():  # client gone: leave now, so answer_lock frees at once
                        print("voice: answer client disconnected", file=sys.stderr, flush=True)
                        self._quiet_end(started)
                        return n
                    try:
                        kind, val = pieces.get(timeout=0.2)
                    except queue.Empty:
                        if clock() < deadline + 1.0:  # the producer has until deadline + 1 s
                            continue
                        cancel.set()  # the producer did not report by the deadline
                        timed_out = True
                        kind, val = "error", LlmError("deadline")
                    if kind != "piece":
                        break
                    if not started:
                        self._stream_start()
                        started = True
                    audio = stream_clip(tts, val, lang, deadline, clock, cancel)
                    pcm = trim_clip_pcm(loud.pcm(audio)) if audio is not None else b""
                    if pcm:
                        if clips and pad > 0:
                            pcm = bytes(2 * round(pad * TTS_RATE)) + pcm
                        pcm = pcm[: 2 * TTS_RATE * TTS_MAX_SECS]
                        self._stream_line({"audio_b64": base64.b64encode(pcm).decode("ascii")})
                        clips += 1
                    pad = gap_after(val)
                if cancel.is_set() and not timed_out:  # client gone during the last step: no result
                    print("voice: answer client disconnected", file=sys.stderr, flush=True)
                    self._quiet_end(started)
                    return n
                if kind == "error":
                    err = "llm unavailable" if isinstance(val, LlmError) else "answer failed"
                    print(f"voice: answer failed: {type(val).__name__}", file=sys.stderr, flush=True)
                    if not started:  # nothing sent yet: a normal JSON error reply
                        release()
                        self._send(502 if err == "llm unavailable" else 500, {"error": err})
                        return n
                    self._stream_line({"error": err})
                    self._stream_end()
                    return n
                memory.add(text, result["answer"], lang)
                release()  # free before the final line: the client may ask again at once
                if not started:
                    self._stream_start()
                self._stream_line({"answer": result["answer"], "language": lang,
                                   "timer_seconds": result.get("timer")})
                self._stream_end()
                print(
                    f"voice: answer language={lang} tools={','.join(result.get('used') or []) or '-'} "
                    f"timer={'yes' if result.get('timer') else 'no'} clips={clips} "
                    f"ms={int((time.monotonic() - t0) * 1000)}",
                    file=sys.stderr,
                    flush=True,
                )
                return n
            except OSError:  # the client went away: stop the LLM and the synthesis
                cancel.set()
                print("voice: answer client disconnected", file=sys.stderr, flush=True)
                return n
            except Exception as e:
                cancel.set()
                print(f"voice: answer failed: {type(e).__name__}", file=sys.stderr, flush=True)
                if not started:
                    release()
                    self._send(500, {"error": "answer failed"})
                else:
                    self._stream_line({"error": "answer failed"})
                    self._stream_end()
                return n
            finally:
                finished.set()
                release()

        def _quiet_end(self, started):
            """The client is gone (or nothing is left to say): end a started chunked body, best effort."""
            if started:
                try:
                    self._stream_end()
                except OSError:
                    pass

        def _watch_disconnect(self, cancel, finished):
            """Sets cancel when the client closes its end while an answer is made, so a synth in
            progress stops too (writes only notice the close after the synth). Peeks only."""
            sock = self.connection
            while not cancel.is_set() and not finished.is_set():
                try:
                    ready, _, _ = select.select([sock], [], [], 0.2)
                except (OSError, ValueError):
                    return
                if not ready:
                    continue
                try:
                    data = sock.recv(1, socket.MSG_PEEK)
                except OSError:
                    data = b""
                # EOF: the client has gone. A client that only half-closes (shutdown(SHUT_WR))
                # looks the same and is cancelled too; the app never half-closes.
                if not data:
                    cancel.set()
                return  # readable with data (not expected from this client): stop watching

        def _boardlog(self):
            """POST {"lines": [str], "from": int}: appended to the board log. Lines are not
            logged to the journal (only the request line and sizes, see _log)."""
            data, n = self._read_body(BOARDLOG_MAX_BODY)
            if data is None:
                return n
            try:
                req = json.loads(data.decode("utf-8"))
            except ValueError:
                self._send(400, {"error": "bad json"})
                return n
            lines = req.get("lines") if isinstance(req, dict) else None
            frm = req.get("from") if isinstance(req, dict) else None
            if not isinstance(lines, list) or not all(isinstance(x, str) for x in lines):
                self._send(400, {"error": "lines required"})
                return n
            if isinstance(frm, bool) or not isinstance(frm, int) or frm < 0:
                self._send(400, {"error": "from required"})
                return n
            try:
                append_boardlog(boardlog_dir, lines)
            except ValueError:
                self._send(400, {"error": "bad text"})
                return n
            except OSError as e:
                print(f"voice: board log write failed: {type(e).__name__}",
                      file=sys.stderr, flush=True)
                self._send(500, {"error": "write failed"})
                return n
            self.send_response(204)
            self.end_headers()
            self._status = 204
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
                # The wake word is not part of the question; the debug save keeps the raw text.
                self._send(200, {"text": strip_wake_word(text), "language": lang})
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
    tts = Tts()
    srv = make_server((host or "0.0.0.0", int(port)), token, model, detector, langs, debug_dir,
                      whisper_url, answers=answers, llm=llm, tts=tts)
    if answers:
        print(f"deskhub-voice: answers ON: {llm['model']} at {llm['url']}", file=sys.stderr, flush=True)
        warm_llm(llm)
        prewarm_timer_tts(tts, after=warm_tts(tts), busy=srv.answer_lock.locked)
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
