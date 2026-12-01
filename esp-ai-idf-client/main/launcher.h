/**
 * launcher.h - 开机选择菜单（AI 聊天 / 游戏）
 *
 * 开机初始化完成后阻塞显示选择菜单：A/B 左右切换，BOOT 短按确认，
 * 12 秒无操作默认进入 AI 聊天。
 */
#pragma once

#include <stdbool.h>

#ifdef __cplusplus
extern "C" {
#endif

/** 选择结果 */
#define LAUNCHER_CHOICE_AI       0
#define LAUNCHER_CHOICE_GAMES    1
#define LAUNCHER_CHOICE_STORE    2   /* 应用商店：浏览/下载/卸载游戏 */
#define LAUNCHER_CHOICE_EBOOK    3
#define LAUNCHER_CHOICE_INTERCOM 4
#define LAUNCHER_CHOICE_SETTINGS 5
#define LAUNCHER_CHOICE_WEATHER  6   /* 天气应用（服务端 /sdk/weather） */

/** 电子书应用入口（SD 卡） */
#define LAUNCHER_EBOOK_PATH "/sdcard/ebook/books.lua"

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

#ifdef __cplusplus
}
#endif
