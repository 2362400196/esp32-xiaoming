/**
 * lua_module_json.h
 * Lua JSON 模块 — encode/decode
 */
#ifndef LUA_MODULE_JSON_H
#define LUA_MODULE_JSON_H

#include "esp_err.h"
#include "lua.h"
#include "cJSON.h"

#ifdef __cplusplus
extern "C" {
#endif

int luaopen_json(lua_State *L);

/**
 * 把栈上 index 处的 Lua 值递归转成 cJSON（table 自动识别数组/对象，
 * 数字键转字符串键）。返回的 cJSON 归调用方持有（cJSON_Delete 释放）。
 * 供其他模块（如 ai.call 组装 params）复用。
 */
cJSON *lua_json_to_cjson(lua_State *L, int index);

#ifdef __cplusplus
}
#endif

#endif // LUA_MODULE_JSON_H
