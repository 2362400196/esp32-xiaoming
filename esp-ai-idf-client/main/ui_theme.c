/**
 * ui_theme.c - 系统配色主题实现
 */
#include "ui_theme.h"

#include "esp_log.h"
#include "nvs.h"

static const char *TAG = "ui_theme";

#define THEME_NVS_NAMESPACE "ui_cfg"
/* UI 3.0 换了默认主题：用 theme2 这个新 key，老设备上的 theme=0（深墨绿）
   不会被沿用，首次开机直接落到晨光浅色；用户手动切过的值仍然持久化。 */
#define THEME_NVS_KEY       "theme2"

static const ui_palette_t s_palettes[UI_THEME_COUNT] = {
    /* 深空薄荷：深墨绿底 + 薄荷青强调（UI 2.0 默认） */
    {
        .bg          = 0x07100F,
        .card        = 0x121C21,
        .card_sel    = 0x0F2B28,
        .border      = 0x1E2C31,
        .text        = 0xE3EDEF,
        .text_strong = 0xFFFFFF,
        .dim         = 0x8A9C99,
        .accent      = 0x5EEAD4,
        .on_accent   = 0x06231F,
        .accent_bg   = 0x10312E,
        .danger      = 0xFF6B6B,
        .on_danger   = 0xFFFFFF,
        .success     = 0x45D09E,
        .warn        = 0xF5C16C,
        .track       = 0x1A272E,
        .overlay     = 0x04090A,
    },
    /* 象牙薄荷：暖白底 + 深青强调，靠浅底和细描边分层 */
    {
        .bg          = 0xF7F6F0,
        .card        = 0xFFFFFF,
        .card_sel    = 0xE9F7F3,
        .border      = 0xE8EDE9,
        .text        = 0x22302C,
        .text_strong = 0x101815,
        .dim         = 0x7E8F8A,
        .accent      = 0x10A394,
        .on_accent   = 0xFFFFFF,
        .accent_bg   = 0xE4F5F1,
        .danger      = 0xD9534F,
        .on_danger   = 0xFFFFFF,
        .success     = 0x13996B,
        .warn        = 0xC07C09,
        .track       = 0xE7EFEB,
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
    /* 晨光浅色（UI 3.0 默认）：乳白底 + 靛蓝强调。
       底不能贴纯白——240 屏上 #FBFCFE 和图标白卡 #FFFFFF 差不到 2%，
       整屏看就是"白白的一片"，图标浮不起来。底面走到乳白（暖调、比白低 8%），
       卡片/图标托盘保持纯白，靠这层明度差 + 1px 暖灰描边分层。 */
    {
        .bg          = 0xF0EBE2,
        .card        = 0xFFFFFF,
        .card_sel    = 0xEDF3FF,
        .border      = 0xE1DAD0,
        .text        = 0x2A3541,
        .text_strong = 0x151A21,
        .dim         = 0x5F6874,
        .accent      = 0x2F6BFF,
        .on_accent   = 0xFFFFFF,
        .accent_bg   = 0xEAF1FF,
        .danger      = 0xE5484D,
        .on_danger   = 0xFFFFFF,
        .success     = 0x18A06A,
        .warn        = 0xD9820B,
        .track       = 0xE5DED3,
        .overlay     = 0x1B2A3D,
    },
};

static const char *const s_names[UI_THEME_COUNT] = {
    "深色薄荷青",
    "米白浅色",
    "纯黑极简",
    "晨光浅色",
};

static const char *const s_descs[UI_THEME_COUNT] = {
    "冷调深底 · 薄荷青强调",
    "暖纸浅底 · 深青强调",
    "纯黑底 · 白色强调",
    "冷白底 · 靛蓝强调",
};

static ui_theme_id_t s_current = UI_THEME_DAYLIGHT;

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
