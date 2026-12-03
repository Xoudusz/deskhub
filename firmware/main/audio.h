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

// Wake word (wake.c, ESP32-P4 only). The mic task calls the listener with every 20 ms chunk
// (320 stereo frames, L/R, 16 kHz) while one is set, from its own task (core 0). Before a sound
// or spoken answer opens the speaker, the mic task closes the mic: play() waits up to 300 ms for
// that (skipping the sound if it does not happen), so the listener sees no chunks while the
// speaker plays.
typedef void (*audio_mic_listener_t)(const int16_t *lr, int frames);
void audio_mic_set_listener(audio_mic_listener_t fn);
// True while a sound or a spoken answer has the speaker.
bool audio_output_busy(void);
// Like audio_rec_start, but the samples come from audio_rec_push (the wake word's
// processed audio) instead of the mic.
bool audio_rec_start_external(void);
// Appends mono 16 kHz samples to an external recording. Returns false once it has ended (a
// stop request, the length cap, or an abort): the recording is then final (audio_rec_finished).
// n == 0 only checks for a stop.
bool audio_rec_push(const int16_t *mono, size_t n);
// Logs the length and peak line of an external recording that audio_rec_push ended. Call it
// outside the caller's lock (the log is slow); a no-op when nothing ended.
void audio_rec_log_end(void);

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
