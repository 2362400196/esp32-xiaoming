#pragma once

#include <stdbool.h>

#ifdef __cplusplus
extern "C" {
#endif

/**
 * 游戏模式：
 *   - 进入：A/B 键停止调节音量，改为游戏按键；自动运行游戏菜单
 *     （优先 SD 卡 /sdcard/games，无卡时回退内置存储 /spiffs/games）
 *   - 退出：中断正在运行的 Lua 脚本并恢复 A/B 键音量功能
 * 触发方式：长按 BOOT 键（约 1.2 秒）或服务端 game_mode 指令。
 */
bool game_mode_active(void);
void game_mode_enter(void);
/**
 * 进入应用商店：跑 store.lua（浏览商店目录、下载/卸载游戏）。
 * 和游戏菜单共用「游戏模式」的按键与 UI 挂起机制，退出方式同样是长按 BOOT。
 */
void game_mode_enter_store(void);
/** 进入游戏模式并直接运行指定 Lua 文件（服务端指定玩某个游戏时用） */
void game_mode_enter_file(const char *path);
void game_mode_exit(void);
void game_mode_toggle(void);

/**
 * 启动后台游戏同步任务：开机联网后（且表情下载会话结束后），若 SD 卡
 * 没有游戏，从服务器把游戏脚本下载到内置 SPIFFS 存储（无 SD 卡板型用）
 */
void game_sync_start(void);

#ifdef __cplusplus
}
#endif
