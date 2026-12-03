// Board log ring (logbuf.h). The log hook runs in whatever task logs, so it never waits: it takes
// the try-lock, formats into a static buffer and stores the lines under the lock. When the lock
// is busy the message is dropped and counted. No logging inside the hook (it would call itself).
//
// Ring record: uint32 seq, uint16 length, the text (no newline). Records wrap around the end of
// the buffer byte by byte; the oldest record is at s_tail, the newest ends at s_tail + s_used.
#include "logbuf.h"

#include <stdarg.h>
#include <stdatomic.h>
#include <stdbool.h>
#include <stdio.h>
#include <string.h>

#include "esp_heap_caps.h"
#include "esp_log.h"
#include "esp_random.h"
#include "esp_system.h"
#include "esp_timer.h"
#include "freertos/FreeRTOS.h"
#include "freertos/task.h"

#define RING_PSRAM (64 * 1024)
#define RING_INTERNAL (16 * 1024)
#define REC_HDR 6        // uint32 seq + uint16 length
#define LINE_MAX 256     // a stored line, stamp included
#define BODY_MAX (LINE_MAX - 16)   // the text part: room left for the "(ms) " stamp (at most 13 bytes)
#define FMT_MAX 320      // one formatted ESP_LOG message; longer ones are cut

static vprintf_like_t s_prev;
static uint8_t *s_buf;                 // NULL until logbuf_init has the memory
static size_t s_cap;
// Everything below marked (lock) is only touched with s_busy held.
static atomic_flag s_busy = ATOMIC_FLAG_INIT;
static char s_fmt[FMT_MAX];            // (lock) the formatted message
static char s_body[BODY_MAX];          // (lock) one cleaned line
static char s_line[LINE_MAX];          // (lock) one stored line with its stamp
static size_t s_tail;                  // (lock) offset of the oldest record
static size_t s_used;                  // (lock) bytes of records in the ring
static volatile uint32_t s_oldest;     // (lock) seq of the oldest record (s_next when empty)
static volatile uint32_t s_next;       // (lock) seq of the next line
static atomic_uint s_dropped;          // messages not captured because the lock was busy
static uint32_t s_boot;                // random id of this boot, set once in logbuf_init

// ---- ring (caller holds s_busy) --------------------------------------------------

static void ring_put(size_t off, const void *src, size_t n)
{
    size_t first = s_cap - off;
    if (first > n) first = n;
    memcpy(s_buf + off, src, first);
    memcpy(s_buf, (const uint8_t *)src + first, n - first);
}

static void ring_get(size_t off, void *dst, size_t n)
{
    size_t first = s_cap - off;
    if (first > n) first = n;
    memcpy(dst, s_buf + off, first);
    memcpy((uint8_t *)dst + first, s_buf, n - first);
}

static void rec_head(size_t off, uint32_t *seq, uint16_t *len)
{
    uint8_t h[REC_HDR];
    ring_get(off, h, REC_HDR);
    *seq = (uint32_t)h[0] | (uint32_t)h[1] << 8 | (uint32_t)h[2] << 16 | (uint32_t)h[3] << 24;
    *len = (uint16_t)(h[4] | h[5] << 8);
}

static void store_locked(const char *text, size_t len)
{
    const size_t need = REC_HDR + len;
    if (need > s_cap) return;
    while (s_cap - s_used < need) {   // drop the oldest lines
        uint32_t seq;
        uint16_t old;
        rec_head(s_tail, &seq, &old);
        s_tail = (s_tail + REC_HDR + old) % s_cap;
        s_used -= REC_HDR + old;
        s_oldest = seq + 1;
    }
    if (s_used == 0) s_oldest = s_next;
    const size_t off = (s_tail + s_used) % s_cap;
    const uint32_t seq = s_next;
    uint8_t h[REC_HDR] = {
        (uint8_t)seq, (uint8_t)(seq >> 8), (uint8_t)(seq >> 16), (uint8_t)(seq >> 24),
        (uint8_t)len, (uint8_t)(len >> 8),
    };
    ring_put(off, h, REC_HDR);
    ring_put((off + REC_HDR) % s_cap, text, len);
    s_used += need;
    s_next = seq + 1;
}

// Locks the ring for a reader (tasks only: it waits).
static void lock_reader(void)
{
    while (atomic_flag_test_and_set(&s_busy)) vTaskDelay(1);
}

// ---- text ------------------------------------------------------------------------

// Length of the valid UTF-8 sequence starting at s[i], 0 when it is not valid.
static size_t utf8_seq(const unsigned char *s, size_t n, size_t i)
{
    const unsigned c = s[i];
    if (c < 0x80) return 1;
    size_t len;
    unsigned lo = 0x80, hi = 0xBF;
    if (c >= 0xC2 && c <= 0xDF) {
        len = 2;
    } else if (c >= 0xE0 && c <= 0xEF) {
        len = 3;
        if (c == 0xE0) lo = 0xA0;   // no overlong forms
        if (c == 0xED) hi = 0x9F;   // no surrogates
    } else if (c >= 0xF0 && c <= 0xF4) {
        len = 4;
        if (c == 0xF0) lo = 0x90;
        if (c == 0xF4) hi = 0x8F;   // up to U+10FFFF
    } else {
        return 0;
    }
    if (i + len > n) return 0;
    if (s[i + 1] < lo || s[i + 1] > hi) return 0;
    for (size_t k = 2; k < len; k++) {
        if (s[i + k] < 0x80 || s[i + k] > 0xBF) return 0;
    }
    return len;
}

// The text of one log line into s_body (lock): ANSI colour codes and control characters removed,
// bytes that are not valid UTF-8 replaced by '?', so the result is always valid UTF-8.
// Returns the length (no newline inside).
static size_t clean_body(const char *s, size_t n)
{
    const unsigned char *u = (const unsigned char *)s;
    size_t m = 0;
    for (size_t i = 0; i < n;) {
        const unsigned char c = u[i];
        if (c == 0x1b && i + 1 < n && u[i + 1] == '[') {   // ESC [ ... final byte (0x40-0x7e)
            i += 2;
            while (i < n && !(u[i] >= 0x40 && u[i] <= 0x7e)) i++;
            i++;
            continue;
        }
        if (c < 0x20 && c != '\t') {
            i++;
            continue;
        }
        const size_t len = utf8_seq(u, n, i);
        if (len == 0) {
            if (m + 1 > BODY_MAX) break;
            s_body[m++] = '?';
            i++;
            continue;
        }
        if (m + len > BODY_MAX) break;
        memcpy(s_body + m, u + i, len);
        m += len;
        i += len;
    }
    return m;
}

// Splits formatted text into lines and stores each one with a stamp when it has none (lock).
// ESP_LOG lines start "I (123) tag:" and carry their own; printf output does not.
static void ingest_locked(const char *text, size_t n)
{
    size_t start = 0;
    for (size_t i = 0; i <= n; i++) {
        if (i < n && text[i] != '\n') continue;
        const size_t blen = clean_body(text + start, i - start);
        if (blen) {
            const bool stamped = blen >= 3 && memchr("EWIDV", s_body[0], 5) && s_body[1] == ' ' && s_body[2] == '(';
            size_t k = 0;
            if (!stamped) {
                const int w = snprintf(s_line, sizeof(s_line), "(%lu) ", (unsigned long)(esp_timer_get_time() / 1000));
                k = (w > 0 && w < (int)sizeof(s_line)) ? (size_t)w : 0;
            }
            memcpy(s_line + k, s_body, blen);
            store_locked(s_line, k + blen);
        }
        start = i + 1;
    }
}

// ---- hook (any task) -------------------------------------------------------------

// Formats and stores one message. Never waits: a busy ring drops the message and counts it.
static void capture(const char *fmt, va_list ap)
{
    if (atomic_flag_test_and_set(&s_busy)) {
        atomic_fetch_add(&s_dropped, 1);
        return;
    }
    const int n = vsnprintf(s_fmt, sizeof(s_fmt), fmt, ap);
    if (n > 0) ingest_locked(s_fmt, n < (int)sizeof(s_fmt) ? (size_t)n : sizeof(s_fmt) - 1);
    atomic_flag_clear(&s_busy);
}

static int hook(const char *fmt, va_list ap)
{
    va_list copy;
    va_copy(copy, ap);
    const int ret = s_prev ? s_prev(fmt, ap) : vprintf(fmt, ap);   // serial, unchanged
    if (s_buf) capture(fmt, copy);
    va_end(copy);
    return ret;
}

// ---- public API ------------------------------------------------------------------

void logbuf_init(void)
{
    s_boot = esp_random();
    s_prev = esp_log_set_vprintf(hook);
    size_t cap = RING_PSRAM;
    uint8_t *buf = heap_caps_malloc(cap, MALLOC_CAP_SPIRAM | MALLOC_CAP_8BIT);
    if (!buf) {
        cap = RING_INTERNAL;
        buf = heap_caps_malloc(cap, MALLOC_CAP_INTERNAL | MALLOC_CAP_8BIT);
    }
    if (!buf) return;   // no ring: the log still goes to serial
    lock_reader();
    s_buf = buf;
    s_cap = cap;
    atomic_flag_clear(&s_busy);
}

uint32_t logbuf_boot_id(void)
{
    return s_boot;
}

uint32_t logbuf_dropped(void)
{
    return atomic_load(&s_dropped);
}

// Only records with seq >= the start are copied; the walk before them reads 6-byte headers only.
size_t logbuf_read(uint32_t since_seq, char *out, size_t cap, uint32_t *next_seq, uint32_t *first_seq)
{
    size_t copied = 0;
    size_t lines = 0;
    uint32_t first = 0;
    bool first_set = false;
    if (out && cap) out[0] = 0;
    lock_reader();
    uint32_t start = since_seq < s_oldest ? s_oldest : since_seq;
    if (since_seq > s_next) start = s_oldest;   // ahead of this boot: start over
    uint32_t after = start;
    if (s_buf && out && cap && start < s_next) {
        size_t off = s_tail;
        for (size_t used = 0; used < s_used;) {
            uint32_t seq;
            uint16_t len;
            rec_head(off, &seq, &len);
            const size_t rec = REC_HDR + len;
            if (seq >= start) {
                if (copied + len + 2 > cap) break;   // text, '\n', terminator must fit
                ring_get((off + REC_HDR) % s_cap, out + copied, len);
                copied += len;
                out[copied++] = '\n';
                if (!first_set) {
                    first = seq;
                    first_set = true;
                }
                after = seq + 1;
                lines++;
            }
            off = (off + rec) % s_cap;
            used += rec;
        }
    }
    if (out && cap) out[copied] = 0;
    atomic_flag_clear(&s_busy);
    if (next_seq) *next_seq = after;
    if (first_seq) *first_seq = first_set ? first : after;
    return lines;
}

uint32_t logbuf_last_seq(void)
{
    lock_reader();
    const uint32_t v = s_next;
    atomic_flag_clear(&s_busy);
    return v;
}
