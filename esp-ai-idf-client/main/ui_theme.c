/**
 * ui_theme.c - 系统配色主题实现
 */
#include "ui_theme.h"

#include "esp_log.h"
#include "nvs.h"

static const char *TAG = "ui_theme";

#define THEME_NVS_NAMESPACE "ui_cfg"
#define THEME_NVS_KEY       "theme"

static const ui_palette_t s_palettes[UI_THEME_COUNT] = {
    /* 深色薄荷青：冷调深底 + 薄荷青强调，状态色统一降饱和 */
    {
        .bg          = 0x0C1418,
        .card        = 0x141E23,
        .card_sel    = 0x11302E,
        .border      = 0x25343A,
        .text        = 0xDCE7E9,
        .text_strong = 0xFFFFFF,
        .dim         = 0x8A9EA3,
        .accent      = 0x4FD1C5,
        .on_accent   = 0x07201E,
        .accent_bg   = 0x12302D,
        .danger      = 0xFF6B6B,
        .on_danger   = 0xFFFFFF,
        .success     = 0x45D09E,
        .warn        = 0xF5C16C,
        .track       = 0x1F2C31,
        .overlay     = 0x050A0C,
    },
    /* 米白浅色：暖纸底 + 深青强调，靠描边和浅底分层 */
    {
        .bg          = 0xF6F3EC,
        .card        = 0xFFFFFF,
        .card_sel    = 0xE3F3EF,
        .border      = 0xE2DCD1,
        .text        = 0x35424A,
        .text_strong = 0x10181D,
        .dim         = 0x7B878D,
        .accent      = 0x17A398,
        .on_accent   = 0xFFFFFF,
        .accent_bg   = 0xE6F4F1,
        .danger      = 0xD9534F,
        .on_danger   = 0xFFFFFF,
        .success     = 0x13996B,
        .warn        = 0xC07C09,
        .track       = 0xEDE7DC,
        .overlay     = 0x6B655C,
    },
    /* 纯黑极简：纯黑底 + 白色强调，只用明度区分层级 */
    {
        .bg          = 0x000000,
        .card        = 0x101010,
        .card_sel    = 0x1E1E1E,
        .border      = 0x2A2A2A,
        .text        = 0xEDEDED,
        .text_strong = 0xFFFFFF,
        .dim         = 0x909090,
        .accent      = 0xF4F4F4,
        .on_accent   = 0x000000,
        .accent_bg   = 0x1B1B1B,
        .danger      = 0xFF5F5F,
        .on_danger   = 0xFFFFFF,
        .success     = 0x3DDC84,
        .warn        = 0xFFC857,
        .track       = 0x222222,
        .overlay     = 0x000000,
    },
};

static const char *const s_names[UI_THEME_COUNT] = {
    "深色薄荷青",
    "米白浅色",
    "纯黑极简",
};

static const char *const s_descs[UI_THEME_COUNT] = {
    "冷调深底 · 薄荷青强调",
    "暖纸浅底 · 深青强调",
    "纯黑底 · 白色强调",
};

static ui_theme_id_t s_current = UI_THEME_DARK_MINT;

void ui_theme_init(void)
{
    nvs_handle_t h;
    uint8_t v = 0;
    if (nvs_open(THEME_NVS_NAMESPACE, NVS_READONLY, &h) == ESP_OK) {
        if (nvs_get_u8(h, THEME_NVS_KEY, &v) == ESP_OK && v < UI_THEME_COUNT) {
            s_current = (ui_theme_id_t)v;
        }
        nvs_close(h);
    }
    ESP_LOGI(TAG, "当前主题: %s (%d)", s_names[s_current], (int)s_current);
}

ui_theme_id_t ui_theme_current(void)
{
    return s_current;
}

const ui_palette_t *ui_theme_palette(void)
{
    return &s_palettes[s_current];
}

const ui_palette_t *ui_theme_palette_of(ui_theme_id_t id)
{
    if (id < 0 || id >= UI_THEME_COUNT) id = UI_THEME_DARK_MINT;
    return &s_palettes[id];
}

void ui_theme_set(ui_theme_id_t id)
{
    if (id < 0 || id >= UI_THEME_COUNT) return;
    s_current = id;

    nvs_handle_t h;
    if (nvs_open(THEME_NVS_NAMESPACE, NVS_READWRITE, &h) == ESP_OK) {
        nvs_set_u8(h, THEME_NVS_KEY, (uint8_t)id);
        nvs_commit(h);
        nvs_close(h);
    }
    ESP_LOGI(TAG, "切换主题: %s (%d)", s_names[id], (int)id);
}

const char *ui_theme_name(ui_theme_id_t id)
{
    if (id < 0 || id >= UI_THEME_COUNT) return "未知";
    return s_names[id];
}

const char *ui_theme_desc(ui_theme_id_t id)
{
    if (id < 0 || id >= UI_THEME_COUNT) return "";
    return s_descs[id];
}
