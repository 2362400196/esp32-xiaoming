/**
 * lua_module_music.h
 * Lua music 模块 — 网络音乐播放（设备本地 HTTP 拉流 MP3）
 */
#ifndef LUA_MODULE_MUSIC_H
#define LUA_MODULE_MUSIC_H

#include "lua.h"

#ifdef __cplusplus
extern "C" {
#endif

int luaopen_music(lua_State *L);

/* 强制停止音乐播放（仅音频层，不碰 LVGL，低栈任务可安全调用）。
 * 脚本中断兜底用；播放任务退出时自行清理 UI。 */
void lua_module_music_force_stop(void);

#ifdef __cplusplus
}
#endif

#endif // LUA_MODULE_MUSIC_H
