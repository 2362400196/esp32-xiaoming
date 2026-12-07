/**
 * ui_theme.h - 系统配色主题（设置页可切换，NVS 持久化）
 *
 * 四套主题：晨光浅色（默认）/ 深色薄荷青 / 米白浅色 / 纯黑极简。
 * 所有页面通过 ui_theme_palette() 取色，切换后重新渲染即可生效。
 *
 * 调色板按"语义"划分，页面不允许再出现写死的色值：
 *   bg/card/card_sel/border   页面与容器层级
 *   text/text_strong/dim      文本层级
 *   accent/on_accent/accent_bg  强调色、强调色上的文字、柔和强调底
 *   danger/on_danger/success/warn  语义状态色
 *   track                     进度/开关等未填充轨道
 *   overlay                   弹窗遮罩
 */
#pragma once

#include <stdint.h>

#ifdef __cplusplus
extern "C" {
#endif

typedef struct {
    uint32_t bg;          /* 页面底色 */
    uint32_t card;        /* 卡片/行底色 */
    uint32_t card_sel;    /* 选中项底色 */
    uint32_t border;      /* 卡片描边 */
    uint32_t text;        /* 主文本 */
    uint32_t text_strong; /* 高亮文本（标题/选中项） */
    uint32_t dim;         /* 次要文本 */
    uint32_t accent;      /* 强调色 */
    uint32_t on_accent;   /* 强调色上的文本色 */
    uint32_t accent_bg;   /* 柔和强调底（字标底板/浅色块） */
    uint32_t danger;      /* 危险/警示 */
    uint32_t on_danger;   /* 危险色上的文本色 */
    uint32_t success;     /* 在线/成功 */
    uint32_t warn;        /* 充电/提醒（暖黄） */
    uint32_t track;       /* 进度轨道（未填充部分） */
    uint32_t overlay;     /* 弹窗遮罩底色 */
} ui_palette_t;

typedef enum {
    UI_THEME_DARK_MINT = 0, /* 深色薄荷青 */
    UI_THEME_LIGHT     = 1, /* 米白浅色 */
    UI_THEME_BLACK     = 2, /* 纯黑极简 */
    UI_THEME_DAYLIGHT  = 3, /* 晨光浅色（UI 3.0 默认）：冷白底 + 靛蓝强调 */
    UI_THEME_COUNT
} ui_theme_id_t;

/** 从 NVS 读取上次选择的主题（须在 nvs_flash_init 之后调用） */
void ui_theme_init(void);

ui_theme_id_t ui_theme_current(void);
const ui_palette_t *ui_theme_palette(void);

/** 取指定主题的调色板（设置页主题预览用，不改当前主题） */
const ui_palette_t *ui_theme_palette_of(ui_theme_id_t id);

/** 切换主题并写入 NVS（立即生效于下一次渲染） */
void ui_theme_set(ui_theme_id_t id);

/** 主题显示名（设置页列表用） */
const char *ui_theme_name(ui_theme_id_t id);

/** 主题一句副标（设置页预览卡用） */
const char *ui_theme_desc(ui_theme_id_t id);

#ifdef __cplusplus
}
#endif
