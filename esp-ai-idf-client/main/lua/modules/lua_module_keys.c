/**
 * lua_module_keys.c
 * Lua keys 模块 — 游戏模式下的 A/B 按键读取
 *
 * 与 battery/keys.c 联动：进入游戏模式后，A/B 键不再调节音量，
 * 而是产生按键事件，由本模块提供给 Lua 游戏脚本轮询读取。
 *
 * Lua 用法:
 *   local keys = require("keys")
 *   while keys.game() do
 *       local k = keys.poll()
 *       if k == "a" then ... elseif k == "b" then ... end
 *       delay.delay_ms(30)
 *   end
 */
#include "lua_module_keys.h"

#include "keys.h"
#include "game_mode.h"
#include "lauxlib.h"

static int l_keys_poll(lua_State *L)
{
    char ev = keys_poll_event();
    if (ev == 0) {
        lua_pushnil(L);
    } else {
        char buf[2] = {ev, '\0'};
        lua_pushstring(L, buf);
    }
    return 1;
}

static int l_keys_flush(lua_State *L)
{
    keys_flush_events();
    return 0;
}

static int l_keys_suppressed(lua_State *L)
{
    lua_pushboolean(L, keys_input_suppressed());
    return 1;
}

static int l_keys_game(lua_State *L)
{
    /* 必须同时满足"按键处于游戏模式"和"游戏真的还在运行"。
       只看按键模式会漏掉一个致命时序：长按 BOOT 退出游戏时 game_mode_exit()
       先把按键模式关掉，但脚本要等到下一次 poll 才会看到；如果这期间用户
       回到了功能菜单，菜单为了收 A/B 键又会 keys_set_game_mode(true)——
       脚本的 keys.game() 于是重新变成 true，它以为还在游戏里，继续渲染，
       结果就是"回到桌面再开 AI 聊天，画面又跳回游戏"，只有重启才停得下来。
       game_mode_active() 是退出时立刻清掉的，用它兜底就不会被重新点亮。 */
    lua_pushboolean(L, keys_game_mode_active() && game_mode_active());
    return 1;
}

static int l_keys_down(lua_State *L)
{
    lua_pushboolean(L, keys_a_down());
    return 1;
}

static int l_keys_down_b(lua_State *L)
{
    lua_pushboolean(L, keys_b_down());
    return 1;
}

static int l_keys_set_in_game(lua_State *L)
{
    keys_set_in_game(lua_toboolean(L, 1) != 0);
    return 0;
}

int luaopen_keys(lua_State *L)
{
    lua_newtable(L);
    lua_pushcfunction(L, l_keys_poll);
    lua_setfield(L, -2, "poll");
    lua_pushcfunction(L, l_keys_flush);
    lua_setfield(L, -2, "flush");
    lua_pushcfunction(L, l_keys_suppressed);
    lua_setfield(L, -2, "suppressed");
    lua_pushcfunction(L, l_keys_game);
    lua_setfield(L, -2, "game");
    lua_pushcfunction(L, l_keys_down);
    lua_setfield(L, -2, "down");
    lua_pushcfunction(L, l_keys_down_b);
    lua_setfield(L, -2, "down_b");
    lua_pushcfunction(L, l_keys_set_in_game);
    lua_setfield(L, -2, "set_in_game");
    return 1;
}
