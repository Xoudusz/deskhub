// Voice input (push-to-talk) on the AI page: record up to 10 s, send it to the app as
// one "VOC1" + 16 kHz mono s16le PCM frame, show the transcript the app sends back.
// voice.c on the boards (S3: the audio_none.c stubs, so a start always fails); the
// simulator has no-op stubs in sim_stubs.c. Call with display_lock() held (LVGL context).
#pragma once

#include <stdbool.h>

// Mic button: start a recording, or stop one and send it. Never blocks.
void voice_toggle(void);
// Drop a recording in progress or a pending answer, and stop a spoken one (page left,
// screen dark, PC gone). A shown transcript, answer or error stays.
void voice_abort(void);
// Every 100 ms from the AI page's timer: level, elapsed time, sending, timeouts.
void voice_poll(void);
// Wake word (wake.c). Call with display_lock() held. Ready: voice on, PC online, and the panel
// idle, with a transcript or an error on screen, or an answer shown whose speech has ended.
bool voice_wake_ready(void);
void voice_wake_show(void);   // "Listening" while the beep plays; replaces a shown answer
void voice_wake_fail(void);   // the recording could not start
// True while the panel waits for an answer (reads the state only, no lock).
bool voice_wake_blocked(void);
// True when the current recording was started by the wake word (it goes on off the AI page).
bool voice_wake_session(void);
