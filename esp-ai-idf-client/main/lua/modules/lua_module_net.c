/*
 * SPDX-FileCopyrightText: 2026 Espressif Systems (Shanghai) CO LTD
 *
 * SPDX-License-Identifier: Apache-2.0
 */
/**
 * lua_module_net.c - Lua 网络模块（HTTP 下载客户端）
 *
 * 应用商店（store.lua）用：
 *   - 拉商店清单 / 判断服务器是否可达      → net.get(url)
 *   - 把游戏脚本、封面下载进设备存储        → net.save(url, path)
 *
 * 实现复用 gif_downloader 的通用 HTTP GET（PSRAM 缓冲、带超时），
 * 不触碰表情下载进度 UI；下载大文件时调用方应保证不并发。
 *
 * Lua API:
 *   net.base()            -> string|nil        服务器 HTTP 根地址（无则 nil）
 *   net.online()          -> boolean           是否已连上 WiFi 且拿到 IP
 *   net.ip()              -> string|nil        当前 IPv4 地址（未联网 nil）
 *   net.get(url)          -> string|nil, err   下载到内存（清单等小文件）
 *   net.save(url, path)   -> boolean, err      下载并写入文件（游戏/封面）
 */
#include "lua_module_net.h"

#include <stdbool.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

#include "esp_log.h"
#include "lauxlib.h"

#include "config.h"
#include "gif_downloader.h"

static const char *TAG = "lua_net";

/* net.base() */
static int l_net_base(lua_State *L)
{
    const char *base = websocket_get_http_base();
    if (base == NULL || base[0] == '\0') {
        lua_pushnil(L);
        return 1;
    }
    lua_pushstring(L, base);
    return 1;
}

/* net.online() */
static int l_net_online(lua_State *L)
{
    char ip[16];
    lua_pushboolean(L, wifi_is_connected() && wifi_get_ip_str(ip, sizeof(ip)));
    return 1;
}

/* net.ip() -> string|nil  当前 IPv4 地址，未联网返回 nil */
static int l_net_ip(lua_State *L)
{
    char ip[16];
    if (!wifi_is_connected() || !wifi_get_ip_str(ip, sizeof(ip))) {
        lua_pushnil(L);
        return 1;
    }
    lua_pushstring(L, ip);
    return 1;
}

/* net.get(url) -> string|nil, err */
static int l_net_get(lua_State *L)
{
    const char *url = luaL_checkstring(L, 1);
    size_t size = 0;
    uint8_t *data = gif_downloader_fetch_url(url, &size);
    if (data == NULL || size == 0) {
        if (data) free(data);
        lua_pushnil(L);
        lua_pushliteral(L, "download failed");
        return 2;
    }
    lua_pushlstring(L, (const char *)data, size);
    free(data);
    return 1;
}

/* net.save(url, path) -> boolean, err */
static int l_net_save(lua_State *L)
{
    const char *url = luaL_checkstring(L, 1);
    const char *path = luaL_checkstring(L, 2);

    size_t size = 0;
    uint8_t *data = gif_downloader_fetch_url(url, &size);
    if (data == NULL || size == 0) {
        if (data) free(data);
        lua_pushboolean(L, 0);
        lua_pushliteral(L, "download failed");
        return 2;
    }

    FILE *f = fopen(path, "wb");
    if (f == NULL) {
        free(data);
        lua_pushboolean(L, 0);
        lua_pushliteral(L, "open failed");
        return 2;
    }
    bool ok = (fwrite(data, 1, size, f) == size);
    fclose(f);
    free(data);
    if (!ok) {
        remove(path);
        lua_pushboolean(L, 0);
        lua_pushliteral(L, "write failed");
        return 2;
    }
    lua_pushboolean(L, 1);
    return 1;
}

int luaopen_net(lua_State *L)
{
    lua_newtable(L);
    lua_pushcfunction(L, l_net_base);
    lua_setfield(L, -2, "base");
    lua_pushcfunction(L, l_net_online);
    lua_setfield(L, -2, "online");
    lua_pushcfunction(L, l_net_ip);
    lua_setfield(L, -2, "ip");
    lua_pushcfunction(L, l_net_get);
    lua_setfield(L, -2, "get");
    lua_pushcfunction(L, l_net_save);
    lua_setfield(L, -2, "save");
    return 1;
}
