/**
 * ui_kit.h - 全局界面基础件（统一版式网格 / 字号层级 / 主题色）
 *
 * 设计约束（240x240，8px 基准网格）：
 *   - 左右安全边距 12px，内容宽 216px
 *   - 头部高 44px：22px 主标题在左，16px 说明在右，y=43 处 1px 分隔线
 *   - 内容区从 y=52 开始
 *   - 列表行高 46px、行距 6px（步进 52），一屏 3 行
 *   - 页脚提示 y=214（16px，底边不裁切）
 * 所有颜色取自 ui_theme_palette()，三套主题（深色 / 米白 / 纯黑）各自成立。
 */
#pragma once

#include <stdbool.h>
#include <stdint.h>

#include "lvgl.h"

#ifdef __cplusplus
extern "C" {
#endif

#define UIK_W            240
#define UIK_H            240
#define UIK_MARGIN       12
#define UIK_CONTENT_W    216
#define UIK_HEADER_H     44
#define UIK_DIV_Y        43
#define UIK_BODY_Y       52
#define UIK_ROW_H        46
#define UIK_ROW_GAP      6
#define UIK_ROW_STEP     (UIK_ROW_H + UIK_ROW_GAP)
#define UIK_LIST_ROWS    3
#define UIK_FOOTER_Y     214

#define UIK_WIFI_W       20
#define UIK_WIFI_H       16

extern const lv_font_t font_puhui_16_4;
extern const lv_font_t font_puhui_22_4;

/** 全屏页面根容器（底色 = 主题 bg） */
lv_obj_t *uik_screen(lv_obj_t *parent);

/** 页面头部：主标题 + 右侧说明（可为 NULL），带底部细线 */
lv_obj_t *uik_header(lv_obj_t *parent, const char *title, const char *caption);

/** 页脚操作提示（居中，dim 色） */
lv_obj_t *uik_footer(lv_obj_t *parent, const char *text);

/** 统一文本标签：w<=0 时不设宽度；align 传 LV_TEXT_ALIGN_LEFT 等 */
lv_obj_t *uik_label(lv_obj_t *parent, const char *text, uint32_t color,
                    const lv_font_t *font, int x, int y, int w, int align);

/**
 * 右侧滚动位置指示（2px 竖轨道 + 强调色滑块）
 * @param total   总条目数
 * @param visible 一屏可见条目数
 * @param first   当前第一个可见条目下标
 */
void uik_scroll_hint(lv_obj_t *parent, int total, int visible, int first);

/* ==================== 顶部状态集群（服务灯 / WiFi / 电量） ==================== */
typedef struct {
    lv_obj_t *root;
    lv_obj_t *dot;        /* 服务连接灯：success=已连接 danger=未连接 */
    lv_obj_t *wifi;       /* WiFi 信号 canvas */
    lv_obj_t *bat_body;
    lv_obj_t *bat_tip;
    lv_obj_t *bat_fill;
    lv_obj_t *bat_label;
    lv_obj_t *offline;    /* 「离线」提示（重连已停止） */
    uint8_t   wifi_buf[UIK_WIFI_W * UIK_WIFI_H * 2];
    int       last_strength;
    int       last_pct;
    int       last_flags;
} uik_status_t;

/** 在页面头部右侧创建状态集群（y 相对 parent） */
void uik_status_create(uik_status_t *st, lv_obj_t *parent);

/**
 * 刷新状态（内部做变化检测，可每 500ms 调用一次）
 * @param wifi_strength 0~3
 * @param srv_online    后端连接状态
 * @param bat_pct       电量 0~100，<0 表示未知
 * @param charging      充电中
 * @param offline       自动重连已停止
 */
void uik_status_update(uik_status_t *st, int wifi_strength, bool srv_online,
                       int bat_pct, bool charging, bool offline);

/** 重置状态集群指针（容器被删除后调用） */
void uik_status_reset(uik_status_t *st);

/* ==================== 列表行 ==================== */
typedef enum {
    UIK_ROW_PLAIN = 0,
    UIK_ROW_ACTION,   /* 右侧显示 > */
    UIK_ROW_DANGER,   /* 危险操作（红色） */
    UIK_ROW_BACK,     /* "返回"行：左侧同样有字标底板，但里面画的是 ‹ 箭头 */
} uik_row_style_t;

/**
 * 列表行：左侧字标底板（mono 为单字，可为 NULL）+ 主文本 + 右侧值 + 选中高亮。
 * 行内直属子对象顺序固定：0 焦点条 / 1 底板（字标是其子对象 0）/ 2 主文本 / 3 右值 / 4 箭头。
 *
 * UIK_ROW_BACK：底板里画 ‹ 箭头而不是文字。之前"返回"行没有左侧底板，
 * 文本起点比其他行靠左 34px，各页面看起来"不是一个风格"，统一成一个样式。
 */
lv_obj_t *uik_row(lv_obj_t *parent, int x, int y, int w, int h,
                  const char *mono, const char *title, const char *value,
                  uik_row_style_t style, bool selected);

/** 更新已有行（文本 / 选中态 / 危险态） */
void uik_row_set(lv_obj_t *row, const char *title, const char *value,
                 bool selected, bool danger);

/**
 * 主文本超长时左右循环滚动（WiFi 名 / 设备名这类不可截断的字符串）。
 * 只对当前选中行开启：一屏同时滚多个标签会把 30ms/帧 的 SPI 带宽吃满。
 * enable=false 时恢复省略号截断。
 */
void uik_row_title_marquee(lv_obj_t *row, bool enable);

/* ==================== 卡片 / 胶囊 / 头像 ==================== */
lv_obj_t *uik_card(lv_obj_t *parent, int x, int y, int w, int h,
                   uint32_t border_color, int radius);

lv_obj_t *uik_pill(lv_obj_t *parent, int x, int y, int w, int h,
                   const char *text, bool selected, bool danger);
void uik_pill_set(lv_obj_t *pill, const char *text, bool selected, bool danger);

lv_obj_t *uik_avatar(lv_obj_t *parent, int x, int y, int size,
                     const char *text, bool selected);

/* ==================== 弹窗 ==================== */
/** 遮罩 + 居中卡片；返回遮罩对象（置顶/删除用），card_out 回传卡片 */
lv_obj_t *uik_modal(lv_obj_t *parent, int w, int h, uint32_t border_color,
                    lv_obj_t **card_out);

#ifdef __cplusplus
}
#endif
