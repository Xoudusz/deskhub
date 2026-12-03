# deskhub voice service

Small HTTP service that turns a short German or English recording into text (faster-whisper, CPU, `small` model; optionally whisper.cpp on an NVIDIA GPU, see [GPU (whisper.cpp)](#gpu-whispercpp)). The PC app POSTs raw PCM and shows the text on the board. It can also answer the question with a local Ollama model and speak the answer with Supertonic (German) or Piper (English), see [Answers](#answers-ollama--piper).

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
- `POST /v1/answer`: JSON body `{"text": "...", "language": "de", "context": {...} | null}`, max 16 KiB, same Bearer auth. `context` is what the board knows: `now`, `weekday`, `city` (put into the system prompt) and `weather` (`temp`, `feels`, `cond`, `wind` at the top level for now; `today`/`tomorrow` with `hi`, `lo`, `cond`, `precip`) and `units` (`metric`/`imperial`). The weather goes into the system prompt as plain lines.
- `POST /v1/boardlog`: JSON body `{"lines": ["..."], "from": 0}`, max 64 KiB, same Bearer auth, 204 reply. The desktop app sends the board's log lines here (Settings > Board, when the voice service address is set). Lines are appended with the receive time (UTC) to `$DESKHUB_VOICE_STATE_DIR/boardlog/board.log` (default `/var/lib/deskhub-voice/boardlog`); at 5 MB the file moves to `board.log.1`. Control characters become spaces and lines are cut at 1024 characters. Line text is never written to the journal.
  - `200 {"answer": "...", "language": "de", "timer_seconds": 120 | null, "audio_b64": "..." | null}`. `audio_b64` is raw s16le mono 16 kHz PCM, base64, at most 15 s; `null` when speech synthesis failed. `timer_seconds` is set when the model started a timer (1 to 86400 s).
  - `400` bad JSON or empty text, `401`, `411`/`413` as above (413 above 16 KiB)
  - `502 {"error":"llm unavailable"}` when Ollama is down, times out or replies badly. The whole answer has a 40 s budget (the app waits 45 s): each Ollama round gets what is left (at most 30 s), and speech is skipped (`audio_b64` null) when under 3 s remain
  - Streamed form, only with the header `Accept: application/x-ndjson` (without it the reply is the single JSON above, unchanged). Errors known before speaking (401, 503, 400/411/413, 502 before the first text) stay plain JSON. Otherwise `200`, `Content-Type: application/x-ndjson`, chunked. One line per sentence: `{"audio_b64": "..."}` (s16le 16 kHz, at most 15 s; every clip after the first starts with the pause after the previous sentence), in order, then exactly one final line `{"answer": "...", "language": "de", "timer_seconds": 120 | null}`. If the answer fails after the first clip, the last line is `{"error": "..."}` instead. A sentence whose speech failed or had no time left has no line. Streamed clips use the same level rule: the first audible clip sets the gain, later clips keep it and are only turned down when they would pass the peak.
  - `503 {"error":"busy"}` while another answer runs (transcription has its own lock)
  - `404` when answers are off (`DESKHUB_VOICE_ANSWERS=0`)
- `GET /v1/health`: `{"ok": true}`, no auth.

Audio, questions and answers are never logged.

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
| `DESKHUB_VOICE_DEBUG_DIR` | unset (off) | if set, each transcription saves `<UTC time>-<hex>.wav` + `.json` (language, detector probabilities, backend `gpu`/`cpu`, timings, text) there, mode 0600; files older than 24 h are deleted on each save |
| `DESKHUB_VOICE_WHISPER_URL` | unset (CPU) | base URL of a local whisper.cpp `whisper-server`, e.g. `http://127.0.0.1:8910`. Set: GPU backend first, CPU models load only on a GPU failure. Unset: CPU only, as before |
| `DESKHUB_VOICE_ANSWERS` | `1` | `0` turns `/v1/answer` off (404) and skips the LLM warm-up |
| `DESKHUB_VOICE_OLLAMA_URL` | `http://127.0.0.1:11434` | Ollama base URL |
| `DESKHUB_VOICE_LLM` | `qwen2.5:3b` | Ollama chat model (needs tool support) |
| `DESKHUB_VOICE_OLLAMA_KEEP_ALIVE` | `30m` | how long Ollama keeps the model loaded after a request |
| `DESKHUB_VOICE_PIPER_DIR` | `/var/lib/deskhub-voice/piper` | folder with the Piper voices `en_US-lessac-high.onnx(.json)` and, when German uses Piper, `de_DE-kerstin-medium.onnx(.json)` |
| `DESKHUB_VOICE_DE_ENGINE` | `supertonic` | German voice engine: `supertonic` or `piper` (any other value falls back to `supertonic`) |
| `DESKHUB_VOICE_DE_VOICE` | `F1` (supertonic) / `de_DE-kerstin-medium` (piper) | German voice: a Supertonic style name such as `F1`, `F2`, `M1`, or a Piper voice name |
| `DESKHUB_VOICE_SUPERTONIC_DIR` | `/var/lib/deskhub-voice/supertonic` | Supertonic 3 model folder (`onnx/`, `voice_styles/`), read only |
| `HF_HOME` | - | model download cache |

## Answers (Ollama + Piper)

`POST /v1/answer` sends the question to a local Ollama chat model (`/api/chat`, temperature 0.3, at most 120 tokens, 2048 context). The system prompt asks for one or two short sentences in the question's language (German for `de`, English otherwise), no markdown, and to admit when it is unsure. One tool:

- `start_timer{seconds}`: starts a timer on the board (1 to 86400 s; other values are refused to the model).
- Timer fast path: a clear start request with a duration (`parse_timer`, e.g. "Stell einen Timer auf 5 Minuten", "Set a timer for 90 seconds") is answered without Ollama, with the confirmation "Timer für 5 Minuten, ab jetzt." / "1 minute 30 second timer, starting now." and the same `timer_seconds`; anything unclear (no unit, stop or questions, out of range) goes to the model.
- Weather is not a tool. A weather question (keyword match, see `is_weather_question`) with board weather in `context` gets a fixed sentence built from the board data, with no Ollama call (for example `Morgen leichter Regen, 3 bis 8 °C, Regen zu 70 %.`). If the asked day has no data it says so; that includes übermorgen, weekend, next week, and weekdays other than today or tomorrow (the board's weekday is used to tell which). Other questions get the weather lines (`Wetter jetzt: ...` and the like) in the system prompt, and the model answers only from those lines.

After a tool call the model gets one more round without tools to word the answer. The last 3 questions and answers are kept in RAM for 5 minutes, so follow-ups like "Und von Neuseeland?" work; a question under 3 words reuses the previous turn's language. Nothing is written to disk. At start the service loads the model in the background so the first question is fast. The German and English voices are loaded the same way (`warm_tts`): a question in the first seconds after start may wait until its voice has finished loading.

### Voices

| Language | Engine | Voice | Notes |
|---|---|---|---|
| `de` (default) | Supertonic 3 (`supertonic==1.3.1`) | `F1` | local ONNX, CPU, 44.1 kHz |
| `de` (`DESKHUB_VOICE_DE_ENGINE=piper`) | Piper | `de_DE-kerstin-medium` | fallback, no Supertonic needed |
| `en` and everything else | Piper | `en_US-lessac-high` | |

Every answer is resampled to 16 kHz (bandlimited FFT), peak-normalized to -6 dBFS (0.5) so all voices sit at the same level, and capped at 15 s. Silence stays silent. Supertonic German speech is split at sentence ends and commas (not inside numbers or after abbreviations such as "z. B."), each piece's own lead and trail silence is trimmed to 20 ms, and the pauses between pieces are 0.15 s after a sentence end and 0.06 s after a comma (no pause at the end). Pieces under three words join the next one. A synth that the deadline gave up on stops at the next piece; units and ranges are spelled out ("3 bis 8 Grad", "minus 3 Grad"). German speech reads "Timer" as "Taimer" (whole word, any case; display text unchanged). Synth results are cached in RAM (LRU, 64 entries), and the timer confirmations for 1 to 10, 12, 15, 20, 25, 30, 45 and 60 minutes are prewarmed after the voice warm-up.

German weather lines use German condition words (for example `Overcast` -> `bewölkt`, `Storm with hail` -> `Gewitter mit Hagel`); unknown words are passed on unchanged. Values come from the board already in the user's units (°F and mph when imperial).

A 3B model gets facts wrong sometimes; the prompt tells it to say when it is unsure, but check anything important.

### Install

```sh
ollama pull qwen2.5:3b
P=/var/lib/deskhub-voice/piper
H=https://huggingface.co/rhasspy/piper-voices/resolve/main
mkdir -p $P
curl -sfL $H/de/de_DE/kerstin/medium/de_DE-kerstin-medium.onnx -o $P/de_DE-kerstin-medium.onnx
curl -sfL $H/de/de_DE/kerstin/medium/de_DE-kerstin-medium.onnx.json -o $P/de_DE-kerstin-medium.onnx.json
curl -sfL https://huggingface.co/rhasspy/piper-voices/resolve/main/en/en_US/lessac/high/en_US-lessac-high.onnx -o $P/en_US-lessac-high.onnx
curl -sfL https://huggingface.co/rhasspy/piper-voices/resolve/main/en/en_US/lessac/high/en_US-lessac-high.onnx.json -o $P/en_US-lessac-high.onnx.json
chown -R deskhub-voice: $P

# Supertonic 3 weights (~400 MB), pinned revision; only the files the service loads
S=/var/lib/deskhub-voice/supertonic
/opt/deskhub-voice/venv/bin/python -c "
from huggingface_hub import snapshot_download
snapshot_download(repo_id='Supertone/supertonic-3', revision='724fb5abbf5502583fb520898d45929e62f02c0b',
    local_dir='$S', allow_patterns=['onnx/*', 'voice_styles/F1.json'])"
chown -R deskhub-voice: $S

/opt/deskhub-voice/venv/bin/pip install -r requirements.txt   # adds piper-tts and supertonic
systemctl restart deskhub-voice
```

The service never downloads Supertonic files itself: it needs `onnx/{duration_predictor,text_encoder,vector_estimator,vocoder}.onnx`, `onnx/tts.json`, `onnx/unicode_indexer.json` and `voice_styles/<voice>.json` in `DESKHUB_VOICE_SUPERTONIC_DIR`. If one is missing the German answer is spoken as `audio_b64: null` and the log names the error type.

The unit starts after `ollama.service` when it exists; Ollama is not required (answers return 502 while it is down).

```sh
curl -s -X POST http://SERVER:8792/v1/answer -H "Authorization: Bearer $TOKEN" \
  -H "Content-Type: application/json" -d '{"text":"Set a timer for two minutes","language":"en"}'
```

## GPU (whisper.cpp)

Why: the server's GTX 960 (Maxwell, compute 5.2) is too old for CTranslate2's CUDA build, so faster-whisper cannot use it. whisper.cpp (ggml) still supports it. With `large-v3-turbo` (q5_0) it is both better on mixed German/English and faster: about 3.3 s per clip on the GPU vs about 5 s for `small` on the CPU, using about 0.9 GB VRAM.

How the service uses it when `DESKHUB_VOICE_WHISPER_URL` is set:

- Silence gate: silero VAD (from faster-whisper, onnx only, no Whisper model) checks the clip first. No speech: empty text, no GPU call (turbo invents "Vielen Dank." on near-silence). Only the speech span (0.2 s before, 0.3 s after) is sent.
- `POST /inference` with `language=auto` (forcing `de` makes turbo translate English speech). If the detected language is not in `DESKHUB_VOICE_LANGS`, it asks again with the first allowed language.
- GPU server down, error status or bad JSON: the request falls back to the CPU path (`small` + `tiny` detector), which loads on the first fallback. The startup log line says which backend is active.

### Build (Ubuntu 24.04, NVIDIA driver already installed)

Only the CUDA 12.8 toolkit parts needed to build go into `/opt/whisper-cpp/cuda`: `cuda_nvcc`, `cuda_cudart` and `cuda_cccl` from NVIDIA's redist tarballs (https://developer.download.nvidia.com/compute/cuda/redist/, sha256 from `redistrib_12.8.1.json`) and cuBLAS from the `nvidia-cublas-cu12` pip wheel. Never install driver libraries (`libcuda`, `nvidia-driver-*`) from them: the host driver stays as it is.

```sh
T=/opt/whisper-cpp
python3 -m venv $T/venv
$T/venv/bin/pip install cmake ninja nvidia-cublas-cu12==12.8.5.5

# CUDA prefix: redist tarballs + cuBLAS (toolkit only, no driver libs)
B=https://developer.download.nvidia.com/compute/cuda/redist
D=$T/dl; P=$T/cuda; W=$T/venv/lib/python3.12/site-packages/nvidia
mkdir -p $D $P
for x in \
  "cuda_nvcc/linux-x86_64/cuda_nvcc-linux-x86_64-12.8.93-archive.tar.xz 9961b3484b6b71314063709a4f9529654f96782ad39e72bf1e00f070db8210d3" \
  "cuda_cudart/linux-x86_64/cuda_cudart-linux-x86_64-12.8.90-archive.tar.xz 8d566b5fe745c46842dc16945cf36686227536decd2302c372be86da37faca68" \
  "cuda_cccl/linux-x86_64/cuda_cccl-linux-x86_64-12.8.90-archive.tar.xz 0740e9e01e4f15e17c5ab8d68bba4f8ec0eb6b84edccba4ac45112d2d2174e4b"; do
  set -- $x; f=$D/$(basename $1)
  curl -sfL $B/$1 -o $f
  echo "$2  $f" | sha256sum -c -
  tar -xJf $f -C $P --strip-components=1
done
mkdir -p $P/lib $P/include
cp -alr $W/cublas/include/. $P/include/
cp -alr $W/cublas/lib/. $P/lib/
rm -rf $P/lib/__init__.py $P/lib/__pycache__
(cd $P/lib && ln -sfn libcublas.so.12 libcublas.so && ln -sfn libcublasLt.so.12 libcublasLt.so)
ln -sfn lib $P/lib64

# whisper.cpp v1.9.6, CUDA for compute 5.2 only
export PATH=$P/bin:$T/venv/bin:$PATH CUDA_PATH=$P CUDAToolkit_ROOT=$P
git clone --depth 1 --branch v1.9.6 https://github.com/ggml-org/whisper.cpp.git $T/src
cmake -S $T/src -B $T/build -G Ninja \
  -DCMAKE_BUILD_TYPE=Release -DGGML_CUDA=ON -DCMAKE_CUDA_ARCHITECTURES=52 \
  -DCMAKE_CUDA_COMPILER=$P/bin/nvcc -DCUDAToolkit_ROOT=$P -DGGML_NATIVE=ON \
  -DWHISPER_BUILD_TESTS=OFF -DCMAKE_BUILD_RPATH=$P/lib -DCMAKE_INSTALL_RPATH=$P/lib
cmake --build $T/build -j4 --target whisper-server

# model (~550 MB) from Hugging Face ggerganov/whisper.cpp
mkdir -p $T/models
curl -sfL https://huggingface.co/ggerganov/whisper.cpp/resolve/main/ggml-large-v3-turbo-q5_0.bin \
  -o $T/models/ggml-large-v3-turbo-q5_0.bin
echo "394221709cd5ad1f40c46e6031ca61bce88931e6e088c188294c6d5a55ffa7e2  $T/models/ggml-large-v3-turbo-q5_0.bin" | sha256sum -c -
```

### Run

```sh
cp whisper-server.service /etc/systemd/system/
systemctl daemon-reload
systemctl enable --now whisper-server
systemctl edit deskhub-voice   # add the two lines below
#   [Service]
#   Environment=DESKHUB_VOICE_WHISPER_URL=http://127.0.0.1:8910
systemctl restart deskhub-voice
journalctl -u deskhub-voice -n 5   # "backend GPU whisper.cpp at http://127.0.0.1:8910"
```

`whisper-server` listens on 127.0.0.1:8910 only and runs as `deskhub-voice` with the same hardening as the voice service, except `PrivateDevices` (it needs `/dev/nvidia*`). Remove the drop-in line to go back to CPU only.
