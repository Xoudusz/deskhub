// Voice input (push-to-talk) on the AI page. The mic button starts a recording
// (audio.c records in its own task), a second tap or the 10 s cap stops it, and the
// recording goes to the app as one binary frame: "VOC1" + 16 kHz mono s16le PCM, right
// after a {"type":"voice_context"} message (time, city, weather) the app's answer may use.
// The app answers {"type":"voice","state":"working"|"done"|"thinking"|"answer"|"error"}
// (hub_dispatch.c, ui_voice_result); a spoken answer comes as "SPK1" PCM before "answer".
// Everything here runs in the LVGL context (display_lock held).
#include "voice.h"

#include <math.h>
#include <string.h>
#include <time.h>

#include "audio.h"
#include "cJSON.h"
#include "esp_log.h"
#include "hub_server.h"
#include "hubcfg.h"
#include "ui_internal.h"
#include "weather.h"

static const char *TAG = "voice";

static bool s_wake_session;   // the recording in progress was started by the wake word

#define ANSWER_WAIT_MS 30000   // the app's transcript
#define THINK_WAIT_MS  60000   // the app's answer, after the transcript
#define SHOW_MS        30000   // a transcript, answer (after its speech) or error stays this long

static void set_state(hub_voice_state_t st, const char *text)
{
    // A wake-word session ends back at idle or an error.
    if (st == VOICE_IDLE || st == VOICE_ERROR) s_wake_session = false;
    g_voice.state = st;
    g_voice.since_ms = lv_tick_get();
    g_voice.level = 0;
    g_voice.elapsed_ms = 0;
    g_voice.timer_s = 0;
    g_voice.text[0] = 0;
    strlcpy(g_voice.answer, text ? text : "", sizeof(g_voice.answer));
    voice_ui_refresh();
}

void voice_toggle(void)
{
    switch (g_voice.state) {
    case VOICE_LISTENING:
        audio_rec_stop();   // voice_poll() sends it once the recorder has finished
        return;
    case VOICE_WORKING:
    case VOICE_THINKING:
        return;
    default:
        break;   // ANSWER too: audio_rec_start() cuts its speech off
    }
    if (!g_pc_online) {
        set_state(VOICE_ERROR, "PC offline");
        return;
    }
    if (!audio_rec_start()) {
        set_state(VOICE_ERROR, "Microphone unavailable");
        return;
    }
    s_wake_session = false;
    set_state(VOICE_LISTENING, NULL);
}

// Wake word (wake.c). The panel shows "Listening" while the beep plays; the recording starts
// after it, so the panel waits this long for it before it reports a missing microphone.
#define WAKE_START_MS 1000

bool voice_wake_ready(void)
{
    if (!g_voice_enabled || !g_pc_online) return false;
    // A shown answer is ready too: the wake session's set_state(VOICE_LISTENING) replaces its
    // text, answer, timer and speech state. A spoken answer still playing is not ready: the
    // wake word is paused while audio plays (wake.c), so this only catches a detection that
    // raced the pause; the beep would wait for the speech and the panel would time out.
    if (g_voice.state == VOICE_ANSWER) return !audio_output_busy();
    return g_voice.state == VOICE_IDLE || g_voice.state == VOICE_DONE || g_voice.state == VOICE_ERROR;
}

void voice_wake_show(void)
{
    s_wake_session = true;
    set_state(VOICE_LISTENING, NULL);
}

// True through the wake session's listening, transcribing, thinking and answer. The idle and
// error states end it (set_state, and the getter for states set without set_state).
bool voice_wake_session(void)
{
    const hub_voice_state_t st = g_voice.state;
    return s_wake_session && st != VOICE_IDLE && st != VOICE_ERROR;
}

void voice_wake_fail(void)
{
    set_state(VOICE_ERROR, "Microphone unavailable");
}

// Reads the state only (no lock): the wake word stays quiet while an answer is due. A shown
// answer does not block it; its speech does (audio_output_busy in wake.c).
bool voice_wake_blocked(void)
{
    const hub_voice_state_t st = g_voice.state;
    return st == VOICE_WORKING || st == VOICE_THINKING;
}

void voice_abort(void)
{
    audio_stop_clip();   // no answer spoken to an empty room
    switch (g_voice.state) {
    case VOICE_LISTENING:
        audio_rec_abort();
        set_state(VOICE_IDLE, NULL);
        break;
    case VOICE_WORKING:
    case VOICE_THINKING:
        // Stop waiting: a late transcript, answer or its speech is dropped (ui_voice_result
        // and the "SPK1" check take them only while waiting).
        set_state(VOICE_IDLE, NULL);
        break;
    default:
        break;   // a transcript, answer or error stays until it times out
    }
}

// One day of the forecast: {"hi","lo","cond","precip"}.
static void add_day(cJSON *weather, const char *key, int i)
{
    cJSON *d = cJSON_AddObjectToObject(weather, key);
    if (!d) return;
    cJSON_AddNumberToObject(d, "hi", lroundf(g_weather.day_hi[i]));
    cJSON_AddNumberToObject(d, "lo", lroundf(g_weather.day_lo[i]));
    cJSON_AddStringToObject(d, "cond", weather_text(g_weather.day_code[i]));
    cJSON_AddNumberToObject(d, "precip", g_weather.day_precip[i]);
}

// Today's index in the daily forecast (local dates), -1 when the forecast doesn't cover it.
static int today_index(const struct tm *now)
{
    for (int i = 0; i < HUB_DAYS; i++) {
        if (!g_weather.day_t[i]) continue;
        struct tm d;
        localtime_r(&g_weather.day_t[i], &d);
        if (d.tm_year == now->tm_year && d.tm_yday == now->tm_yday) return i;
    }
    return -1;
}

// {"type":"voice_context","now","weekday","city","units","weather":{...}}: what the app's
// answer may need from the board. Skipped while the clock isn't set; "weather" only when
// the board has a forecast. cJSON escapes the city.
static void send_context(void)
{
    time_t now = time(NULL);
    if (now < 1700000000) return;   // clock not set yet
    struct tm tm;
    localtime_r(&now, &tm);
    char when[24], wday[16];
    strftime(when, sizeof(when), "%Y-%m-%d %H:%M", &tm);
    strftime(wday, sizeof(wday), "%A", &tm);
    const hub_cfg_t *c = hubcfg();

    cJSON *m = cJSON_CreateObject();
    if (!m) return;
    cJSON_AddStringToObject(m, "type", "voice_context");
    cJSON_AddStringToObject(m, "now", when);
    cJSON_AddStringToObject(m, "weekday", wday);
    cJSON_AddStringToObject(m, "city", c->city);
    cJSON_AddStringToObject(m, "units", c->fahrenheit ? "imperial" : "metric");
    if (g_weather.valid) {
        cJSON *w = cJSON_AddObjectToObject(m, "weather");
        if (w) {
            cJSON_AddNumberToObject(w, "temp", lroundf(g_weather.temp));
            cJSON_AddNumberToObject(w, "feels", lroundf(g_weather.feels));
            cJSON_AddStringToObject(w, "cond", weather_text(g_weather.code));
            cJSON_AddNumberToObject(w, "hum", g_weather.humidity);
            cJSON_AddNumberToObject(w, "wind", lroundf(g_weather.wind));
            int i = today_index(&tm);
            if (i >= 0) add_day(w, "today", i);
            if (i >= 0 && i + 1 < HUB_DAYS && g_weather.day_t[i + 1]) add_day(w, "tomorrow", i + 1);
        }
    }
    static char buf[1024];
    // False when it doesn't fit: the recording then goes without context.
    bool ok = cJSON_PrintPreallocated(m, buf, sizeof(buf), false);
    cJSON_Delete(m);
    if (!ok) {
        ESP_LOGW(TAG, "voice context too long: dropped");
        return;
    }
    hub_server_send(buf);
}

static void send_recording(void)
{
    size_t samples = 0;
    const int16_t *pcm = audio_rec_take(&samples);
    if (!pcm || samples == 0) {
        set_state(VOICE_ERROR, "Nothing recorded");
        return;
    }
    send_context();   // queued first, so the app has it before the recording
    // s16le: the ESP32 is little endian, so the samples go out as they are.
    if (!hub_server_send_binary("VOC1", pcm, samples * sizeof(int16_t))) {
        set_state(VOICE_ERROR, "Could not send");
        return;
    }
    ESP_LOGI(TAG, "sent %u samples", (unsigned)samples);
    set_state(VOICE_WORKING, NULL);
}

void voice_poll(void)
{
    uint32_t age = lv_tick_elaps(g_voice.since_ms);
    switch (g_voice.state) {
    case VOICE_LISTENING:
        // Active first: the recorder sets "finished" before it clears "active", so once it
        // reads as not active, "finished" is already final.
        if (audio_rec_active()) {
            // The recorder stops itself at the cap; this is only the clock on screen.
            g_voice.level = audio_rec_level();
            g_voice.elapsed_ms = age > HUB_VOICE_MAX_MS ? HUB_VOICE_MAX_MS : (int)age;
        } else if (audio_rec_finished()) {
            send_recording();
        } else if (age >= WAKE_START_MS) {
            set_state(VOICE_ERROR, "Microphone unavailable");   // the recorder gave up
        }
        break;
    case VOICE_WORKING:
        if (age > ANSWER_WAIT_MS) set_state(VOICE_ERROR, "No answer from the PC");
        break;
    case VOICE_THINKING:
        if (age > THINK_WAIT_MS) {
            // Keeps the transcript on screen with the error.
            char said[HUB_VOICE_TEXT];
            strlcpy(said, g_voice.text, sizeof(said));
            set_state(VOICE_ERROR, "No answer from the PC");
            strlcpy(g_voice.text, said, sizeof(g_voice.text));
            voice_ui_refresh();
        }
        break;
    case VOICE_ANSWER:
        // The answer stays while it is spoken, then SHOW_MS more.
        if (audio_clip_active()) g_voice.since_ms = lv_tick_get();
        else if (age > SHOW_MS) set_state(VOICE_IDLE, NULL);
        break;
    case VOICE_DONE:
    case VOICE_ERROR:
        if (age > SHOW_MS) set_state(VOICE_IDLE, NULL);
        break;
    default:
        break;
    }
}
