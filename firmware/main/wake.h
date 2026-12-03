// Wake word "Computer" (ESP32-P4 board): the mic listens for it; when heard, a beep plays,
// the AI page's voice panel shows "Listening", and the recording ends at 1.2 s of silence and
// goes to the same upload as a tap (voice.c). wake_none.c on the other boards.
#pragma once

#include <stdbool.h>

// After audio_init() and hubcfg_load(): installs the speech models and starts listening when
// the wake word is on. Does nothing without a microphone.
void wake_init(void);
// True when the wake word works on this board (models and recognizer are up).
bool wake_available(void);
// The mic-off switch: saved to NVS (default on), applied at once, and sent to the companion.
void wake_set_enabled(bool on);
bool wake_enabled(void);
// {"type":"wake","on":bool} to the companion: called once it connects (hub_server.c).
void wake_announce(void);
