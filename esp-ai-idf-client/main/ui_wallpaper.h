/**
 * ui_wallpaper.h - 系统壁纸（渐变预设 + 服务端下发的图片壁纸）
 *
 * 两种壁纸共用一套接口，设置页把它们拼成一个列表：
 *   [0 .. preset_count-1]  内置渐变预设（含"跟随主题"）
 *   [preset_count .. ]     服务端壁纸（/wallpaper 页面上传，设备联网后拉取）
 *   最后一项               返回（设置页自己追加）
 *
 * 图片壁纸的做法：服务端按设备屏幕尺寸裁剪并转成 RGB565 裸像素下发，设备端
 * 直接塞进 lv_image_dsc_t 当 true_color 图用——不引入 JPEG/PNG 解码器，
 * 也不吃 app 分区。240x240 一张 112KB，走 PSRAM。
 *
 * 显示层级：图片放在 lv_scr_act() 的最底层子对象上，各页面容器把背景设成透明
 * 透出它；列表行/卡片仍用主题色，保证任何图片上文字都看得清。
 */
#pragma once

#include <stdbool.h>
#include <stdint.h>

#include "lvgl.h"

#ifdef __cplusplus
extern "C" {
#endif

#define UI_WALL_IMG_MAX  16

typedef struct {
    const char *name;
    uint32_t top;          /* 渐变起始色（上） */
    uint32_t bottom;       /* 渐变结束色（下） */
    bool follow_theme;     /* true = 用主题 bg（"跟随主题"） */
    bool light;            /* 亮色壁纸：文本色需要按亮底处理 */
} ui_wallpaper_t;

/** 从 NVS 读取上次选择的壁纸（须在 nvs_flash_init 之后调用） */
void ui_wallpaper_init(void);

/* ── 列表（渐变预设 + 服务端图片，合并下标） ── */

int ui_wallpaper_count(void);          /* 合并列表总数 */
int ui_wallpaper_preset_count(void);   /* 前多少项是渐变预设 */
int ui_wallpaper_current(void);        /* 当前选中项在合并列表里的下标 */

const char *ui_wallpaper_name(int idx);
/** 预设项信息；图片项返回 NULL */
const ui_wallpaper_t *ui_wallpaper_of(int idx);
/** 该项是否为服务端图片 */
bool ui_wallpaper_is_image_at(int idx);

/** 按合并下标应用壁纸并写入 NVS（图片项会触发下载/切换） */
void ui_wallpaper_set(int idx);

/** 当前实际生效的是图片壁纸（像素已就绪） */
bool ui_wallpaper_image_active(void);

/**
 * 把壁纸画到对象背景上。图片壁纸生效时改为把对象背景设透明（透出底层图片），
 * 否则画竖向渐变。对象须可写 bg 样式。
 */
void ui_wallpaper_apply(lv_obj_t *obj);

/** 壁纸主色（无渐变/无图时 = 底色）：给只能吃纯色的地方用 */
uint32_t ui_wallpaper_base_color(void);

/** 启动服务端壁纸同步任务（联网后调一次，内部幂等；不阻塞） */
void ui_wallpaper_sync_start(void);

/** 壁纸列表或图片变化的版本号：设置页用它判断是否需要重建当前页 */
int ui_wallpaper_ver(void);

#ifdef __cplusplus
}
#endif
