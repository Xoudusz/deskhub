// Board log ring: every line the firmware logs (ESP_LOG, and printf that goes through the ESP-IDF
// log hook) is kept for the companion app and GET /log. Serial output is unchanged.
#pragma once

#include <stddef.h>
#include <stdint.h>

// First call in app_main: installs the log hook, then allocates the ring (64 KB in PSRAM, else
// 16 KB in internal RAM). Lines logged before the ring exists are not kept.
void logbuf_init(void);

// Copies the whole lines with seq >= since_seq into out, each followed by '\n', NUL-terminated,
// at most cap-1 bytes. Returns the number of lines copied. *next_seq is the seq to ask for next,
// *first_seq the seq of the first line copied (next when none). A since_seq older than the ring
// is raised to the oldest line; first_seq minus since_seq is the number of lines lost.
size_t logbuf_read(uint32_t since_seq, char *out, size_t cap, uint32_t *next_seq, uint32_t *first_seq);

// The seq the next line gets: the number of lines stored since boot.
uint32_t logbuf_last_seq(void);

// Random id of this boot (esp_random in logbuf_init): sent with every log message so the app can
// tell a reboot from a gap.
uint32_t logbuf_boot_id(void);

// Messages not captured since boot because the ring was busy (never waits, so they are dropped).
uint32_t logbuf_dropped(void);
