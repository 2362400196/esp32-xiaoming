/**
 * launcher.h - 开机选择菜单（AI 聊天 / 游戏）
 *
 * 开机初始化完成后阻塞显示选择菜单：A/B 左右切换，BOOT 短按确认，
 * 12 秒无操作默认进入 AI 聊天。
 */
#pragma once

#include <stdbool.h>

/* 本头文件可能被其它头文件之前的源文件首先包含，此时 sdkconfig.h 还没进来，
   CONFIG_FEATURE_* 会看不到，枚举分支就会判错，因此这里显式包含。 */
#include "sdkconfig.h"

#ifdef __cplusplus
extern "C" {
#endif

/** 选择结果
 *
 * 条目顺序与 eeui_port.cpp 的图标数组一一对应。可选功能关闭时（menuconfig
 * 里的 CONFIG_FEATURE_INTERCOM），对应条目从枚举里消失，后续条目索引自动前移，
 * 调用方只使用枚举名。游戏/商店/电子书入口固定编译（本体是商店安装的应用）。
 */
enum {
    LAUNCHER_CHOICE_AI = 0,
    LAUNCHER_CHOICE_GAMES,      /* 游戏菜单 */
    LAUNCHER_CHOICE_STORE,      /* 应用商店：浏览/下载/卸载游戏 */
    LAUNCHER_CHOICE_CALENDAR,   /* 日历（商店「软件」类，装好后桌面直达） */
    LAUNCHER_CHOICE_EBOOK,
#ifdef CONFIG_FEATURE_INTERCOM
    LAUNCHER_CHOICE_INTERCOM,
#endif
    LAUNCHER_CHOICE_SETTINGS,
    LAUNCHER_CHOICE_WEATHER,    /* 天气应用（服务端 /sdk/weather） */

    LAUNCHER_CHOICE_COUNT
};

/** 电子书应用入口（SD 卡） */
#define LAUNCHER_EBOOK_PATH "/sdcard/ebook/books.lua"

/** 日历脚本位置：商店「软件」类安装到游戏同目录，SD 卡优先、内置存储兜底 */
#define LAUNCHER_CALENDAR_SD     "/sdcard/games/calendar.lua"
#define LAUNCHER_CALENDAR_SPIFFS "/spiffs/games/calendar.lua"

/** 菜单是否正在显示（wakeup 用它屏蔽 BOOT 唤醒/长按切换） */
bool launcher_is_active(void);

/**
 * 运行开机菜单（阻塞，直到用户选择或超时）
 * @return LAUNCHER_CHOICE_AI / LAUNCHER_CHOICE_GAMES
 * 无图形屏、无按键的板型直接返回 AI
 */
int launcher_run(void);

/**
 * 异步打开功能选择菜单（AI 模式下长按 BOOT 调用）
 * 选「游戏」会进入游戏菜单；选「AI 聊天」或超时只关闭菜单
 */
void launcher_open_async(void);

/** 语音唤醒命中：关闭前台菜单，交给 AI 会话（会话结束后自动回菜单） */
void launcher_dismiss_for_wake(void);

/**
 * 唤醒/服务端会话开始时判断是否需要保留当前页面：
 * 功能菜单 / 游戏 / 电子书在前台时返回 true，调用方不切页，
 * 会话在后台进行（画面不动，只出声音）。
 */
bool launcher_keep_foreground(void);

/** 会话结束：若菜单是被唤醒打断的，重新打开菜单 */
void launcher_resume_after_session(void);

/**
 * 重读应用注册表并按需重建桌面（服务端 refresh_launcher 指令调用）。
 * AI 装完/卸载完应用后立刻同步桌面，用户不用再自己按键刷一下。
 * 内部派发到内部 RAM 栈的任务里执行，可从任意任务调用。
 */
void launcher_apps_refresh_async(void);

#ifdef __cplusplus
}
#endif
