// Sounds through the board's speaker.
//
// audio.c drives the ESP32-P4 4.3 board's ES8311 codec and amplifier; boards
// without one (the S3 4.3B, the simulator) build audio_none.c, where playing is
// a no-op. sounds.c decides which sound an event plays (Settings > Sound in the
// desktop app, sent with the "layout" message and kept in NVS).
#pragma once

#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>

typedef enum { SOUND_OFF, SOUND_CHIME, SOUND_BELL, SOUND_BEEP, SOUND_SOFT, SOUND_COUNT } sound_t;

typedef enum { SOUND_EV_ALERT, SOUND_EV_TIMER, SOUND_EV_REMINDER, SOUND_EV_COUNT } sound_event_t;

// ---- audio.c / audio_none.c: the hardware ----
void audio_init(void);
bool audio_available(void);
// Volume 0-100 for the next sounds.
void audio_set_volume(int volume);
// Returns at once; a newer sound cuts off one still playing. Skipped while recording and
// while a spoken answer plays.
void audio_play(sound_t s);
// Like audio_play, but cuts off a spoken answer instead of being skipped (the timer alarm).
void audio_play_alarm(sound_t s);

// Spoken answers (voice.c): 16 kHz mono 16-bit PCM from the app, copied to PSRAM and queued
// in arrival order (up to 16 clips; a clip arriving when the queue is full is dropped). The
// audio task plays them back to back at the sound volume. Returns at once; false while
// recording, without a speaker, without memory or when the queue is full.
bool audio_play_pcm(const int16_t *mono16k, size_t n);
// Copies PCM into PSRAM without a lock; NULL on bad args or no memory.
int16_t *audio_clip_copy(const int16_t *mono16k, size_t n);
// Appends a copy from audio_clip_copy to the spoken-answer queue (same rules as
// audio_play_pcm) and takes ownership: frees it on every refusal.
bool audio_play_clip(int16_t *owned, size_t n);
// Stops the clip playing and empties the queue, freeing every clip. Safe when none plays.
void audio_stop_clip(void);
// A clip is queued or playing (true until the queue is empty).
bool audio_clip_active(void);

// Microphone (P4 board: ES7210). The mic is powered only while a recording runs.
// None of these block: a task records 16 kHz mono 16-bit PCM, up to AUDIO_REC_MAX_MS.
#define AUDIO_REC_RATE 16000
#define AUDIO_REC_MAX_MS 10000
bool audio_mic_available(void);
// Starts a recording (stops a spoken answer first); false when there is no mic or one is
// still running.
bool audio_rec_start(void);
// Stops and keeps what was recorded (audio_rec_finished() turns true soon after).
void audio_rec_stop(void);
// Stops and drops it.
void audio_rec_abort(void);
bool audio_rec_active(void);     // started and not finished yet
bool audio_rec_finished(void);   // a recording waits to be taken
int audio_rec_level(void);       // 0-100, loudness of the last few ms
// The finished recording (valid until the next audio_rec_start); clears "finished".
// NULL when none waits.
const int16_t *audio_rec_take(size_t *samples);

// ---- sounds.c: settings and events ----
sound_t sound_from_name(const char *name);
// The "sound" object of the layout message: {mute, volume, alert, timer, reminder, remind_min}.
struct cJSON;
void sounds_set(const struct cJSON *cfg);
// Plays the sound chosen for `ev`, unless muted or set to off.
void sounds_event(sound_event_t ev);
// Settings > Sound > Test: plays `name` at the set volume, even when muted.
void sounds_test(const char *name);
// Once a second from the UI tick: calendar reminders.
void sounds_tick(void);
