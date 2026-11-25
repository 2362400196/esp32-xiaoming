#pragma once

#include "lua.h"

#ifdef __cplusplus
extern "C" {
#endif

/** Lua keys 模块：游戏模式下的 A/B 按键读取
 *   local keys = require("keys")
 *   keys.poll()  -> "a" | "b" | nil   读取一次按下事件（边沿触发）
 *   keys.game()  -> boolean           当前是否处于游戏模式（长按 BOOT 退出后变 false）
 */
int luaopen_keys(lua_State *L);

#ifdef __cplusplus
}
#endif
