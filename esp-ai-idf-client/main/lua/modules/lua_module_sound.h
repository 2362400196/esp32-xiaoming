/**
 * lua_module_sound.h
 * Lua sound 模块 — 游戏音效（本地合成短音，不需要联网）
 *
 * Lua 用法:
 *   local sound = require("sound")
 *   sound.play("score")     -- 预设：score/key/jump/hit/miss/over/start/level
 *   sound.beep(880, 50)     -- 自定义：频率 Hz、时长 ms
 */
#ifndef LUA_MODULE_SOUND_H
#define LUA_MODULE_SOUND_H

#include "lua.h"

int luaopen_sound(lua_State *L);

#endif
