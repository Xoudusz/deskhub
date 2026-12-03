// Speaker on the ESP32-P4-WIFI6-Touch-LCD-4.3: ES8311 codec over I2C (the touch
// bus) and I2S, amplifier enabled on GPIO53. Pins and codec settings follow
// Waveshare's BSP (esp32_p4_wifi6_touch_lcd_4_3 1.0.1). Sounds are synthesised
// here, so there are no sound files; the codec is opened per sound, so the
// amplifier is off (no hiss) while nothing plays. Spoken answers from the app (audio_play_pcm)
// play on the same task, a chunk at a time.
//
// Microphone: ES7210 ADC on the same I2C bus and I2S port (duplex, data in on GPIO11),
// as in the BSP. It records for voice input (voice.c) and feeds the wake word (wake.c). It is
// powered only while something wants it: a recording, or the wake word listener (see mic_task).
#include <math.h>
#include <stdatomic.h>
#include <stdlib.h>
#include <string.h>

#include "audio.h"
#include "board.h"
#include "driver/i2s_std.h"
#include "esp_codec_dev.h"
#include "esp_codec_dev_defaults.h"
#include "esp_heap_caps.h"
#include "esp_log.h"
#include "freertos/FreeRTOS.h"
#include "freertos/queue.h"
#include "freertos/semphr.h"
#include "freertos/task.h"

static const char *TAG = "audio";

#define PIN_MCLK  13
#define PIN_BCLK  12
#define PIN_WS    10
#define PIN_DOUT  9
#define PIN_DIN   11
#define PIN_PA    53
#define RATE      16000
#define CHUNK     256          // frames per write (16 ms)

// Microphone gain (ES7210 PGA, 0-37.5 dB). Tune on the board if speech is too quiet
// or clips.
#define MIC_GAIN_DB 36.0f
#define MIC_SETTLE_MS 50      // dropped after open: ES7210 power-up pop
#define REC_CHUNK   320        // frames per read (20 ms)
#define REC_MAX     (AUDIO_REC_RATE * AUDIO_REC_MAX_MS / 1000)   // samples (mono)

static esp_codec_dev_handle_t s_dev;
static QueueHandle_t s_queue;
static volatile int s_volume = 60;

static esp_codec_dev_handle_t s_mic;   // NULL: no microphone
static TaskHandle_t s_mic_task;
static int16_t *s_rec_buf;             // REC_MAX samples in PSRAM, allocated on first use
static volatile size_t s_rec_len;      // published by the release store of s_rec_done
// Shared between the UI, the mic task and the audio task. s_rec_running and s_playing use
// sequentially consistent stores and loads: each side stores its own flag, then reads the
// other's, so a sound and a recording never both see the I2S port free.
static atomic_bool s_rec_running, s_rec_stop, s_rec_drop, s_rec_done;
static atomic_bool s_rec_external;     // wake.c pushes the samples (audio_rec_push); the mic task stores nothing
static atomic_bool s_rec_log_due;      // an external recording ended in audio_rec_push: audio_rec_log_end logs it
static size_t s_rec_log_n;             // that recording's snapshot (taken at the refusal, under the caller's lock)
static int s_rec_log_peak_l, s_rec_log_peak_r;
static bool s_rec_log_drop;
static atomic_bool s_playing;          // the audio task has the output device open (or is about to)
static volatile int s_rec_level;
static int s_peak_l, s_peak_r;         // mic task only, during a raw recording
static volatile audio_mic_listener_t s_listener;   // wake.c: every mic chunk while set
static atomic_bool s_mic_open;         // the mic task has the ES7210 open (set and cleared by the mic task)
#define PLAY_WAIT_MS 200               // longest a recording waits for a sound to stop

// Queue messages: a sound_t, or MSG_CLIP for the spoken answer.
#define MSG_CLIP SOUND_COUNT

// Spoken answers (audio_play_pcm): mono 16 kHz PCM in PSRAM, played in arrival order from a
// FIFO of up to CLIP_QUEUE_MAX clips. s_clip_mx guards the queue, its count and the
// generation; the audio task copies one chunk at a time under it, so the UI and the web
// socket task can stop or enqueue without waiting for the playback. The head clip is the
// one playing. Each buffer is freed exactly once: on its natural end (clip_pop), or when
// the queue is taken (clips_take_locked: stop, alarm, drop).
#define CLIP_QUEUE_MAX 16      // the app caps an answer at 60 s, in clips of up to 15 s
typedef struct {
    int16_t *buf;
    size_t len;
} clip_t;
static SemaphoreHandle_t s_clip_mx;
static clip_t s_clips[CLIP_QUEUE_MAX];
static int s_clip_count;               // entries in s_clips
static uint32_t s_clip_gen;            // bumped whenever the queue is taken (stop, alarm, drop)
static atomic_bool s_clip_active;      // queued or playing

// One note: frequency, length, how fast it fades (time constant), overtone mix.
typedef struct {
    float hz;
    int ms;
    float tau_ms;
    float overtone;   // share of the 2nd and 3rd harmonics (bell-like when > 0)
} note_t;

typedef struct {
    const note_t *notes;
    int count;
    int gap_ms;       // silence between notes
} tune_t;

// Mostly pure tones with a touch of overtone: brighter mixes sounded harsh on the
// board's small speaker.
static const note_t CHIME[] = {{880.0f, 200, 140, 0.05f}, {1318.5f, 480, 240, 0.05f}};
static const note_t BELL[] = {{659.3f, 1200, 420, 0.25f}};
static const note_t BEEP[] = {{988.0f, 110, 1000, 0.08f}, {988.0f, 110, 1000, 0.08f}};
static const note_t SOFT[] = {{523.3f, 300, 220, 0.0f}, {659.3f, 420, 280, 0.0f}};

static const tune_t TUNES[SOUND_COUNT] = {
    [SOUND_CHIME] = {CHIME, 2, 0},
    [SOUND_BELL] = {BELL, 1, 0},
    [SOUND_BEEP] = {BEEP, 2, 70},
    [SOUND_SOFT] = {SOFT, 2, 20},
};

// Writes `frames` stereo frames from `buf`. Returns false when a newer sound is
// waiting or a recording started, so the current one stops (within one chunk, 16 ms).
static bool write_frames(int16_t *buf, int frames)
{
    esp_codec_dev_write(s_dev, buf, frames * 2 * sizeof(int16_t));
    return uxQueueMessagesWaiting(s_queue) == 0 && !atomic_load(&s_rec_running);
}

static bool play_note(const note_t *n, int16_t *buf)
{
    const int total = RATE * n->ms / 1000;
    // Gentle start and end (raised cosine): no click when a note starts or stops.
    int attack = RATE * 15 / 1000;
    int release = RATE * 60 / 1000;
    if (attack + release > total) attack = release = total / 2;
    const float w = 2.0f * (float)M_PI * n->hz / RATE;
    const float decay = expf(-1000.0f / (n->tau_ms * RATE));
    float env = 1.0f;
    for (int i = 0; i < total;) {
        int frames = total - i < CHUNK ? total - i : CHUNK;
        for (int k = 0; k < frames; k++, i++) {
            float a = env;
            if (i < attack) a *= 0.5f - 0.5f * cosf((float)M_PI * i / attack);
            if (total - i < release) a *= 0.5f - 0.5f * cosf((float)M_PI * (total - i) / release);
            float t = w * i;
            float s = sinf(t) + n->overtone * (0.6f * sinf(2.0f * t) + 0.4f * sinf(3.0f * t));
            int16_t v = (int16_t)(s / (1.0f + n->overtone) * a * 0.6f * 32767.0f);
            buf[2 * k] = v;
            buf[2 * k + 1] = v;
            env *= decay;
        }
        if (!write_frames(buf, frames)) return false;
    }
    return true;
}

static bool silence(int ms, int16_t *buf)
{
    memset(buf, 0, CHUNK * 2 * sizeof(int16_t));
    for (int left = RATE * ms / 1000; left > 0; left -= CHUNK) {
        if (!write_frames(buf, left < CHUNK ? left : CHUNK)) return false;
    }
    return true;
}

// Waits until the mic task has closed the ES7210: it does so as soon as s_playing is set, so the
// speaker never opens the duplex I2S port while a mic read is running. Bounded: false on timeout.
#define MIC_CLOSE_WAIT_MS 300
static bool wait_mic_closed(void)
{
    const TickType_t t0 = xTaskGetTickCount();
    while (atomic_load(&s_mic_open)) {
        if (xTaskGetTickCount() - t0 > pdMS_TO_TICKS(MIC_CLOSE_WAIT_MS)) return false;
        vTaskDelay(1);
    }
    return true;
}

static void play(sound_t s)
{
    if (s <= SOUND_OFF || s >= SOUND_COUNT || !TUNES[s].notes) return;
    static int16_t buf[CHUNK * 2];
    esp_codec_dev_sample_info_t fs = {
        .bits_per_sample = 16,
        .channel = 2,
        .channel_mask = 0x03,
        .sample_rate = RATE,
        .mclk_multiple = 256,
    };
    // Claim the port first, then look for a recording (see s_playing): the rec task does the
    // same the other way round, so at most one of the two opens a device.
    atomic_store(&s_playing, true);
    if (atomic_load(&s_rec_running)) {
        atomic_store(&s_playing, false);
        return;
    }
    if (!wait_mic_closed()) {
        ESP_LOGW(TAG, "mic still open: sound skipped");
        atomic_store(&s_playing, false);
        return;
    }
    if (esp_codec_dev_open(s_dev, &fs) != ESP_CODEC_DEV_OK) {
        ESP_LOGW(TAG, "codec open failed");
        atomic_store(&s_playing, false);
        return;
    }
    esp_codec_dev_set_out_vol(s_dev, s_volume);
    const tune_t *t = &TUNES[s];
    bool go = silence(20, buf);   // let the amplifier settle
    for (int i = 0; go && i < t->count; i++) {
        go = play_note(&t->notes[i], buf);
        if (go && t->gap_ms && i + 1 < t->count) go = silence(t->gap_ms, buf);
    }
    if (go) silence(40, buf);     // flush the DMA buffers before the amp goes off
    esp_codec_dev_close(s_dev);
    atomic_store(&s_playing, false);
}

static void queue_msg_locked(int msg);

// Takes every queued clip out of the queue (s_clip_mx held) and bumps the generation so a
// playing clip stops at its next chunk. Copies the pointers to `out` (CLIP_QUEUE_MAX entries)
// for the caller to free after unlocking; returns how many.
static size_t clips_take_locked(clip_t *out)
{
    const size_t n = (size_t)s_clip_count;
    memcpy(out, s_clips, n * sizeof(clip_t));
    s_clip_count = 0;
    s_clip_gen++;
    atomic_store(&s_clip_active, false);
    return n;
}

// Removes the head clip after it played to its end, if the queue is still generation `gen`
// and that clip is still the head. Frees it outside the lock.
static void clip_pop(uint32_t gen, const int16_t *played)
{
    int16_t *done = NULL;
    xSemaphoreTake(s_clip_mx, portMAX_DELAY);
    if (gen == s_clip_gen && s_clip_count > 0 && s_clips[0].buf == played) {
        done = s_clips[0].buf;
        memmove(&s_clips[0], &s_clips[1], (size_t)(s_clip_count - 1) * sizeof(clip_t));
        s_clip_count--;
        if (s_clip_count == 0) atomic_store(&s_clip_active, false);
    }
    xSemaphoreGive(s_clip_mx);
    free(done);
}

// Drops every queued clip of generation `gen` (playback could not start). Frees outside the lock.
static void clip_drop_all(uint32_t gen)
{
    clip_t taken[CLIP_QUEUE_MAX];
    xSemaphoreTake(s_clip_mx, portMAX_DELAY);
    size_t n = gen == s_clip_gen ? clips_take_locked(taken) : 0;
    xSemaphoreGive(s_clip_mx);
    for (size_t i = 0; i < n; i++) free(taken[i].buf);
}

// Plays the queued clips in order on one codec session: the device stays open between
// clips, so there is no gap or reopen click. Returns when the queue is empty, stopped or
// interrupted by a sound message.
static void play_clip(void)
{
    static int16_t buf[CHUNK * 2];
    xSemaphoreTake(s_clip_mx, portMAX_DELAY);
    const uint32_t gen = s_clip_gen;
    const bool have = s_clip_count > 0;
    xSemaphoreGive(s_clip_mx);
    if (!have) return;   // stopped before it started
    esp_codec_dev_sample_info_t fs = {
        .bits_per_sample = 16,
        .channel = 2,
        .channel_mask = 0x03,
        .sample_rate = RATE,
        .mclk_multiple = 256,
    };
    // Same handshake with the recorder as play().
    atomic_store(&s_playing, true);
    if (atomic_load(&s_rec_running)) {
        atomic_store(&s_playing, false);
        clip_drop_all(gen);
        return;
    }
    if (!wait_mic_closed()) {
        ESP_LOGW(TAG, "mic still open: spoken answer dropped");
        atomic_store(&s_playing, false);
        clip_drop_all(gen);
        return;
    }
    if (esp_codec_dev_open(s_dev, &fs) != ESP_CODEC_DEV_OK) {
        ESP_LOGW(TAG, "codec open failed");
        atomic_store(&s_playing, false);
        clip_drop_all(gen);
        return;
    }
    esp_codec_dev_set_out_vol(s_dev, s_volume);
    bool go = silence(20, buf);   // let the amplifier settle
    while (go) {
        // The head clip: its buffer is read under the lock only, so a stop can free it safely.
        const int16_t *head = NULL;
        size_t len = 0;
        xSemaphoreTake(s_clip_mx, portMAX_DELAY);
        if (s_clip_count > 0 && s_clip_gen == gen) {
            head = s_clips[0].buf;
            len = s_clips[0].len;
        }
        xSemaphoreGive(s_clip_mx);
        if (!head) break;   // queue empty, or stopped
        size_t pos = 0;
        while (go) {
            int frames = 0;
            xSemaphoreTake(s_clip_mx, portMAX_DELAY);
            if (s_clip_count > 0 && s_clip_gen == gen && s_clips[0].buf == head && pos < len) {
                frames = len - pos < CHUNK ? (int)(len - pos) : CHUNK;
                for (int k = 0; k < frames; k++) buf[2 * k] = buf[2 * k + 1] = head[pos + k];
            }
            xSemaphoreGive(s_clip_mx);
            if (frames == 0) break;   // played to the end, stopped or replaced
            pos += frames;
            go = write_frames(buf, frames);
        }
        if (!go || pos < len) break;   // interrupted: stopped, or a sound is waiting
        clip_pop(gen, head);           // played to the end: next clip, same device session
    }
    if (go) silence(40, buf);     // flush the DMA buffers before the amp goes off
    esp_codec_dev_close(s_dev);
    atomic_store(&s_playing, false);
    if (!go) {
        // Interrupted with clips still queued (a sound message was waiting): ask for another
        // round so they are not left "active" with nothing to play them.
        // Under the lock with the reset of queue_msg_locked(), so a full message queue
        // cannot lose the wake-up.
        xSemaphoreTake(s_clip_mx, portMAX_DELAY);
        if (s_clip_count > 0 && s_clip_gen == gen) queue_msg_locked(MSG_CLIP);
        xSemaphoreGive(s_clip_mx);
    }
}

static void audio_task(void *arg)
{
    (void)arg;
    int msg;
    for (;;) {
        if (xQueueReceive(s_queue, &msg, portMAX_DELAY) != pdTRUE) continue;
        if (msg == MSG_CLIP) play_clip();
        else play((sound_t)msg);
    }
}

// ---- microphone ------------------------------------------------------------------

// Stereo frames (left = MIC1, right = MIC2) to mono: the saturated sum of both. Returns the
// sum of squares of the mono samples (for the level) and tracks each side's peak.
static uint64_t downmix(const int16_t *lr, int16_t *mono, int frames, int *peak_l, int *peak_r)
{
    uint64_t sq = 0;
    for (int i = 0; i < frames; i++) {
        int l = lr[2 * i], r = lr[2 * i + 1];
        int m = l + r;
        if (m > 32767) m = 32767;
        else if (m < -32768) m = -32768;
        mono[i] = (int16_t)m;
        sq += (uint64_t)((int64_t)m * m);
        if (abs(l) > *peak_l) *peak_l = abs(l);
        if (abs(r) > *peak_r) *peak_r = abs(r);
    }
    return sq;
}

// Loudness 0-100: -48 dBFS (room hush) to +2 dBFS (loud speech), from the RMS. The window sits
// 12 dB above the old -60..-10 because of the 36 dB gain and the L+R sum.
static int level_from(uint64_t sq, int frames)
{
    if (frames <= 0) return 0;
    float rms = sqrtf((float)sq / (float)frames);
    if (rms < 1.0f) return 0;
    float db = 20.0f * log10f(rms / 32768.0f);
    int v = (int)((db + 48.0f) * 2.0f);
    return v < 0 ? 0 : v > 100 ? 100 : v;
}

// The end-of-recording log line: length and peaks only, never the audio itself.
static void rec_log_line(size_t n, int peak_l, int peak_r, bool failed, bool dropped)
{
    ESP_LOGI(TAG, "recorded %u samples (%u ms), peak L %d R %d%s%s", (unsigned)n, (unsigned)(n * 1000 / RATE),
             peak_l, peak_r, failed ? ", failed" : "", dropped ? ", dropped" : "");
}

static void rec_log(bool failed)
{
    rec_log_line(s_rec_len, s_peak_l, s_peak_r, failed, atomic_load(&s_rec_drop));
}

// Ends the recording's state (no log). The samples are kept unless it failed or was dropped.
static void rec_end_state(bool failed)
{
    const size_t n = s_rec_len;
    s_rec_level = 0;
    // Release: s_rec_len and the samples are visible to whoever sees s_rec_done.
    if (!failed && !atomic_load(&s_rec_drop) && n > 0) atomic_store_explicit(&s_rec_done, true, memory_order_release);
    // After s_rec_done (seq_cst, so also a release): a reader that sees "not running"
    // also sees "done". voice_poll() reads running first for that reason.
    atomic_store(&s_rec_running, false);
}

// Ends the recording in progress, with its log line (the mic task's raw recordings).
static void rec_finish(bool failed)
{
    rec_log(failed);
    rec_end_state(failed);
}

// Opens the ES7210 and drops its power-up pop. False when it does not open.
static bool mic_open(void)
{
    // Same format as the speaker (both share the I2S clocks in duplex): 16 kHz, 16 bit, stereo.
    esp_codec_dev_sample_info_t fs = {
        .bits_per_sample = 16,
        .channel = 2,
        .channel_mask = 0x03,
        .sample_rate = RATE,
        .mclk_multiple = 256,
    };
    if (esp_codec_dev_open(s_mic, &fs) != ESP_CODEC_DEV_OK) return false;
    esp_codec_dev_set_in_gain(s_mic, MIC_GAIN_DB);
    // Read and drop the first MIC_SETTLE_MS: not stored, not metered, not passed on.
    static int16_t settle[REC_CHUNK * 2];   // internal RAM: DMA copies land here first
    for (int left = RATE * MIC_SETTLE_MS / 1000; left > 0; left -= REC_CHUNK) {
        if (esp_codec_dev_read(s_mic, settle, sizeof(settle)) != ESP_CODEC_DEV_OK) {
            esp_codec_dev_close(s_mic);
            return false;
        }
    }
    return true;
}

// Closes the ES7210 (powers the ADC and the mics down) and tells wait_mic_closed().
static void mic_close_now(void)
{
    esp_codec_dev_close(s_mic);
    atomic_store(&s_mic_open, false);
}

// The mic task owns the ES7210 while something wants it: a raw recording (stored here) or the
// listener (wake.c, every chunk). It opens the device when wanted and closes it when not, so
// the ADC is powered only while needed. While a sound plays, the listener is paused (the mic
// closes); a raw recording waits for the sound to stop, as before.
static void mic_task(void *arg)
{
    (void)arg;
    static int16_t chunk[REC_CHUNK * 2];   // internal RAM: DMA copies land here first
    bool waiting = false;                  // a raw recording waits for a sound to stop
    TickType_t wait_t0 = 0;
    uint32_t listened = 0;
    for (;;) {
        const bool raw = atomic_load(&s_rec_running) && !atomic_load(&s_rec_external);
        const audio_mic_listener_t listen = s_listener;
        if (!raw && !listen) {
            if (atomic_load(&s_mic_open)) mic_close_now();
            ulTaskNotifyTake(pdTRUE, pdMS_TO_TICKS(100));
            continue;
        }
        if (atomic_load(&s_playing)) {
            // The speaker is claimed: close the mic so play() may open the output (wait_mic_closed).
            if (atomic_load(&s_mic_open)) mic_close_now();
            // A raw recording waits for the sound to close the output device (it stops within
            // one chunk once the recording started); give up after PLAY_WAIT_MS.
            if (raw) {
                if (!waiting) {
                    waiting = true;
                    wait_t0 = xTaskGetTickCount();
                } else if (xTaskGetTickCount() - wait_t0 > pdMS_TO_TICKS(PLAY_WAIT_MS)) {
                    ESP_LOGW(TAG, "speaker still busy: recording skipped");
                    waiting = false;
                    rec_finish(true);
                }
            }
            vTaskDelay(1);
            continue;
        }
        waiting = false;
        if (!atomic_load(&s_mic_open)) {
            // Flag first, then the open, then the check of s_playing: play() stores s_playing and
            // then reads this flag (wait_mic_closed), so one of the two always sees the other.
            atomic_store(&s_mic_open, true);
            if (!mic_open()) {
                atomic_store(&s_mic_open, false);
                ESP_LOGW(TAG, "mic open failed");
                if (raw) rec_finish(true);
                vTaskDelay(pdMS_TO_TICKS(200));   // no tight retry loop
                continue;
            }
            if (atomic_load(&s_playing)) {   // a sound claimed the speaker while the mic opened
                mic_close_now();
                continue;
            }
        }
        if (esp_codec_dev_read(s_mic, chunk, sizeof(chunk)) != ESP_CODEC_DEV_OK) {
            ESP_LOGW(TAG, "mic read failed");
            mic_close_now();
            if (raw) rec_finish(true);
            continue;
        }
        if (listen) {
            listen(chunk, REC_CHUNK);
            // Once, after the wake word has run a while: the mic task's stack headroom.
            if (++listened == 250) {
                ESP_LOGI(TAG, "mic task stack: %u words free at its low point", (unsigned)uxTaskGetStackHighWaterMark(NULL));
            }
        }
        if (!raw) continue;
        if (atomic_load(&s_rec_stop) || s_rec_len >= REC_MAX) {
            rec_finish(false);
            continue;
        }
        const size_t n = s_rec_len;
        const int frames = REC_MAX - n < REC_CHUNK ? (int)(REC_MAX - n) : REC_CHUNK;
        const uint64_t sq = downmix(chunk, s_rec_buf + n, frames, &s_peak_l, &s_peak_r);
        s_rec_len = n + frames;
        s_rec_level = level_from(sq, frames);
    }
}

// ES7210 on the touch bus, reading the I2S port's data in. A missing chip leaves s_mic NULL;
// the speaker keeps working.
static void mic_init(const audio_codec_data_if_t *data_if)
{
    audio_codec_i2c_cfg_t i2c_cfg = {
        .port = 1,
        .addr = ES7210_CODEC_DEFAULT_ADDR,
        .bus_handle = board_i2c_bus(),
    };
    const audio_codec_ctrl_if_t *ctrl_if = audio_codec_new_i2c_ctrl(&i2c_cfg);
    // Defaults as the BSP: slave mode, MIC1 + MIC2 (left / right slot), 30 dB.
    es7210_codec_cfg_t es = {.ctrl_if = ctrl_if};
    const audio_codec_if_t *codec = ctrl_if ? es7210_codec_new(&es) : NULL;
    if (!codec) {
        ESP_LOGW(TAG, "ES7210 not found: no microphone");
        return;
    }
    esp_codec_dev_cfg_t dev = {
        .dev_type = ESP_CODEC_DEV_TYPE_IN,
        .codec_if = codec,
        .data_if = data_if,
    };
    esp_codec_dev_handle_t mic = esp_codec_dev_new(&dev);
    if (!mic) return;
    // Open and close once: closing powers the ADC down, which creating it doesn't.
    esp_codec_dev_sample_info_t fs = {
        .bits_per_sample = 16, .channel = 2, .channel_mask = 0x03, .sample_rate = RATE, .mclk_multiple = 256,
    };
    if (esp_codec_dev_open(mic, &fs) != ESP_CODEC_DEV_OK) {
        ESP_LOGW(TAG, "mic open failed: no microphone");
        return;
    }
    esp_codec_dev_close(mic);
    // Core 0: lvgl owns core 1. The wake word feed (wake.c) runs in this task.
    if (xTaskCreatePinnedToCore(mic_task, "mic", 8192, NULL, 3, &s_mic_task, 0) != pdPASS) return;
    s_mic = mic;
    ESP_LOGI(TAG, "microphone ready");
}

bool audio_mic_available(void)
{
    return s_mic != NULL;
}

// Starts a recording: raw (the mic task stores the samples) or external (audio_rec_push).
static bool rec_begin(bool external)
{
    if (atomic_load(&s_rec_running)) return false;
    atomic_store(&s_rec_log_due, false);   // a stale log from an earlier external recording is not ours
    if (!s_rec_buf) {
        s_rec_buf = heap_caps_malloc(REC_MAX * sizeof(int16_t), MALLOC_CAP_SPIRAM | MALLOC_CAP_8BIT);
        if (!s_rec_buf) {
            ESP_LOGE(TAG, "no memory for a recording");
            return false;
        }
    }
    s_rec_len = 0;
    s_rec_level = 0;
    s_peak_l = s_peak_r = 0;
    atomic_store(&s_rec_done, false);
    atomic_store(&s_rec_stop, false);
    atomic_store(&s_rec_drop, false);
    atomic_store(&s_rec_external, external);
    // Running first, then drop queued sounds: a sound playing now stops at its next chunk,
    // and the mic task waits for it to close the output device. Never blocks here.
    atomic_store(&s_rec_running, true);
    xQueueReset(s_queue);
    // After the reset: a clip queued before it is freed here (not left "active" with its
    // message dropped), and audio_play_pcm() sees s_rec_running from now on.
    audio_stop_clip();   // no spoken answer into the recording
    if (s_mic_task) xTaskNotifyGive(s_mic_task);
    return true;
}

bool audio_rec_start(void)
{
    if (!s_mic) return false;
    return rec_begin(false);
}

bool audio_rec_start_external(void)
{
    if (!s_mic) return false;
    return rec_begin(true);
}

bool audio_rec_push(const int16_t *mono, size_t n)
{
    if (!atomic_load(&s_rec_running) || !atomic_load(&s_rec_external)) return false;
    if (atomic_load(&s_rec_stop) || s_rec_len >= REC_MAX) {
        // Called under wake.c's lock: no log here; audio_rec_log_end() logs the snapshot outside.
        // The snapshot is taken now: a tap-to-talk recording may start before the log runs.
        s_rec_log_n = s_rec_len;
        s_rec_log_peak_l = s_peak_l;
        s_rec_log_peak_r = s_peak_r;
        s_rec_log_drop = atomic_load(&s_rec_drop);
        atomic_store(&s_rec_log_due, true);
        rec_end_state(false);
        return false;
    }
    if (!mono || n == 0) return true;   // only checks for a stop
    if (n > REC_MAX - s_rec_len) n = REC_MAX - s_rec_len;
    int64_t sq = 0;
    int peak = 0;
    for (size_t i = 0; i < n; i++) {
        sq += (int64_t)mono[i] * mono[i];
        if (abs(mono[i]) > peak) peak = abs(mono[i]);
    }
    // Mono samples: the one peak is reported for both sides of the log line.
    if (peak > s_peak_l) s_peak_l = s_peak_r = peak;
    memcpy(s_rec_buf + s_rec_len, mono, n * sizeof(int16_t));
    s_rec_len += n;
    s_rec_level = level_from((uint64_t)sq, (int)n);
    return true;
}

void audio_mic_set_listener(audio_mic_listener_t fn)
{
    s_listener = fn;
    if (s_mic_task) xTaskNotifyGive(s_mic_task);
}

bool audio_output_busy(void)
{
    return atomic_load(&s_playing) || atomic_load(&s_clip_active);
}

void audio_rec_stop(void)
{
    atomic_store(&s_rec_stop, true);
}

void audio_rec_abort(void)
{
    atomic_store(&s_rec_drop, true);
    atomic_store(&s_rec_stop, true);
    atomic_store(&s_rec_done, false);
}

void audio_rec_log_end(void)
{
    if (atomic_exchange(&s_rec_log_due, false)) rec_log_line(s_rec_log_n, s_rec_log_peak_l, s_rec_log_peak_r, false, s_rec_log_drop);
}

bool audio_rec_active(void)
{
    return atomic_load(&s_rec_running);
}

bool audio_rec_finished(void)
{
    return atomic_load_explicit(&s_rec_done, memory_order_acquire);
}

int audio_rec_level(void)
{
    return s_rec_level;
}

const int16_t *audio_rec_take(size_t *samples)
{
    if (!atomic_load_explicit(&s_rec_done, memory_order_acquire)) {
        if (samples) *samples = 0;
        return NULL;
    }
    atomic_store(&s_rec_done, false);
    if (samples) *samples = s_rec_len;
    return s_rec_buf;
}

// ---- setup -----------------------------------------------------------------------

void audio_init(void)
{
    // Duplex on I2S0 (as the BSP): TX to the ES8311, RX from the ES7210, same clocks.
    i2s_chan_handle_t tx = NULL, rx = NULL;
    i2s_chan_config_t chan = I2S_CHANNEL_DEFAULT_CONFIG(I2S_NUM_0, I2S_ROLE_MASTER);
    chan.auto_clear = true;
    if (i2s_new_channel(&chan, &tx, &rx) != ESP_OK) {
        ESP_LOGE(TAG, "i2s channel");
        return;
    }
    i2s_std_config_t std = {
        .clk_cfg = I2S_STD_CLK_DEFAULT_CONFIG(RATE),
        .slot_cfg = I2S_STD_PHILIPS_SLOT_DEFAULT_CONFIG(I2S_DATA_BIT_WIDTH_16BIT, I2S_SLOT_MODE_STEREO),
        .gpio_cfg = {
            .mclk = PIN_MCLK,
            .bclk = PIN_BCLK,
            .ws = PIN_WS,
            .dout = PIN_DOUT,
            .din = PIN_DIN,
        },
    };
    std.clk_cfg.mclk_multiple = I2S_MCLK_MULTIPLE_256;
    if (i2s_channel_init_std_mode(tx, &std) != ESP_OK || i2s_channel_enable(tx) != ESP_OK) {
        ESP_LOGE(TAG, "i2s init");
        return;
    }
    // RX starts enabled as in the BSP; the microphone device disables it again when
    // mic_init() closes it, and enables it only while it records.
    if (i2s_channel_init_std_mode(rx, &std) != ESP_OK || i2s_channel_enable(rx) != ESP_OK) {
        ESP_LOGW(TAG, "i2s rx init: no microphone");
        rx = NULL;
    }
    audio_codec_i2s_cfg_t i2s_cfg = {.port = I2S_NUM_0, .tx_handle = tx, .rx_handle = rx};
    const audio_codec_data_if_t *data_if = audio_codec_new_i2s_data(&i2s_cfg);
    audio_codec_i2c_cfg_t i2c_cfg = {
        .port = 1,   // the touch bus (board_p4.c), already set up by board_init()
        .addr = ES8311_CODEC_DEFAULT_ADDR,
        .bus_handle = board_i2c_bus(),
    };
    const audio_codec_ctrl_if_t *ctrl_if = audio_codec_new_i2c_ctrl(&i2c_cfg);
    const audio_codec_gpio_if_t *gpio_if = audio_codec_new_gpio();
    if (!data_if || !ctrl_if || !gpio_if) {
        ESP_LOGE(TAG, "codec interfaces");
        return;
    }
    es8311_codec_cfg_t es = {
        .ctrl_if = ctrl_if,
        .gpio_if = gpio_if,
        .codec_mode = ESP_CODEC_DEV_WORK_MODE_DAC,
        .pa_pin = PIN_PA,
        .pa_reverted = false,
        .master_mode = false,
        .use_mclk = true,
        .hw_gain = {.pa_voltage = 5.0f, .codec_dac_voltage = 3.3f},
    };
    const audio_codec_if_t *codec = es8311_codec_new(&es);
    if (!codec) {
        ESP_LOGE(TAG, "ES8311 not found");
        return;
    }
    esp_codec_dev_cfg_t dev = {
        .dev_type = ESP_CODEC_DEV_TYPE_OUT,
        .codec_if = codec,
        .data_if = data_if,
    };
    s_dev = esp_codec_dev_new(&dev);
    if (!s_dev) return;
    s_queue = xQueueCreate(2, sizeof(int));
    s_clip_mx = xSemaphoreCreateMutex();
    if (!s_queue || !s_clip_mx || xTaskCreate(audio_task, "audio", 4096, NULL, 3, NULL) != pdPASS) {
        s_dev = NULL;
        return;
    }
    ESP_LOGI(TAG, "speaker ready");
    if (rx) mic_init(data_if);
}

bool audio_available(void)
{
    return s_dev != NULL;
}

void audio_set_volume(int volume)
{
    s_volume = volume < 0 ? 0 : volume > 100 ? 100 : volume;
}

// Every queue reset and send happens under s_clip_mx, together with the clip state it
// depends on: a sound can't reset the queue between a clip being marked active and its
// MSG_CLIP being queued, so an active clip always has its message waiting or playing.
// The one exception is the xQueueReset in audio_rec_start(). It is safe: s_rec_running is
// set before it, audio_play_clip() re-checks s_rec_running under the lock, and
// audio_stop_clip() runs after the reset.
static void queue_msg_locked(int msg)
{
    xQueueReset(s_queue);   // newest wins
    xQueueSend(s_queue, &msg, 0);
}

void audio_play(sound_t s)
{
    if (!s_dev || s <= SOUND_OFF || s >= SOUND_COUNT) return;
    if (atomic_load(&s_rec_running)) return;    // no sounds into the recording
    xSemaphoreTake(s_clip_mx, portMAX_DELAY);
    if (!atomic_load(&s_clip_active)) queue_msg_locked((int)s);   // never over a spoken answer
    xSemaphoreGive(s_clip_mx);
}

void audio_play_alarm(sound_t s)
{
    if (!s_dev || s <= SOUND_OFF || s >= SOUND_COUNT) return;
    if (atomic_load(&s_rec_running)) return;
    clip_t taken[CLIP_QUEUE_MAX];
    xSemaphoreTake(s_clip_mx, portMAX_DELAY);
    const size_t n = clips_take_locked(taken);   // the alarm wins over spoken answers
    queue_msg_locked((int)s);
    xSemaphoreGive(s_clip_mx);
    for (size_t i = 0; i < n; i++) free(taken[i].buf);
}

// Copies a spoken answer into PSRAM. Takes no lock, so callers copy before taking display_lock.
int16_t *audio_clip_copy(const int16_t *mono16k, size_t n)
{
    if (!mono16k || n == 0) return NULL;
    int16_t *copy = heap_caps_malloc(n * sizeof(int16_t), MALLOC_CAP_SPIRAM | MALLOC_CAP_8BIT);
    if (!copy) {
        ESP_LOGE(TAG, "no memory for a spoken answer");
        return NULL;
    }
    memcpy(copy, mono16k, n * sizeof(int16_t));
    return copy;
}

// Appends a copy from audio_clip_copy to the spoken-answer queue. Takes ownership: owned is
// freed on every refusal (recording, no speaker, queue full). Clips play in arrival order;
// nothing is cut off, and the queue holds up to CLIP_QUEUE_MAX clips.
bool audio_play_clip(int16_t *owned, size_t n)
{
    if (!owned || n == 0 || !s_dev || atomic_load(&s_rec_running)) {
        free(owned);
        return false;
    }
    xSemaphoreTake(s_clip_mx, portMAX_DELAY);
    // Checked again under the lock: audio_rec_start() sets s_rec_running, resets the queue,
    // then clears the clips under this lock, so a clip either sees the recording here or is
    // cleared after it.
    if (atomic_load(&s_rec_running) || s_clip_count >= CLIP_QUEUE_MAX) {
        const bool full = !atomic_load(&s_rec_running);
        xSemaphoreGive(s_clip_mx);
        free(owned);
        if (full) ESP_LOGW(TAG, "spoken answer queue full: clip of %u ms dropped", (unsigned)(n * 1000 / RATE));
        return false;
    }
    // An idle queue gets the message that starts the audio task. A busy one needs none: the
    // task is in play_clip() and takes the new clip when the head ends.
    const bool was_idle = s_clip_count == 0;
    s_clips[s_clip_count].buf = owned;
    s_clips[s_clip_count].len = n;
    s_clip_count++;
    atomic_store(&s_clip_active, true);
    if (was_idle) queue_msg_locked(MSG_CLIP);
    xSemaphoreGive(s_clip_mx);
    ESP_LOGI(TAG, "speaking %u ms", (unsigned)(n * 1000 / RATE));
    return true;
}

bool audio_play_pcm(const int16_t *mono16k, size_t n)
{
    if (!s_dev || atomic_load(&s_rec_running)) return false;
    int16_t *copy = audio_clip_copy(mono16k, n);
    return copy && audio_play_clip(copy, n);
}

void audio_stop_clip(void)
{
    if (!s_clip_mx) return;
    clip_t taken[CLIP_QUEUE_MAX];
    xSemaphoreTake(s_clip_mx, portMAX_DELAY);
    const size_t n = clips_take_locked(taken);
    xSemaphoreGive(s_clip_mx);
    for (size_t i = 0; i < n; i++) free(taken[i].buf);
}

bool audio_clip_active(void)
{
    return atomic_load(&s_clip_active);
}
