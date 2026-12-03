// Wake word "Computer" on the ESP32-P4 board (wake.h). Data flow:
//   mic task (audio.c, core 0): 20 ms stereo chunks -> on_mic: AFE feed, in the AFE's feed size;
//     during a wake recording also the raw mic mix (L+R, as tap-to-talk) -> audio_rec_push
//   fetch task (this file, core 0): AFE fetch in the AFE's fetch size, as samples arrive -> wake word, VAD
//   recording -> voice_poll (voice.c) -> upload
// Every AFE call except fetch runs under s_afe_mx, so no control call races a feed. The fetch
// task makes the control calls and ends recordings; other tasks only set flags and notify it.
// audio_rec_push is called only by the mic task (on_mic), or by the fetch task after s_rec_raw is
// cleared, both under s_rec_mx: one writer at a time. The mic task never ends a recording itself:
// a refused push sets s_rec_gone, and the fetch task ends it (tick).
#include "wake.h"

#include <stdarg.h>
#include <stdatomic.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

#include "audio.h"
#include "display.h"
#include "esp_afe_config.h"
#include "esp_afe_sr_iface.h"
#include "esp_afe_sr_models.h"
#include "esp_err.h"
#include "esp_heap_caps.h"
#include "esp_log.h"
#include "esp_partition.h"
#include "esp_timer.h"
#include "esp_vad.h"
#include "esp_vadn_models.h"
#include "esp_wn_iface.h"
#include "esp_wn_models.h"
#include "freertos/FreeRTOS.h"
#include "freertos/semphr.h"
#include "freertos/task.h"
#include "cJSON.h"
#include "hub_server.h"
#include "hubcfg.h"
#include "model_path.h"
#include "voice.h"

static const char *TAG = "wake";

// The speech models (wake word, VAD) are in the app image (main/CMakeLists.txt) and copied at
// boot into a runtime partition "model" at MODEL_PART_OFF, right after ota_1 in partitions.csv.
// partitions.csv must never grow into [MODEL_PART_OFF, MODEL_PART_OFF + MODEL_PART_MAX): the
// table cannot change over OTA, so this region is kept out of it on purpose.
#define MODEL_PART_OFF 0xE20000
#define MODEL_PART_MAX (2 * 1024 * 1024)
#define MODEL_LABEL "model"   // esp_srmodel_init() finds the partition by this label
#define MODEL_PIECE 4096      // compare and write in pieces of one flash sector

extern const uint8_t _binary_srmodels_bin_start[];
extern const uint8_t _binary_srmodels_bin_end[];

#define MIC_CHANNELS 2
#define RAW_CHUNK 320         // frames per mic chunk handed to on_mic (audio.c REC_CHUNK)
#define FEED_MAX 2048        // largest AFE feed chunk, samples per channel (checked at start)
// Wake word sensitivity, 0.4 to 0.9999: higher = fewer false wakes, harder to trigger.
// 0.5 with the aggressive mode (95) woke about every 30 min with nobody talking (board test
// 2026-12-03). 0.6 with the normal mode (90) is not tested on the board yet.
#define WAKE_THRESHOLD 0.6f
#define VAD_NOISE_MS 1200     // silence after speech that ends a recording (AFE vad_min_noise_ms)
#define NO_SPEECH_MS 5000     // a recording with no speech at all is dropped
#define REC_SPEECH_DELAY_MS 200 // VAD speech in the first ms of a recording is ignored (the beep's tail)
#define BEEP_MS 450           // the beep (about 350 ms) plays before the recording may start
#define BEEP_QUIET_MS 150     // and the recording starts only after this much quiet on the speaker
#define RESUME_MS 300         // quiet time after a sound or voice reply before listening again
#define STALL_MS 1000         // a recording without audio for this long is ended
#define FETCH_WAIT_MS 100     // longest one AFE fetch waits for its frame
#define STACK_LOG_FRAMES 250  // the fetch task logs its stack headroom once, after this many frames

// Task notification bits: a feed (the fetch has data) and a control change (no fetch).
#define NOTE_FEED (1u << 0)
#define NOTE_CTRL (1u << 1)

typedef enum { ST_WAKE, ST_BEEP, ST_RECORD } wake_state_t;

static const esp_afe_sr_iface_t *s_afe;
static esp_afe_sr_data_t *s_afe_data;
static int s_feed_n;                       // samples per channel per AFE feed
static int s_fetch_n;                      // samples per channel per AFE fetch
static int16_t s_feed[FEED_MAX * MIC_CHANNELS];
static int s_fill;                         // mic task only: samples collected in s_feed
static SemaphoreHandle_t s_afe_mx;         // every AFE call except fetch: feed (mic task) and control
static SemaphoreHandle_t s_rec_mx;         // every audio_rec_push and the s_rec_raw change (mic task, fetch task)
static atomic_bool s_rec_raw;              // on_mic pushes the raw mic mix into the recording
static atomic_bool s_rec_gone;             // the push was refused (recording ended): the fetch task ends it
static atomic_int s_pending;               // samples per channel fed but not yet fetched
static TaskHandle_t s_fetch_task;
static volatile bool s_ready;              // models and AFE are up
static volatile bool s_on;                 // the mic-off switch: on = the mic listens
static volatile bool s_on_changed;         // s_on changed: the fetch task applies it
static volatile bool s_paused;             // no feed: a sound, a spoken answer or voice is busy (fetch task)

// Fetch task state.
static wake_state_t s_st = ST_WAKE;
static TickType_t s_t0;                    // start of the beep or of the recording
static TickType_t s_last_frame;            // last AFE frame in a recording
static TickType_t s_quiet_since;           // last tick the wake word was held back (pause), or a sound played (beep)
static bool s_speech;                      // speech seen in this recording
static bool s_stopping;                    // the recording was asked to end; the next push reports it
static const char *s_end_why;
static char s_reason[96];                 // why the wake word is off (wake_announce); empty while it works
static portMUX_TYPE s_reason_mux = portMUX_INITIALIZER_UNLOCKED;   // s_reason: set at init, read by wake_announce

// Sets s_reason (printf format). The formatting is done first; only the copy is under the lock.
static void reason_fmt(const char *fmt, ...) __attribute__((format(printf, 1, 2)));
static void reason_fmt(const char *fmt, ...)
{
    char tmp[sizeof(s_reason)];
    va_list ap;
    va_start(ap, fmt);
    vsnprintf(tmp, sizeof(tmp), fmt, ap);
    va_end(ap);
    portENTER_CRITICAL(&s_reason_mux);
    memcpy(s_reason, tmp, sizeof(tmp));
    portEXIT_CRITICAL(&s_reason_mux);
}

// Copies s_reason out under the lock.
static void reason_copy(char *out, size_t n)
{
    portENTER_CRITICAL(&s_reason_mux);
    strlcpy(out, s_reason, n);
    portEXIT_CRITICAL(&s_reason_mux);
}

static uint32_t ms_since(TickType_t t)
{
    return (uint32_t)((xTaskGetTickCount() - t) * portTICK_PERIOD_MS);
}

// ---- speech models ---------------------------------------------------------------

// True when the model partition holds exactly the embedded models (`size` bytes).
static bool models_match(const esp_partition_t *part, size_t size, uint8_t *buf)
{
    for (size_t off = 0; off < size; off += MODEL_PIECE) {
        const size_t len = size - off < MODEL_PIECE ? size - off : MODEL_PIECE;
        if (esp_partition_read(part, off, buf, len) != ESP_OK ||
            memcmp(buf, _binary_srmodels_bin_start + off, len) != 0) {
            return false;
        }
    }
    return true;
}

// Copies the embedded models into the "model" partition unless they are already there, then
// opens them. The copy is checked by reading it back: a mismatch means no wake word (NULL); the
// next boot copies again. Logs the duration (it runs at every boot).
static srmodel_list_t *install_models(void)
{
    const int64_t t0 = esp_timer_get_time();
    const size_t size = (size_t)(_binary_srmodels_bin_end - _binary_srmodels_bin_start);
    if (size == 0 || size > MODEL_PART_MAX) {
        reason_fmt("model size %u", (unsigned)size);
        ESP_LOGE(TAG, "speech models: %u bytes in the app, expected 1 to %u", (unsigned)size, (unsigned)MODEL_PART_MAX);
        return NULL;
    }
    const size_t part_size = (size + 0xFFFF) & ~(size_t)0xFFFF;
    const esp_partition_t *part = NULL;
    const esp_err_t reg = esp_partition_register_external(NULL, MODEL_PART_OFF, part_size, MODEL_LABEL,
                                                          ESP_PARTITION_TYPE_DATA, ESP_PARTITION_SUBTYPE_DATA_UNDEFINED, &part);
    if (reg != ESP_OK || !part) {
        reason_fmt("register_external: %s", reg != ESP_OK ? esp_err_to_name(reg) : "no partition");
        ESP_LOGE(TAG, "speech models: model partition not registered: %s", s_reason);
        return NULL;
    }
    uint8_t *buf = heap_caps_malloc(MODEL_PIECE, MALLOC_CAP_SPIRAM | MALLOC_CAP_8BIT);
    if (!buf) {
        reason_fmt("no memory for compare");
        ESP_LOGE(TAG, "speech models: no memory to compare");
        return NULL;
    }
    if (models_match(part, size, buf)) {
        ESP_LOGI(TAG, "speech models: skipped, the model partition already holds them (%u bytes)", (unsigned)size);
    } else {
        ESP_LOGI(TAG, "speech models: writing the model partition (%u bytes)", (unsigned)size);
        esp_err_t err = esp_partition_erase_range(part, 0, (size + MODEL_PIECE - 1) & ~(MODEL_PIECE - 1));
        for (size_t off = 0; err == ESP_OK && off < size; off += MODEL_PIECE) {
            const size_t len = size - off < MODEL_PIECE ? size - off : MODEL_PIECE;
            err = esp_partition_write(part, off, _binary_srmodels_bin_start + off, len);
        }
        if (err != ESP_OK) {
            reason_fmt("erase/write: %s", esp_err_to_name(err));
            ESP_LOGE(TAG, "speech models: writing failed: %s", esp_err_to_name(err));
            free(buf);
            return NULL;
        }
        if (!models_match(part, size, buf)) {
            reason_fmt("read-back differs");
            ESP_LOGE(TAG, "speech models: read-back differs from the app image: wake word off until next boot");
            free(buf);
            return NULL;
        }
        ESP_LOGI(TAG, "speech models: written and verified");
    }
    free(buf);
    ESP_LOGI(TAG, "speech models: %u ms", (unsigned)((esp_timer_get_time() - t0) / 1000));
    srmodel_list_t *list = esp_srmodel_init(MODEL_LABEL);
    if (!list || list->num <= 0) {
        reason_fmt("esp_srmodel_init: no models");
        ESP_LOGE(TAG, "speech models: %s", s_reason);
        return NULL;
    }
    ESP_LOGI(TAG, "speech models: esp_srmodel_init found %d", list->num);
    for (int i = 0; i < list->num; i++) {
        ESP_LOGI(TAG, "speech model %d: %s", i, list->model_name ? list->model_name[i] : "?");
    }
    return list;
}

// Builds the AFE (two mics, wake word and VAD, no echo cancelling: there is no reference
// channel). False when a model is missing or the AFE does not start.
static bool afe_start(srmodel_list_t *models)
{
    // Tried in order; the first that creates the AFE is used. The wake word is checked on both
    // beamformer outputs when the chip allows it (2CH_90), else on one (90), LOW_COST 95 last (the
    // "AFE ready" log line names the attempt used). Normal mode (90):
    // the aggressive one (95) gave false wakes in silence. The esp-sr header marks the 90 modes
    // "just for wakenet10" (this is wn9), so the last attempt keeps 95 in case wn9 rejects 90.
    static const struct {
        afe_mode_t mode;
        det_mode_t det;
        const char *name;
    } attempts[] = {
        {AFE_MODE_HIGH_PERF, DET_MODE_2CH_90, "high perf, wake 2ch 90"},
        {AFE_MODE_HIGH_PERF, DET_MODE_90, "high perf, wake 90"},
        {AFE_MODE_LOW_COST, DET_MODE_90, "low cost, wake 90"},
        {AFE_MODE_LOW_COST, DET_MODE_95, "low cost, wake 95"},
    };
    const char *used = NULL;
    for (size_t i = 0; i < sizeof(attempts) / sizeof(attempts[0]) && !s_afe_data; i++) {
        // The model names are looked up per attempt: afe_config_free may free the ones a
        // previous attempt's config held.
        char *wn = esp_srmodel_filter(models, ESP_WN_PREFIX, NULL);
        char *vad = esp_srmodel_filter(models, ESP_VADN_PREFIX, NULL);
        if (!wn || !vad) {
            reason_fmt("models: wake word %s, VAD %s", wn ? "found" : "missing", vad ? "found" : "missing");
            ESP_LOGE(TAG, "speech models: %s", s_reason);
            return false;
        }
        afe_config_t *cfg = afe_config_init("MM", models, AFE_TYPE_SR, attempts[i].mode);
        if (!cfg) {
            ESP_LOGW(TAG, "AFE config failed (%s)", attempts[i].name);
            continue;
        }
        cfg->memory_alloc_mode = AFE_MEMORY_ALLOC_MORE_PSRAM;
        cfg->aec_init = false;
        cfg->vad_init = true;
        cfg->vad_model_name = vad;
        cfg->vad_min_noise_ms = VAD_NOISE_MS;
        cfg->vad_min_speech_ms = 128;
        cfg->wakenet_model_name = wn;
        cfg->wakenet_mode = attempts[i].det;
        if (i == 0) ESP_LOGI(TAG, "wake word model %s, VAD model %s", wn, vad);   // logged before afe_config_free
        s_afe = esp_afe_handle_from_config(cfg);
        s_afe_data = s_afe ? s_afe->create_from_config(cfg) : NULL;
        afe_config_free(cfg);
        if (s_afe_data) {
            used = attempts[i].name;
        } else {
            s_afe = NULL;
            ESP_LOGW(TAG, "AFE create failed (%s), trying the next", attempts[i].name);
        }
    }
    if (!s_afe_data) {
        reason_fmt("afe create failed");
        return false;
    }
    s_feed_n = s_afe->get_feed_chunksize(s_afe_data);
    s_fetch_n = s_afe->get_fetch_chunksize(s_afe_data);
    if (s_feed_n <= 0 || s_feed_n > FEED_MAX || s_fetch_n <= 0) {
        reason_fmt("chunk feed %d fetch %d unsupported", s_feed_n, s_fetch_n);
        ESP_LOGE(TAG, "AFE chunks: feed %d, fetch %d samples: not supported", s_feed_n, s_fetch_n);
        return false;
    }
    s_afe->set_wakenet_threshold(s_afe_data, 1, WAKE_THRESHOLD);
    ESP_LOGI(TAG, "AFE ready: %s, feed %d ms, fetch %d ms, wake threshold %.2f", used,
             s_feed_n * 1000 / 16000, s_fetch_n * 1000 / 16000, WAKE_THRESHOLD);
    return true;
}

// ---- AFE control (fetch task; serialized with the feed by s_afe_mx) ---------------

static void afe_disable_wakenet(void)
{
    xSemaphoreTake(s_afe_mx, portMAX_DELAY);
    s_afe->disable_wakenet(s_afe_data);
    xSemaphoreGive(s_afe_mx);
}

// Drops the samples not yet fetched, the AFE's buffered audio, and its VAD state (reset_vad, so
// the beep's speech does not carry into the recording). The wake word keeps its state (on or off).
static void afe_flush(void)
{
    xSemaphoreTake(s_afe_mx, portMAX_DELAY);
    s_afe->reset_buffer(s_afe_data);
    if (s_afe->reset_vad) s_afe->reset_vad(s_afe_data);
    atomic_store(&s_pending, 0);
    xSemaphoreGive(s_afe_mx);
}

// Also drops the samples not yet fetched: the ring buffer is empty after the reset.
static void afe_reset_and_enable(void)
{
    afe_flush();
    xSemaphoreTake(s_afe_mx, portMAX_DELAY);
    s_afe->enable_wakenet(s_afe_data);
    xSemaphoreGive(s_afe_mx);
}

// ---- mic side (mic task) ---------------------------------------------------------

// Pushes the raw mic mix (L+R, saturated, as the tap-to-talk recording) into the wake recording.
// Runs in the mic task only. A refused push ends the recording's audio: the fetch task ends it.
static void push_raw(const int16_t *lr, int frames)
{
    int16_t mono[RAW_CHUNK];
    while (frames > 0) {
        const int n = frames < RAW_CHUNK ? frames : RAW_CHUNK;
        for (int i = 0; i < n; i++) {
            int m = lr[2 * i] + lr[2 * i + 1];
            mono[i] = (int16_t)(m > 32767 ? 32767 : m < -32768 ? -32768 : m);
        }
        xSemaphoreTake(s_rec_mx, portMAX_DELAY);
        if (atomic_load(&s_rec_raw) && !audio_rec_push(mono, (size_t)n)) {
            atomic_store(&s_rec_raw, false);
            atomic_store(&s_rec_gone, true);
        }
        xSemaphoreGive(s_rec_mx);
        lr += n * MIC_CHANNELS;
        frames -= n;
    }
}

// Every 20 ms chunk of the mic (L, R). Collects AFE feed chunks; each feed adds its samples to
// s_pending and notifies the fetch task. While paused, nothing is fed. A wake recording gets the
// raw mix of every chunk (push_raw), whether or not the AFE is fed.
static void on_mic(const int16_t *lr, int frames)
{
    if (atomic_load(&s_rec_raw)) push_raw(lr, frames);
    if (s_paused) {
        s_fill = 0;
        return;
    }
    while (frames > 0) {
        int take = s_feed_n - s_fill;
        if (take > frames) take = frames;
        memcpy(&s_feed[s_fill * MIC_CHANNELS], lr, (size_t)take * MIC_CHANNELS * sizeof(int16_t));
        s_fill += take;
        lr += take * MIC_CHANNELS;
        frames -= take;
        if (s_fill == s_feed_n) {
            s_fill = 0;
            xSemaphoreTake(s_afe_mx, portMAX_DELAY);
            s_afe->feed(s_afe_data, s_feed);
            atomic_fetch_add(&s_pending, s_feed_n);   // counted in the same section as the feed
            xSemaphoreGive(s_afe_mx);
            xTaskNotify(s_fetch_task, NOTE_FEED, eSetBits);
        }
    }
}

// ---- fetch side (fetch task) -----------------------------------------------------

// Stops the raw push. After it returns, the mic task pushes nothing more (both take s_rec_mx),
// so the fetch task may end the recording.
static void raw_stop(void)
{
    xSemaphoreTake(s_rec_mx, portMAX_DELAY);
    atomic_store(&s_rec_raw, false);
    xSemaphoreGive(s_rec_mx);
}

static void back_to_wake(void)
{
    raw_stop();
    atomic_store(&s_rec_gone, false);
    s_st = ST_WAKE;
    s_stopping = false;
    s_paused = false;
    afe_reset_and_enable();
}

static void rec_ended(void)
{
    audio_rec_log_end();   // the recording's sample and peak line (logged outside s_rec_mx)
    ESP_LOGI(TAG, "recording over (%s) after %u ms", s_end_why ? s_end_why : "stopped", (unsigned)ms_since(s_t0));
    back_to_wake();
}

// audio_rec_push(NULL, 0) ends a dropped recording (audio.c). Under s_rec_mx like every push.
static void rec_finish_dropped(void)
{
    xSemaphoreTake(s_rec_mx, portMAX_DELAY);
    audio_rec_push(NULL, 0);
    xSemaphoreGive(s_rec_mx);
}

// Asks the recording to end. A drop also closes the voice panel; the next audio_rec_push reports
// the end.
static void end_recording(const char *why, bool drop)
{
    ESP_LOGI(TAG, "recording: ending (%s)", why);
    s_end_why = why;
    s_stopping = true;
    if (drop) {
        audio_rec_abort();
        display_lock();
        voice_abort();
        display_unlock();
    } else {
        audio_rec_stop();
    }
}

// Holds the wake word back while the board plays a sound or a spoken answer, a recording runs,
// or the voice panel waits for an answer. When it clears, the AFE is reset and listens again.
static void wake_pause_check(void)
{
    const bool busy = audio_output_busy() || audio_rec_active() || voice_wake_blocked();
    const TickType_t now = xTaskGetTickCount();
    if (busy) {
        if (!s_paused) {
            s_paused = true;   // on_mic stops feeding from here on
            afe_disable_wakenet();
        }
        s_quiet_since = now;
    } else if (s_paused && now - s_quiet_since >= pdMS_TO_TICKS(RESUME_MS)) {
        afe_reset_and_enable();   // s_paused still set: the mic task has not fed since the pause
        s_paused = false;
        ESP_LOGI(TAG, "listening for the wake word again");
    }
}

static void start_recording(void)
{
    // The beep's audio is still in the AFE (its ring and VAD): flushed before the recording.
    // The wake word stays off (wake_heard disabled it).
    afe_flush();
    if (!audio_rec_start_external()) {
        ESP_LOGW(TAG, "recording: microphone unavailable");
        display_lock();
        voice_wake_fail();
        display_unlock();
        back_to_wake();
        return;
    }
    xSemaphoreTake(s_rec_mx, portMAX_DELAY);
    atomic_store(&s_rec_gone, false);
    atomic_store(&s_rec_raw, true);   // from here on, on_mic pushes every chunk
    xSemaphoreGive(s_rec_mx);
    s_st = ST_RECORD;
    s_t0 = xTaskGetTickCount();
    s_last_frame = s_t0;
    s_speech = false;
    s_stopping = false;
    s_end_why = NULL;
    ESP_LOGI(TAG, "recording: speak, it ends after %d ms of silence", VAD_NOISE_MS);
}

// The wake word was heard: the panel shows "Listening", the beep plays, and the recording
// starts after it and BEEP_QUIET_MS of quiet (tick() -> start_recording()).
static void wake_heard(const afe_fetch_result_t *r)
{
    ESP_LOGI(TAG, "wake word %d heard, volume %.1f dBFS", r->wake_word_index, r->data_volume);
    afe_disable_wakenet();
    display_lock();
    const bool ready = voice_wake_ready();
    if (ready) voice_wake_show();
    display_unlock();
    if (!ready) {
        ESP_LOGI(TAG, "wake word ignored: voice panel busy or PC offline");
        back_to_wake();
        return;
    }
    s_st = ST_BEEP;
    s_t0 = xTaskGetTickCount();
    audio_play(SOUND_BEEP);
}

// The audio is not handled here: on_mic pushes the raw mic mix (push_raw). This only reads the VAD.
static void record_frame(const afe_fetch_result_t *r)
{
    s_last_frame = xTaskGetTickCount();
    if (!s_speech && ms_since(s_t0) >= REC_SPEECH_DELAY_MS && r->vad_state == VAD_SPEECH) {
        s_speech = true;
        ESP_LOGI(TAG, "speech started after %u ms", (unsigned)ms_since(s_t0));
    }
    if (s_stopping) return;
    if (s_speech && r->vad_state == VAD_SILENCE) {
        end_recording("end of speech", false);
    } else if (!s_speech && ms_since(s_t0) >= NO_SPEECH_MS) {
        end_recording("no speech", true);
    } else if (ms_since(s_t0) >= AUDIO_REC_MAX_MS) {
        end_recording("length cap", false);
    }
}

static void on_frame(const afe_fetch_result_t *r)
{
    switch (s_st) {
    case ST_WAKE:
        if (r->wakeup_state == WAKENET_DETECTED) wake_heard(r);
        break;
    case ST_BEEP:
        break;   // the beep is not recorded
    case ST_RECORD:
        record_frame(r);
        break;
    }
}

// Runs after each wake-up of the fetch task: the mic-off switch, the timers.
static void tick(void)
{
    if (s_on_changed) {
        s_on_changed = false;
        if (s_on) {
            back_to_wake();
        } else {
            if (s_st == ST_RECORD) {
                end_recording("mic off", true);
                raw_stop();
                rec_finish_dropped();      // finishes the dropped recording
                rec_ended();
            }
            s_st = ST_WAKE;
            s_paused = false;
        }
    }
    switch (s_st) {
    case ST_WAKE:
        if (s_on) wake_pause_check();
        break;
    case ST_BEEP:
        // Waits out the beep and any other sound: the recording starts after BEEP_QUIET_MS of quiet.
        if (audio_output_busy() || ms_since(s_t0) < BEEP_MS) {
            s_quiet_since = xTaskGetTickCount();
        } else if (ms_since(s_quiet_since) >= BEEP_QUIET_MS) {
            start_recording();
        }
        break;
    case ST_RECORD:
        if (atomic_load(&s_rec_gone)) {   // the mic task's push was refused: the recording ended
            rec_ended();
            break;
        }
        if (ms_since(s_last_frame) >= STALL_MS) {
            ESP_LOGW(TAG, "recording: no audio for %d ms", STALL_MS);
            s_end_why = "stalled";
            raw_stop();
            audio_rec_abort();
            rec_finish_dropped();      // ends it dropped: the panel shows the error
            rec_ended();
        }
        break;
    }
}

static void fetch_task(void *arg)
{
    (void)arg;
    uint32_t frames = 0;
    bool stack_logged = false;
    for (;;) {
        // Feeds and control both wake the task; only a feed has data for the AFE. Off, it waits
        // without a timeout (no CPU); on, it wakes every 100 ms for the timers.
        uint32_t notes = 0;
        xTaskNotifyWait(0, 0xFFFFFFFFu, &notes, s_on ? pdMS_TO_TICKS(100) : portMAX_DELAY);
        while (atomic_load(&s_pending) >= s_fetch_n) {
            atomic_fetch_sub(&s_pending, s_fetch_n);
            // Timed: the fetch returns (NULL) even when no frame comes, so tick() always runs.
            afe_fetch_result_t *r = s_afe->fetch_with_delay(s_afe_data, pdMS_TO_TICKS(FETCH_WAIT_MS));
            if (r && r->ret_value != ESP_FAIL) on_frame(r);
            if (!stack_logged && ++frames == STACK_LOG_FRAMES) {
                stack_logged = true;
                ESP_LOGI(TAG, "fetch task stack: %u words free at its low point",
                         (unsigned)uxTaskGetStackHighWaterMark(NULL));
            }
        }
        tick();
    }
}

// ---- public API ------------------------------------------------------------------

// Sets the switch: the mic listener is attached or removed here; the fetch task applies the rest
// (tick()). Never calls the AFE, so it is safe from any task.
static void apply(bool on)
{
    if (on == s_on) return;
    s_on = on;
    s_on_changed = true;
    audio_mic_set_listener(on ? on_mic : NULL);
    if (s_fetch_task) xTaskNotify(s_fetch_task, NOTE_CTRL, eSetBits);
}

void wake_init(void)
{
    if (!audio_mic_available()) {
        reason_fmt("no microphone");
        ESP_LOGI(TAG, "no microphone: wake word off");
        return;
    }
    s_afe_mx = xSemaphoreCreateMutex();
    s_rec_mx = xSemaphoreCreateMutex();
    if (!s_afe_mx || !s_rec_mx) reason_fmt("no semaphore");
    srmodel_list_t *models = s_afe_mx && s_rec_mx ? install_models() : NULL;
    if (!models || !afe_start(models)) {
        ESP_LOGE(TAG, "wake word off: the speech models did not start");
        return;
    }
    // Core 0: lvgl owns core 1.
    if (xTaskCreatePinnedToCore(fetch_task, "wake", 8192, NULL, 4, &s_fetch_task, 0) != pdPASS) {
        reason_fmt("task create failed");
        ESP_LOGE(TAG, "wake word off: no task");
        return;
    }
    s_ready = true;
    apply(hubcfg()->wake_on);
    ESP_LOGI(TAG, "wake word %s", s_on ? "listening" : "off (mic off in settings)");
}

bool wake_available(void)
{
    return s_ready;
}

void wake_set_enabled(bool on)
{
    hubcfg_set_wake(on);
    if (s_ready) apply(on);
    wake_announce();
}

bool wake_enabled(void)
{
    return s_on;
}

void wake_announce(void)
{
    char reason[sizeof(s_reason)];
    reason_copy(reason, sizeof(reason));
    cJSON *m = cJSON_CreateObject();
    if (!m) return;
    cJSON_AddStringToObject(m, "type", "wake");
    cJSON_AddBoolToObject(m, "on", s_on);
    cJSON_AddBoolToObject(m, "available", s_ready);
    if (!s_ready && reason[0]) cJSON_AddStringToObject(m, "reason", reason);
    char *text = cJSON_PrintUnformatted(m);
    cJSON_Delete(m);
    if (text) {
        hub_server_send(text);   // queued after hello_ok (hub_server.c on_text): same frame queue, in order
        cJSON_free(text);
    }
    ESP_LOGI(TAG, "wake announce sent: on=%d available=%d", s_on ? 1 : 0, s_ready ? 1 : 0);
}
