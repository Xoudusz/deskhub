# deskhub voice service

Small HTTP service that turns a short German or English recording into text (faster-whisper, CPU, `small` model; optionally whisper.cpp on an NVIDIA GPU, see [GPU (whisper.cpp)](#gpu-whispercpp)). The PC app POSTs raw PCM and shows the text on the board.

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
| `DESKHUB_VOICE_DEBUG_DIR` | unset (off) | if set, each transcription saves `<UTC time>-<hex>.wav` + `.json` (language, detector probabilities, backend `gpu`/`cpu`, timings, text) there, mode 0600; files older than 24 h are deleted on each save |
| `DESKHUB_VOICE_WHISPER_URL` | unset (CPU) | base URL of a local whisper.cpp `whisper-server`, e.g. `http://127.0.0.1:8910`. Set: GPU backend first, CPU models load only on a GPU failure. Unset: CPU only, as before |
| `HF_HOME` | - | model download cache |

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
