// Voice input (push-to-talk) on the AI page. The mic button starts a recording
// (audio.c records in its own task), a second tap or the 10 s cap stops it, and the
// recording goes to the app as one binary frame: "VOC1" + 16 kHz mono s16le PCM.
// The app answers {"type":"voice","state":"working"|"done"|"error"} (hub_dispatch.c,
// ui_voice_result). Everything here runs in the LVGL context (display_lock held).
#include "voice.h"

#include <string.h>

#include "audio.h"
#include "esp_log.h"
#include "hub_server.h"
#include "ui_internal.h"

static const char *TAG = "voice";

#define ANSWER_WAIT_MS 30000   // the app's transcript
#define SHOW_MS        30000   // a transcript or error stays this long

static void set_state(hub_voice_state_t st, const char *text)
{
    g_voice.state = st;
    g_voice.since_ms = lv_tick_get();
    g_voice.level = 0;
    g_voice.elapsed_ms = 0;
    strlcpy(g_voice.text, text ? text : "", sizeof(g_voice.text));
    voice_ui_refresh();
}

void voice_toggle(void)
{
    switch (g_voice.state) {
    case VOICE_LISTENING:
        audio_rec_stop();   // voice_poll() sends it once the recorder has finished
        return;
    case VOICE_WORKING:
        return;
    default:
        break;
    }
    if (!g_pc_online) {
        set_state(VOICE_ERROR, "PC offline");
        return;
    }
    if (!audio_rec_start()) {
        set_state(VOICE_ERROR, "Microphone unavailable");
        return;
    }
    set_state(VOICE_LISTENING, NULL);
}

void voice_abort(void)
{
    if (g_voice.state != VOICE_LISTENING) return;
    audio_rec_abort();
    set_state(VOICE_IDLE, NULL);
}

static void send_recording(void)
{
    size_t samples = 0;
    const int16_t *pcm = audio_rec_take(&samples);
    if (!pcm || samples == 0) {
        set_state(VOICE_ERROR, "Nothing recorded");
        return;
    }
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
        } else {
            set_state(VOICE_ERROR, "Microphone unavailable");   // the recorder gave up
        }
        break;
    case VOICE_WORKING:
        if (age > ANSWER_WAIT_MS) set_state(VOICE_ERROR, "No answer from the PC");
        break;
    case VOICE_DONE:
    case VOICE_ERROR:
        if (age > SHOW_MS) set_state(VOICE_IDLE, NULL);
        break;
    default:
        break;
    }
}
