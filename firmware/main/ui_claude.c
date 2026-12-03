// AI agent usage (Claude Code or Codex, see g_claude.provider): plan limits
// plus token totals from local transcripts, sent by the companion.
#include <stdio.h>
#include <string.h>

#include "audio.h"
#include "icons.h"
#include "ui_internal.h"
#include "voice.h"
#include "wake.h"

#define CARD_W ((CONTENT_W - 2 * 12) / 3)
#define TOP_H (UI_COMPACT ? 150 : 166)
#define HIST_CHART_H (CONTENT_H - TOP_H - 12 - 32 - 24 - 32)   // 174 beside a rail, 122 above the dock
#define CHART_W 400

hub_claude_t g_claude;
hub_voice_t g_voice;
bool g_voice_enabled;

// Voice input: the mic button in the history card's header and the panel over that card.
#define MIC_BTN 32
typedef struct {
    lv_obj_t *btn, *btn_icon;    // mic / stop, over the panel
    lv_obj_t *wake_btn, *wake_icon;   // wake word switch, left of the mic button (wake.c)
    lv_obj_t *root;              // the panel (covers the history card)
    lv_obj_t *dot, *icon, *title, *bar, *time, *body, *hint;
} voice_panel_t;
static voice_panel_t s_v;

// A limit card, all left-aligned: caption, percentage, bar, reset time, then a
// muted line ("as of ...", or what an estimate means).
typedef struct {
    lv_obj_t *bar, *pct, *big, *sub, *reset;
    int inner_h;
} limit_card_t;

static limit_card_t s_5h, s_7d;
static lv_obj_t *s_today_val[4];
static lv_obj_t *s_chart, *s_day_lbl[HUB_CLAUDE_DAYS], *s_peak;
static lv_chart_series_t *s_ser;
static lv_obj_t *s_model_name[HUB_CLAUDE_MODELS], *s_model_bar[HUB_CLAUDE_MODELS], *s_model_val[HUB_CLAUDE_MODELS];
static lv_obj_t *s_offline, *s_hist;
static int s_models_h, s_models_x;

// Model rows (name, tokens, bar) spread from under the caption down to the
// card's bottom edge. One or two models sit packed under the caption on the
// pitch four would use, so they don't end up far apart.
static void place_model(int i, int count)
{
    const int first = 28, row = 28;   // name on top, its bar 22 px lower
    int slots = count < 3 ? HUB_CLAUDE_MODELS : count;
    int pitch = (s_models_h - first - row) / (slots - 1);
    int y = first + i * pitch;
    lv_obj_set_pos(s_model_name[i], s_models_x, y);
    lv_obj_set_pos(s_model_val[i], s_models_x + lv_obj_get_width(s_model_bar[i]) - 80, y + 2);
    lv_obj_set_pos(s_model_bar[i], s_models_x, y + 22);
}

lv_obj_t *claude_history_card(void)
{
    return s_hist;
}

void ui_fmt_tokens(char *buf, size_t n, double t)
{
    if (t >= 1e9) snprintf(buf, n, "%.1fB", t / 1e9);
    else if (t >= 1e6) snprintf(buf, n, "%.1fM", t / 1e6);
    else if (t >= 1e3) snprintf(buf, n, "%.0fK", t / 1e3);
    else snprintf(buf, n, "%d", (int)t);
}

void ui_fmt_countdown(char *buf, size_t n, time_t reset)
{
    long s = (long)(reset - time(NULL));
    if (s <= 0) {
        strlcpy(buf, "Resetting now", n);
    } else if (s >= 86400) {
        struct tm tm;
        char when[24], t[16];
        localtime_r(&reset, &tm);
        strftime(when, sizeof(when), "%a", &tm);
        ui_fmt_clock(t, sizeof(t), reset);
        snprintf(buf, n, "Resets %s %s", when, t);
    } else if (s >= 3600) {
        snprintf(buf, n, "Resets in %ldh %02ldm", s / 3600, (s / 60) % 60);
    } else {
        snprintf(buf, n, "Resets in %ldm", (s + 59) / 60);
    }
}

uint32_t ui_level_color(float pct)
{
    return pct >= 80 ? COL_BAD : pct >= 50 ? COL_WARN : COL_GOOD;
}

static void make_limit_card(lv_obj_t *page, limit_card_t *c, int x, const char *title)
{
    lv_obj_t *card = ui_card(page);
    lv_obj_set_size(card, CARD_W, TOP_H);
    lv_obj_set_pos(card, x, 0);
    const int inner = CARD_W - 32;
    lv_obj_t *t = ui_caption(card, title);
    lv_obj_set_pos(t, 0, 0);

    c->pct = ui_label(card, g_font_28, COL_TEXT, "");
    lv_obj_set_pos(c->pct, 0, 22);
    // Shown instead of the percentage and bar when there is no limit data.
    c->big = ui_label(card, g_font_28, COL_TEXT, "");
    lv_obj_set_pos(c->big, 0, 22);

    c->bar = ui_bar(card, COL_GOOD);
    lv_obj_set_size(c->bar, inner, 8);
    lv_obj_set_pos(c->bar, 0, 62);

    c->reset = ui_label(card, g_font_16, COL_TEXT, "");
    lv_obj_set_width(c->reset, inner);
    lv_label_set_long_mode(c->reset, LV_LABEL_LONG_DOT);
    c->sub = ui_label(card, g_font_14, COL_MUTED, "");
    lv_obj_set_width(c->sub, inner);
    lv_label_set_long_mode(c->sub, LV_LABEL_LONG_DOT);
    lv_obj_update_layout(card);
    c->inner_h = lv_obj_get_content_height(card);
}

// Fill the card's height: caption at the top, the reset line (and the muted line
// under it, when there is one) at the bottom, percentage and bar centred between.
static void place_limit(limit_card_t *c)
{
    const int cap_h = lv_font_get_line_height(g_font_14), pct_h = lv_font_get_line_height(g_font_28);
    const int reset_h = lv_font_get_line_height(g_font_16), sub_h = lv_font_get_line_height(g_font_14);
    bool has_sub = lv_label_get_text(c->sub)[0] != 0;
    int sub_y = c->inner_h - sub_h;
    int reset_y = has_sub ? sub_y - reset_h : c->inner_h - reset_h;
    int block = pct_h + 6 + 8;   // percentage, gap, bar
    int top = cap_h + (reset_y - cap_h - block) / 2;
    lv_obj_set_y(c->pct, top);
    lv_obj_set_y(c->big, top);
    lv_obj_set_y(c->bar, top + pct_h + 6);
    lv_obj_set_y(c->reset, reset_y);
    lv_obj_set_y(c->sub, sub_y);
}

static void show_bar(limit_card_t *c, bool on)
{
    if (on) {
        lv_obj_remove_flag(c->bar, LV_OBJ_FLAG_HIDDEN);
        lv_obj_remove_flag(c->pct, LV_OBJ_FLAG_HIDDEN);
        lv_obj_add_flag(c->big, LV_OBJ_FLAG_HIDDEN);
    } else {
        lv_obj_add_flag(c->bar, LV_OBJ_FLAG_HIDDEN);
        lv_obj_add_flag(c->pct, LV_OBJ_FLAG_HIDDEN);
        lv_obj_remove_flag(c->big, LV_OBJ_FLAG_HIDDEN);
    }
}

static void set_limit(limit_card_t *c, float pct)
{
    char buf[12];
    uint32_t color = ui_level_color(pct);
    show_bar(c, true);
    lv_bar_set_value(c->bar, (int)(pct + 0.5f), LV_ANIM_ON);
    ui_bar_set_color(c->bar, color);
    snprintf(buf, sizeof(buf), "%d%%", (int)(pct + 0.5f));
    lv_label_set_text(c->pct, buf);
    lv_obj_set_style_text_color(c->pct, lv_color_hex(color), 0);
}

// ---- voice input -------------------------------------------------------------------

static void set_shown(lv_obj_t *o, bool shown)
{
    if (shown) lv_obj_remove_flag(o, LV_OBJ_FLAG_HIDDEN);
    else lv_obj_add_flag(o, LV_OBJ_FLAG_HIDDEN);
}

static void set_text(lv_obj_t *label, const char *text)
{
    if (strcmp(lv_label_get_text(label), text) != 0) lv_label_set_text(label, text);
}

static void voice_btn_cb(lv_event_t *e)
{
    (void)e;
    voice_toggle();
}

// The wake word switch: "hearing" when "Computer" is listened for, mic off when not.
static void wake_ui_refresh(void)
{
    const bool on = wake_enabled();
    set_shown(s_v.wake_btn, g_voice_enabled && wake_available());
    set_text(s_v.wake_icon, on ? ICON_HEARING : ICON_MIC_OFF);
    lv_obj_set_style_text_color(s_v.wake_icon, lv_color_hex(on ? COL_ACCENT : COL_MUTED), 0);
}

static void wake_btn_cb(lv_event_t *e)
{
    (void)e;
    wake_set_enabled(!wake_enabled());
    wake_ui_refresh();
}

// Tap the panel to close a transcript, an answer (stops its speech) or an error.
static void voice_panel_cb(lv_event_t *e)
{
    (void)e;
    if (g_voice.state == VOICE_DONE || g_voice.state == VOICE_ERROR || g_voice.state == VOICE_ANSWER) {
        audio_stop_clip();
        g_voice.state = VOICE_IDLE;
        voice_ui_refresh();
    }
}

// While listening: the level, the time so far and the blinking privacy dot.
static void voice_live(void)
{
    if (!s_v.root || g_voice.state != VOICE_LISTENING) return;
    int level = g_voice.level < 0 ? 0 : g_voice.level > 100 ? 100 : g_voice.level;
    lv_bar_set_value(s_v.bar, level, LV_ANIM_OFF);
    int max_s = HUB_VOICE_MAX_MS / 1000;
    int s = g_voice.elapsed_ms / 1000;
    s = s < 0 ? 0 : s > max_s ? max_s : s;
    char buf[32];
    snprintf(buf, sizeof(buf), "0:%02d / 0:%02d", s, max_s);
    set_text(s_v.time, buf);
    // Blinks between full and faint (half seconds of the recording), never off: the mic is on.
    lv_opa_t opa = (g_voice.elapsed_ms / 500) & 1 ? LV_OPA_30 : LV_OPA_COVER;
    if (lv_obj_get_style_bg_opa(s_v.dot, 0) != opa) lv_obj_set_style_bg_opa(s_v.dot, opa, 0);
}

static void overlay_refresh(void);

static void voice_timer_cb(lv_timer_t *t)
{
    (void)t;
    voice_poll();
    voice_live();
    wake_ui_refresh();   // also shows changes from the companion
    overlay_refresh();   // and the page the user is on
}

// The text and icon of the current voice state. The panel and the overlay show the same.
typedef struct {
    const char *icon, *title, *body, *hint;
    uint32_t icon_col, body_col;
    char buf[2 * HUB_VOICE_TEXT + 8];   // an error under a transcript
    char timer_hint[40];
} voice_view_t;
static voice_view_t s_view;

static void voice_view(voice_view_t *v)
{
    v->icon = ICON_MIC;
    v->title = "";
    v->body = "";
    v->hint = "Tap to close";
    v->icon_col = COL_MUTED;
    v->body_col = COL_MUTED;
    switch (g_voice.state) {
    case VOICE_LISTENING:
        v->title = "Listening";
        v->hint = "Tap stop to send";
        break;
    case VOICE_WORKING:
        v->icon = ICON_HOURGLASS_BOTTOM;
        v->title = "Transcribing...";
        v->body = "Your PC turns the recording into text";
        v->hint = "";
        break;
    case VOICE_DONE:
        if (g_voice.text[0]) {
            v->icon = ICON_CHECK;
            v->icon_col = COL_GOOD;
            v->title = "You said";
            v->body = g_voice.text;
            v->body_col = COL_TEXT;
        } else {
            v->title = "Nothing heard";
            v->body = "Tap the mic and speak a little closer to the board";
        }
        break;
    case VOICE_THINKING:
        v->icon = ICON_HOURGLASS_BOTTOM;
        v->title = "Thinking...";
        v->body = g_voice.text;
        v->hint = "";
        break;
    case VOICE_ANSWER:
        v->icon = ICON_CHECK;
        v->icon_col = COL_GOOD;
        v->title = g_voice.text;
        v->body = g_voice.answer;
        v->body_col = COL_TEXT;
        if (g_voice.timer_s > 0) {
            char t[16];
            ui_fmt_duration(t, sizeof(t), g_voice.timer_s);
            snprintf(v->timer_hint, sizeof(v->timer_hint), "Timer %s started", t);
            v->hint = v->timer_hint;
        }
        break;
    default: {   // VOICE_ERROR: the error, under the transcript when there is one
        v->icon = ICON_ERROR;
        v->icon_col = COL_BAD;
        v->title = "Voice input failed";
        const char *err = g_voice.answer[0] ? g_voice.answer : "Something went wrong";
        if (g_voice.text[0]) {
            snprintf(v->buf, sizeof(v->buf), "\"%s\"\n%s", g_voice.text, err);
            v->body = v->buf;
        } else {
            v->body = err;
        }
        v->body_col = COL_TEXT;
        break;
    }
    }
}

// ---- voice overlay ---------------------------------------------------------------
// The same panel over another page: a wake-word recording, or a tap elsewhere. It sits on the
// top layer and follows the voice state; the AI page keeps its own panel.

typedef struct {
    lv_obj_t *root, *head, *dot, *icon, *title, *bar, *time, *body, *hint;
} overlay_t;
static overlay_t s_ov;

// A tap works as on the panel: listening stops and sends, otherwise it closes (and stops a reply).
static void overlay_cb(lv_event_t *e)
{
    (void)e;
    if (g_voice.state == VOICE_LISTENING) voice_toggle();
    else voice_panel_cb(NULL);
}

static void overlay_create(void)
{
    lv_obj_t *p = ui_card(lv_layer_top());
    s_ov.root = p;
    lv_obj_set_size(p, CONTENT_W, LV_SIZE_CONTENT);
    lv_obj_align(p, LV_ALIGN_TOP_MID, 0, PAD);
    lv_obj_set_flex_flow(p, LV_FLEX_FLOW_COLUMN);
    lv_obj_set_style_pad_row(p, 12, 0);
    lv_obj_add_flag(p, LV_OBJ_FLAG_HIDDEN | LV_OBJ_FLAG_CLICKABLE);
    lv_obj_remove_flag(p, LV_OBJ_FLAG_SCROLLABLE);
    lv_obj_add_event_cb(p, overlay_cb, LV_EVENT_CLICKED, NULL);

    // Header row: the red dot or the icon, then the title.
    s_ov.head = lv_obj_create(p);
    lv_obj_remove_style_all(s_ov.head);
    lv_obj_set_size(s_ov.head, LV_PCT(100), LV_SIZE_CONTENT);
    lv_obj_set_flex_flow(s_ov.head, LV_FLEX_FLOW_ROW);
    lv_obj_set_flex_align(s_ov.head, LV_FLEX_ALIGN_START, LV_FLEX_ALIGN_CENTER, LV_FLEX_ALIGN_CENTER);
    lv_obj_set_style_pad_column(s_ov.head, 12, 0);
    s_ov.dot = lv_obj_create(s_ov.head);
    lv_obj_remove_style_all(s_ov.dot);
    lv_obj_set_size(s_ov.dot, 12, 12);
    lv_obj_set_style_radius(s_ov.dot, LV_RADIUS_CIRCLE, 0);
    lv_obj_set_style_bg_color(s_ov.dot, lv_color_hex(COL_BAD), 0);
    lv_obj_set_style_bg_opa(s_ov.dot, LV_OPA_COVER, 0);
    s_ov.icon = ui_label(s_ov.head, g_icon_24, COL_MUTED, ICON_MIC);
    s_ov.title = ui_label(s_ov.head, g_font_24, COL_TEXT, "");

    s_ov.bar = ui_bar(p, COL_ACCENT2);
    lv_obj_set_width(s_ov.bar, LV_PCT(100));
    s_ov.time = ui_label(p, g_font_20, COL_MUTED, "");
    s_ov.body = ui_label(p, g_font_20, COL_TEXT, "");
    lv_obj_set_width(s_ov.body, LV_PCT(100));
    lv_label_set_long_mode(s_ov.body, LV_LABEL_LONG_WRAP);
    s_ov.hint = ui_label(p, g_font_14, COL_MUTED, "");
}

// Shown while the AI page is not on screen and the voice state is not idle.
static void overlay_refresh(void)
{
    const hub_voice_state_t st = g_voice.state;
    const bool show = s_ov.root && st != VOICE_IDLE && !ui_ai_page_shown();
    set_shown(s_ov.root, show);
    if (!show) return;
    voice_view(&s_view);
    const bool listening = st == VOICE_LISTENING;
    set_shown(s_ov.dot, listening);
    set_shown(s_ov.icon, !listening);
    set_shown(s_ov.bar, listening);
    set_shown(s_ov.time, listening);
    set_shown(s_ov.body, !listening);
    set_text(s_ov.icon, s_view.icon);
    lv_obj_set_style_text_color(s_ov.icon, lv_color_hex(s_view.icon_col), 0);
    set_text(s_ov.title, s_view.title);
    set_text(s_ov.body, s_view.body);
    lv_obj_set_style_text_color(s_ov.body, lv_color_hex(s_view.body_col), 0);
    set_text(s_ov.hint, s_view.hint);
    if (listening) {
        const int level = g_voice.level < 0 ? 0 : g_voice.level > 100 ? 100 : g_voice.level;
        lv_bar_set_value(s_ov.bar, level, LV_ANIM_OFF);
        const int max_s = HUB_VOICE_MAX_MS / 1000;
        int s = g_voice.elapsed_ms / 1000;
        s = s < 0 ? 0 : s > max_s ? max_s : s;
        char buf[32];
        snprintf(buf, sizeof(buf), "0:%02d / 0:%02d", s, max_s);
        set_text(s_ov.time, buf);
        lv_opa_t opa = (g_voice.elapsed_ms / 500) & 1 ? LV_OPA_30 : LV_OPA_COVER;
        if (lv_obj_get_style_bg_opa(s_ov.dot, 0) != opa) lv_obj_set_style_bg_opa(s_ov.dot, opa, 0);
    }
}

void voice_ui_refresh(void)
{
    if (!s_v.root) return;
    const hub_voice_state_t st = g_voice.state;
    bool can = g_voice_enabled && audio_mic_available();
    // Offline, the header's right side says so (s_offline) and there is nobody to send to.
    set_shown(s_v.btn, can && g_pc_online && st != VOICE_WORKING && st != VOICE_THINKING);
    set_text(s_v.btn_icon, st == VOICE_LISTENING ? ICON_STOP : ICON_MIC);
    set_shown(s_v.root, st != VOICE_IDLE);
    if (st != VOICE_IDLE) {
        const bool listening = st == VOICE_LISTENING;
        set_shown(s_v.dot, listening);
        set_shown(s_v.icon, !listening);
        set_shown(s_v.bar, listening);
        set_shown(s_v.time, listening);
        set_shown(s_v.body, !listening);
        voice_view(&s_view);
        set_text(s_v.icon, s_view.icon);
        lv_obj_set_style_text_color(s_v.icon, lv_color_hex(s_view.icon_col), 0);
        set_text(s_v.title, s_view.title);
        set_text(s_v.body, s_view.body);
        lv_obj_set_style_text_color(s_v.body, lv_color_hex(s_view.body_col), 0);
        set_text(s_v.hint, s_view.hint);
        voice_live();
    }
    overlay_refresh();
}

void ui_set_voice(bool enabled)
{
    g_voice_enabled = enabled;
    if (!enabled) {
        voice_abort();
        g_voice.state = VOICE_IDLE;
    }
    voice_ui_refresh();
}

bool ui_voice_thinking(void)
{
    return g_voice.state == VOICE_THINKING;
}

void ui_voice_result(hub_voice_state_t state, const char *text, const char *answer, int timer_s, int level,
                     int elapsed_ms)
{
#ifndef HUB_SIM
    // The board takes an answer only while it waits for one (not after giving up).
    bool waiting = g_voice.state == VOICE_WORKING || g_voice.state == VOICE_THINKING;
    if (!waiting || state == VOICE_LISTENING || state == VOICE_IDLE) return;
    if (state == VOICE_WORKING && g_voice.state == VOICE_THINKING) return;   // never back
#endif
    // A repeated WORKING or THINKING keeps its timeout.
    if ((state == VOICE_WORKING || state == VOICE_THINKING) && state == g_voice.state) return;
    g_voice.state = state;
    g_voice.since_ms = lv_tick_get();
    g_voice.level = level;
    g_voice.elapsed_ms = elapsed_ms;
    strlcpy(g_voice.text, text ? text : "", sizeof(g_voice.text));
    strlcpy(g_voice.answer, answer ? answer : "", sizeof(g_voice.answer));
    g_voice.timer_s = 0;
    if (state == VOICE_ANSWER && timer_s > 0) {
        g_voice.timer_s = timer_s > 86400 ? 86400 : timer_s;
        timer_start(g_voice.timer_s);
    }
    voice_ui_refresh();
}

// The panel covers the whole history card (as the alert does); the mic button sits in
// the card's header at the top right, above the panel, so it stays where it was.
static void voice_create(lv_obj_t *hist, int card_h)
{
    const int edge = lv_obj_get_style_pad_left(hist, 0) + lv_obj_get_style_border_width(hist, 0);
    const int iw = CONTENT_W - 2 * edge, ih = card_h - 2 * edge;
    const int title_h = lv_font_get_line_height(g_font_24), hint_h = lv_font_get_line_height(g_font_14);
    const int body_y = title_h + 14;

    lv_obj_t *p = lv_obj_create(hist);
    s_v.root = p;
    lv_obj_remove_style_all(p);
    lv_obj_add_flag(p, LV_OBJ_FLAG_IGNORE_LAYOUT | LV_OBJ_FLAG_CLICKABLE | LV_OBJ_FLAG_HIDDEN);
    lv_obj_remove_flag(p, LV_OBJ_FLAG_SCROLLABLE);
    lv_obj_set_style_bg_color(p, lv_color_hex(COL_CARD), 0);
    lv_obj_set_style_bg_opa(p, LV_OPA_COVER, 0);
    lv_obj_set_style_radius(p, lv_obj_get_style_radius(hist, 0), 0);
    lv_obj_set_style_border_color(p, lv_color_hex(COL_BORDER), 0);
    lv_obj_set_style_border_width(p, lv_obj_get_style_border_width(hist, 0), 0);
    lv_obj_set_style_pad_all(p, lv_obj_get_style_pad_left(hist, 0), 0);
    lv_obj_set_size(p, CONTENT_W, card_h);
    lv_obj_set_pos(p, -edge, -edge);
    lv_obj_add_event_cb(p, voice_panel_cb, LV_EVENT_CLICKED, NULL);

    // Header: a 24 px slot (red dot or icon), the title.
    s_v.dot = lv_obj_create(p);
    lv_obj_remove_style_all(s_v.dot);
    lv_obj_set_size(s_v.dot, 12, 12);
    lv_obj_set_style_radius(s_v.dot, LV_RADIUS_CIRCLE, 0);
    lv_obj_set_style_bg_color(s_v.dot, lv_color_hex(COL_BAD), 0);
    lv_obj_set_style_bg_opa(s_v.dot, LV_OPA_COVER, 0);
    lv_obj_set_pos(s_v.dot, 6, (title_h - 12) / 2);
    s_v.icon = ui_label(p, g_icon_24, COL_MUTED, ICON_MIC);
    lv_obj_set_pos(s_v.icon, 0, (title_h - 24) / 2);
    s_v.title = ui_label(p, g_font_24, COL_TEXT, "");
    lv_obj_set_width(s_v.title, iw - 32 - MIC_BTN - 12);
    lv_label_set_long_mode(s_v.title, LV_LABEL_LONG_DOT);
    lv_obj_set_pos(s_v.title, 32, 0);

    // Listening: the level bar and the time on one row.
    const int time_w = 120, row_h = lv_font_get_line_height(g_font_20);
    s_v.bar = ui_bar(p, COL_ACCENT2);
    lv_obj_set_size(s_v.bar, iw - time_w - 16, 8);
    lv_obj_set_pos(s_v.bar, 0, body_y + (row_h - 8) / 2);
    s_v.time = ui_label(p, g_font_20, COL_MUTED, "");
    lv_obj_set_width(s_v.time, time_w);
    lv_obj_set_style_text_align(s_v.time, LV_TEXT_ALIGN_RIGHT, 0);
    lv_obj_set_pos(s_v.time, iw - time_w, body_y);

    // Otherwise: the transcript, error or note, wrapped down to the hint.
    const int hint_y = ih - hint_h;
    s_v.body = ui_label(p, g_font_20, COL_TEXT, "");
    lv_obj_set_size(s_v.body, iw, hint_y - 8 - body_y);
    lv_label_set_long_mode(s_v.body, LV_LABEL_LONG_DOT);
    lv_obj_set_pos(s_v.body, 0, body_y);
    s_v.hint = ui_label(p, g_font_14, COL_MUTED, "");
    lv_obj_set_pos(s_v.hint, 0, hint_y);

    // Created after the panel, so it is drawn (and tapped) on top of it.
    s_v.btn = ui_round_button(hist, MIC_BTN, COL_ACCENT, g_icon_24, ICON_MIC, voice_btn_cb, NULL);
    s_v.btn_icon = lv_obj_get_child(s_v.btn, 0);
    lv_obj_align(s_v.btn, LV_ALIGN_TOP_RIGHT, 0, -(MIC_BTN - lv_font_get_line_height(g_font_14)) / 2);
    s_v.wake_btn = ui_round_button(hist, MIC_BTN, COL_CARD_HI, g_icon_24, ICON_MIC_OFF, wake_btn_cb, NULL);
    s_v.wake_icon = lv_obj_get_child(s_v.wake_btn, 0);
    lv_obj_align(s_v.wake_btn, LV_ALIGN_TOP_RIGHT, -(MIC_BTN + 12), -(MIC_BTN - lv_font_get_line_height(g_font_14)) / 2);
    wake_ui_refresh();
    overlay_create();

    lv_timer_create(voice_timer_cb, 100, NULL);
}

void claude_create(lv_obj_t *page)
{
    make_limit_card(page, &s_5h, 0, "5-HOUR LIMIT");
    make_limit_card(page, &s_7d, CARD_W + 12, "WEEKLY LIMIT");

    lv_obj_t *today = ui_card(page);
    lv_obj_set_size(today, CARD_W, TOP_H);
    lv_obj_set_pos(today, 2 * (CARD_W + 12), 0);
    lv_obj_t *t = ui_caption(today, "TODAY");
    lv_obj_set_pos(t, 0, 0);
    // Rows spread from under the caption to the card's bottom edge.
    lv_obj_update_layout(today);
    const int row_h = lv_font_get_line_height(g_font_16), first = lv_font_get_line_height(g_font_14) + 6;
    const int pitch = (lv_obj_get_content_height(today) - first - row_h) / 3;
    static const char *names[4] = {"Tokens", "Output", "Messages", "Last hour"};
    for (int i = 0; i < 4; i++) {
        lv_obj_t *n = ui_label(today, g_font_16, COL_MUTED, names[i]);
        lv_obj_set_pos(n, 0, first + i * pitch);
        s_today_val[i] = ui_label(today, g_font_16, COL_TEXT, "--");
        lv_obj_set_width(s_today_val[i], 90);
        lv_obj_set_style_text_align(s_today_val[i], LV_TEXT_ALIGN_RIGHT, 0);
        lv_obj_set_pos(s_today_val[i], CARD_W - 32 - 90, first + i * pitch);
    }

    lv_obj_t *hist = ui_card(page);
    s_hist = hist;
    lv_obj_set_size(hist, CONTENT_W, CONTENT_H - TOP_H - 12);
    lv_obj_set_pos(hist, 0, TOP_H + 12);
    lv_obj_t *h = ui_caption(hist, "LAST 7 DAYS");
    lv_obj_set_pos(h, 0, 0);
    s_peak = ui_label(hist, g_font_14, COL_DIM, "");
    lv_obj_align(s_peak, LV_ALIGN_TOP_LEFT, CHART_W - 150, 0);
    lv_obj_set_width(s_peak, 150);
    lv_obj_set_style_text_align(s_peak, LV_TEXT_ALIGN_RIGHT, 0);

    s_chart = lv_chart_create(hist);
    lv_obj_set_size(s_chart, CHART_W, HIST_CHART_H);
    lv_obj_set_pos(s_chart, 0, 24);
    lv_chart_set_type(s_chart, LV_CHART_TYPE_BAR);
    lv_chart_set_point_count(s_chart, HUB_CLAUDE_DAYS);
    lv_chart_set_div_line_count(s_chart, 0, 0);
    lv_obj_set_style_bg_opa(s_chart, LV_OPA_TRANSP, 0);
    lv_obj_set_style_border_width(s_chart, 0, 0);
    lv_obj_set_style_pad_all(s_chart, 0, 0);
    lv_obj_set_style_pad_column(s_chart, 14, 0);
    lv_obj_set_style_radius(s_chart, 6, LV_PART_ITEMS);
    lv_obj_set_style_bg_grad_color(s_chart, lv_color_lighten(lv_color_hex(ui_agent_color()), 110), LV_PART_ITEMS);
    lv_obj_set_style_bg_grad_dir(s_chart, LV_GRAD_DIR_VER, LV_PART_ITEMS);
    s_ser = lv_chart_add_series(s_chart, lv_color_hex(ui_agent_color()), LV_CHART_AXIS_PRIMARY_Y);
    for (int i = 0; i < HUB_CLAUDE_DAYS; i++) {
        s_day_lbl[i] = ui_label(hist, g_font_14, COL_MUTED, "");
        lv_obj_set_width(s_day_lbl[i], CHART_W / HUB_CLAUDE_DAYS);
        lv_obj_set_style_text_align(s_day_lbl[i], LV_TEXT_ALIGN_CENTER, 0);
        lv_obj_set_pos(s_day_lbl[i], i * CHART_W / HUB_CLAUDE_DAYS, 24 + HIST_CHART_H + 6);
    }

    const int mx = CHART_W + 28, mw = CONTENT_W - 32 - mx;
    lv_obj_t *mt = ui_caption(hist, "MODELS TODAY");
    lv_obj_set_pos(mt, mx, 0);
    lv_obj_update_layout(hist);
    s_models_h = lv_obj_get_content_height(hist);
    s_models_x = mx;
    for (int i = 0; i < HUB_CLAUDE_MODELS; i++) {
        s_model_name[i] = ui_label(hist, g_font_16, COL_TEXT, "");
        s_model_val[i] = ui_label(hist, g_font_14, COL_MUTED, "");
        lv_obj_set_width(s_model_val[i], 80);
        lv_obj_set_style_text_align(s_model_val[i], LV_TEXT_ALIGN_RIGHT, 0);
        s_model_bar[i] = ui_bar(hist, ui_agent_color());
        lv_obj_set_size(s_model_bar[i], mw, 6);
        place_model(i, 1);
    }

    // In the history card's header, where it can't sit on the chart.
    s_offline = ui_label(hist, g_font_14, COL_DIM, "Start the companion app on your PC");
    lv_obj_align(s_offline, LV_ALIGN_TOP_RIGHT, 0, 0);

    voice_create(hist, CONTENT_H - TOP_H - 12);
    claude_refresh();
}

// Claude Code only reports limits from an interactive session, so they can go
// stale. Show when they were measured once they are old.
static void set_asof(lv_obj_t *label, time_t updated)
{
    char buf[32] = "";
    if (ui_limits_stale(updated)) ui_fmt_asof(buf, sizeof(buf), updated);
    lv_label_set_text(label, buf);
}

static void refresh_limits(void)
{
    const hub_claude_t *c = &g_claude;
    char buf[48], tok[16];

    if (!c->has_5h && c->has_7d && strcmp(c->provider, "codex") == 0) {
        // Some Codex plans only have a weekly limit.
        show_bar(&s_5h, false);
        lv_label_set_text(s_5h.big, "--");
        lv_label_set_text(s_5h.sub, "This plan has no 5-hour limit");
        lv_label_set_text(s_5h.reset, "");
    } else if (c->has_5h) {
        set_limit(&s_5h, c->pct_5h);
        set_asof(s_5h.sub, c->limits_updated);
        ui_fmt_countdown(buf, sizeof(buf), c->reset_5h);
        lv_label_set_text(s_5h.reset, buf);
    } else if (c->has_7d && !ui_limits_stale(c->limits_updated)) {
        // The 5-hour window expired; a new one starts at the next prompt. Only
        // said from a recent reading: an old one can't know about prompts since.
        set_limit(&s_5h, 0);
        lv_label_set_text(s_5h.sub, "");
        lv_label_set_text(s_5h.reset, "Starts with next prompt");
    } else {
        // No plan data: show the local estimate of the current window.
        show_bar(&s_5h, false);
        if (c->block_active) {
            ui_fmt_tokens(tok, sizeof(tok), c->block_tokens);
            lv_label_set_text(s_5h.big, tok);
            snprintf(buf, sizeof(buf), "tokens, %d messages (estimate)", c->block_msgs);
            lv_label_set_text(s_5h.sub, buf);
            ui_fmt_countdown(buf, sizeof(buf), c->block_reset);
            lv_label_set_text(s_5h.reset, buf);
        } else {
            lv_label_set_text(s_5h.big, c->valid ? "Idle" : "--");
            lv_label_set_text(s_5h.sub, c->valid ? "No active window" : "");
            lv_label_set_text(s_5h.reset, "");
        }
    }

    if (c->has_7d) {
        set_limit(&s_7d, c->pct_7d);
        set_asof(s_7d.sub, c->limits_updated);
        ui_fmt_countdown(buf, sizeof(buf), c->reset_7d);
        lv_label_set_text(s_7d.reset, buf);
    } else {
        show_bar(&s_7d, false);
        lv_label_set_text(s_7d.big, "--");
        snprintf(buf, sizeof(buf), "Appears after a %s reply", ui_agent_name());
        lv_label_set_text(s_7d.reset, c->valid ? "No limit data yet" : "");
        lv_label_set_text(s_7d.sub, c->valid ? buf : "");
    }
    place_limit(&s_5h);
    place_limit(&s_7d);
}

void claude_refresh(void)
{
    const hub_claude_t *c = &g_claude;
    // Brand colour of the current agent (it can switch at runtime).
    uint32_t col = ui_agent_color();
    lv_chart_set_series_color(s_chart, s_ser, lv_color_hex(col));
    lv_obj_set_style_bg_grad_color(s_chart, lv_color_lighten(lv_color_hex(col), 110), LV_PART_ITEMS);
    for (int i = 0; i < HUB_CLAUDE_MODELS; i++) ui_bar_set_color(s_model_bar[i], col);
    // Offline, the note takes the header's right side in place of the peak.
    if (g_pc_online) {
        lv_obj_add_flag(s_offline, LV_OBJ_FLAG_HIDDEN);
        lv_obj_remove_flag(s_peak, LV_OBJ_FLAG_HIDDEN);
    } else {
        lv_obj_remove_flag(s_offline, LV_OBJ_FLAG_HIDDEN);
        lv_obj_add_flag(s_peak, LV_OBJ_FLAG_HIDDEN);
    }
    voice_ui_refresh();   // the mic button shows only while the PC is there
    refresh_limits();

    char buf[32];
    double vals[4] = {c->today_tokens, c->today_output, c->today_msgs, c->last_hour};
    for (int i = 0; i < 4; i++) {
        if (!c->valid) strlcpy(buf, "--", sizeof(buf));
        else if (i == 2) snprintf(buf, sizeof(buf), "%d", c->today_msgs);
        else ui_fmt_tokens(buf, sizeof(buf), vals[i]);
        lv_label_set_text(s_today_val[i], buf);
    }

    double peak = 1;
    for (int i = 0; i < HUB_CLAUDE_DAYS; i++) if (c->days[i] > peak) peak = c->days[i];
    // Chart values are in thousandths of the peak so they fit int32.
    lv_chart_set_range(s_chart, LV_CHART_AXIS_PRIMARY_Y, 0, 1000);
    time_t now = time(NULL);
    for (int i = 0; i < HUB_CLAUDE_DAYS; i++) {
        lv_chart_set_value_by_id(s_chart, s_ser, i, (int32_t)(1000 * c->days[i] / peak));
        time_t d = now - (time_t)(HUB_CLAUDE_DAYS - 1 - i) * 86400;
        struct tm tm;
        localtime_r(&d, &tm);
        if (i == HUB_CLAUDE_DAYS - 1) strlcpy(buf, "Today", sizeof(buf));
        else strftime(buf, sizeof(buf), "%a", &tm);
        lv_label_set_text(s_day_lbl[i], buf);
    }
    lv_chart_refresh(s_chart);
    if (c->valid) {
        char tok[16];
        ui_fmt_tokens(tok, sizeof(tok), peak);
        snprintf(buf, sizeof(buf), "peak %s tokens", tok);
        lv_label_set_text(s_peak, buf);
    }

    double top = c->model_count ? c->model_tokens[0] : 1;
    for (int i = 0; i < HUB_CLAUDE_MODELS; i++) {
        bool on = i < c->model_count;
        place_model(i, c->model_count);
        if (on) {
            lv_obj_remove_flag(s_model_name[i], LV_OBJ_FLAG_HIDDEN);
            lv_obj_remove_flag(s_model_val[i], LV_OBJ_FLAG_HIDDEN);
            lv_obj_remove_flag(s_model_bar[i], LV_OBJ_FLAG_HIDDEN);
            lv_label_set_text(s_model_name[i], c->model_name[i]);
            ui_fmt_tokens(buf, sizeof(buf), c->model_tokens[i]);
            lv_label_set_text(s_model_val[i], buf);
            lv_bar_set_value(s_model_bar[i], top > 0 ? (int)(100 * c->model_tokens[i] / top) : 0, LV_ANIM_OFF);
        } else {
            lv_obj_add_flag(s_model_name[i], LV_OBJ_FLAG_HIDDEN);
            lv_obj_add_flag(s_model_val[i], LV_OBJ_FLAG_HIDDEN);
            lv_obj_add_flag(s_model_bar[i], LV_OBJ_FLAG_HIDDEN);
        }
    }
}

void claude_tick(void)
{
    // Countdowns move every second; everything else waits for the companion.
    if (g_claude.valid) refresh_limits();
}
