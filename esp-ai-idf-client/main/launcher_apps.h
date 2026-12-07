/**
 * launcher_apps.h - 桌面动态应用入口（存储根注册表驱动）
 *
 * 内置入口（AI/游戏/商店/日历/电子书/好友/设置/天气）是编译期写死的枚举；
 * 用户让 AI 现做的应用没有枚举可用，改由本模块从
 * <存储根>/apps/registry.json 读取，桌面上追加在这些内置格之后。
 *
 * 存储根：有 SD 卡用 /sdcard，没卡用内置 SPIFFS 的 /spiffs（很多板子没有卡槽）。
 * 读注册表时优先当前根，找不到再退回另一个位置。
 *
 * 注册表格式（服务端 app_factory 插件写入）：
 * {
 *   "version": 1,
 *   "apps": [
 *     {"id": "ledger", "name": "记账本",
 *      "icon": "/apps/ledger/icon.bin",
 *      "script": "/apps/ledger/main.lua"}
 *   ]
 * }
 *
 * icon/script 一律写"存储根相对路径"（以 /apps 开头）。加载时按当前根重拼成
 * /sdcard/apps/... 或 /spiffs/apps/...；带旧根的绝对路径（/sdcard/... 或
 * /spiffs/...）也能正确识别，换卡/拔卡后旧注册表不用重写。
 *
 * icon 为 56x56 RGB565A8 裸图（与内置桌面图标同一格式），文件缺失或
 * 尺寸不符时桌面上退化成"名字首字"占位，不影响点击进入。
 */
#pragma once

#include <stdbool.h>
#include <stdint.h>

#ifdef __cplusplus
extern "C" {
#endif

/** 桌面最多容纳的动态应用数（内置 8 格 + 9 格 = 17，2 页装得下） */
#define LAUNCHER_MAX_APPS 9

/** 单个动态应用的描述（静态存储，指针在下次 reload 前有效） */
typedef struct {
    char id[32];
    char name[40];      /* UTF-8，桌面显示截断到 4 个字 */
    char icon[80];      /* 图标 bin 的完整路径，空串表示没有 */
    char script[80];    /* 入口 Lua 脚本的完整路径 */

    /* 图标像素在 reload 时一次读进 PSRAM（56x56 RGB565A8 = 9408 字节）。
       桌面建格时只拷内存，绝不在 launcher 任务里 fopen —— 那个任务的栈在
       PSRAM，读 SD 会触发 flash cache 断言重启。NULL 表示没有图标。 */
    uint8_t *icon_px;
    int icon_w;
    int icon_h;
} launcher_app_t;

/**
 * 重新读取注册表。桌面每次打开前调用，装完应用无需重启。
 * 读不到文件/JSON 非法时清空列表（桌面退回纯内置 8 格）。
 */
void launcher_apps_reload(void);

/** 当前可用的动态应用数量（0..LAUNCHER_MAX_APPS） */
int launcher_apps_count(void);

/** 取第 i 个动态应用，越界返回 NULL */
const launcher_app_t *launcher_apps_at(int i);

/** 桌面总格数 = 内置 LAUNCHER_CHOICE_COUNT + 动态应用数 */
int launcher_apps_total_cells(void);

#ifdef __cplusplus
}
#endif
