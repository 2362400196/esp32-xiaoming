/**
 * lua_module_ai.h
 * Lua ai 模块 — 通过 WS 指令桥调用服务端 AI 能力（TTS 播报 / LLM 补全）
 */
#ifndef LUA_MODULE_AI_H
#define LUA_MODULE_AI_H

#include "lua.h"
#include "cJSON.h"

#ifdef __cplusplus
extern "C" {
#endif

/** 注册进 Lua 运行时的模块入口（require("ai")） */
int luaopen_ai(lua_State *L);

/** 服务端 lua_ai_response 指令回调（由 commands 注册表分发） */
void lua_ai_on_response(cJSON *json);

#ifdef __cplusplus
}
#endif

#endif // LUA_MODULE_AI_H
