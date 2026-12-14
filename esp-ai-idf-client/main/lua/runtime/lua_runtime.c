/**
 * lua_runtime.c
 * Lua 脚本运行时引擎实现
 *
 * 从 esp-claw cap_lua + cap_lua_runtime 移植，适配 Arduino/PlatformIO。
 * 核心功能：
 *   - 模块注册系统（最多 32 个模块）
 *   - 同步执行 .lua 文件和代码字符串
 *   - 超时控制（lua_sethook 每 100 条指令检查）
 *   - print 输出捕获
 *   - JSON args 传递
 */
#include "lua_runtime.h"

#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/stat.h>

#include "cJSON.h"
#include "esp_log.h"
#include "esp_timer.h"
#include "esp_task_wdt.h"
#include "freertos/FreeRTOS.h"
#include "freertos/task.h"
#include "lauxlib.h"
#include "lualib.h"
#include "esp_heap_caps.h"

static const char *TAG = "lua_rt";

/* ==================== 内部常量 ==================== */

#define LUA_RUNTIME_MAX_MODULES     32
/* 脚本大小上限：只用来挡住误投的巨型文件（例如把 .bin 当脚本执行）。
   Lua 走 luaL_dofile() 分块读取，不按此值预分配缓冲区，所以放宽不会增加
   常驻内存。原值 16KB 太小：store.lua 18941B、xiangqi.lua 21262B 都会被
   直接拒掉，现场只看到 "invalid script size: N bytes"、屏幕一片空白。 */
#define LUA_RUNTIME_MAX_SCRIPT_SIZE (64 * 1024)
#define LUA_RUNTIME_DEFAULT_TIMEOUT 60000
#define LUA_RUNTIME_MAX_MODULE_NAME 64

/* ==================== 文件模块（require 自己的 .lua）====================

   【为什么必须有】之前 require 只能命中固件内置的 C 模块，写一点规模就要把
   全部代码塞进 main.lua。app_factory 的 guide.md 甚至把"不能 require 别的
   .lua"写成铁律，42 个退役游戏全是单文件几百行。开发者没法拆模块、没法复用
   别人写好的库 —— 这是"自由度"上最硬的一堵墙，而它其实只是**文档层面的**
   限制：loadlib.c 与 liolib.c 本来就编译进了固件，luaL_dofile 也一直能读文件。

   【做法】不动 Lua 本体，只做三件事：
     1. 把脚本同目录 + <脚本目录>/lib/ 塞进 package.path（本来就有，补 lib/）
     2. 放行脚本目录下的文件（默认 package.searchpath 找到就 loadfile，能跑）
     3. 加一道**根目录白名单**：解析后的真实路径必须落在 /sdcard、/spiffs
        之内。为什么要这道闸：require 的模块名来自脚本（可能来自 AI 生成），
        package.path 里写了 "../../.." 时 searchpath 会照找不误，能读到任意
        路径的 .lua。设备上没有任何需要越界的正当理由，一律挡掉。

   【代价】文件被改动后 package.loaded 里的旧实现不会刷新（Lua 语义）。
   发布/覆盖安装走的是重新 load 脚本、lua_State 不复用的路径，不受影响。 */
static const char *const s_module_roots[] = { "/sdcard", "/spiffs" };

/* ==================== 执行上下文 ==================== */

typedef struct {
    char *buf;              /* 输出缓冲区 */
    size_t size;            /* 缓冲区总大小 */
    size_t len;             /* 已写入长度 */
    bool truncated;         /* 是否截断 */
    int64_t deadline_us;    /* 截止时间（微秒），0 = 无截止 */
    int64_t start_us;       /* 开始时间，用于限制最大执行时长 */
} lua_runtime_exec_ctx_t;

/* ==================== 全局状态 ==================== */

static lua_runtime_module_t s_modules[LUA_RUNTIME_MAX_MODULES];
static size_t s_module_count = 0;
static bool s_module_locked = false;

/* ==================== 模块注册 ==================== */

esp_err_t lua_runtime_register_module(const char *name, lua_CFunction open_fn)
{
    if (!name || !open_fn) {
        return ESP_ERR_INVALID_ARG;
    }
    if (s_module_locked) {
        ESP_LOGE(TAG, "Module registration locked (runtime already used)");
        return ESP_ERR_INVALID_STATE;
    }
    if (s_module_count >= LUA_RUNTIME_MAX_MODULES) {
        ESP_LOGE(TAG, "Too many modules (max %d)", LUA_RUNTIME_MAX_MODULES);
        return ESP_ERR_NO_MEM;
    }

    s_modules[s_module_count].name = name;
    s_modules[s_module_count].open_fn = open_fn;
    s_module_count++;
    ESP_LOGD(TAG, "Registered Lua module: %s", name);
    return ESP_OK;
}

esp_err_t lua_runtime_register_modules(const lua_runtime_module_t *modules, size_t count)
{
    esp_err_t err;

    for (size_t i = 0; i < count; i++) {
        err = lua_runtime_register_module(modules[i].name, modules[i].open_fn);
        if (err != ESP_OK) {
            return err;
        }
    }
    return ESP_OK;
}

size_t lua_runtime_get_module_count(void)
{
    return s_module_count;
}

/* ==================== 内部辅助函数 ==================== */

/*[[ 把脚本所在目录塞到 package.path 最前面，让 require 能找到同目录的 .lua 模块。

    为什么必须有：Lua 默认 package.path 是编译期的 LUA_PATH_DEFAULT，在 ESP-IDF 上
    只是 "./?.lua" 之类，而进程 CWD 是 "/"。游戏脚本放在 /sdcard/games/ 或
    /spiffs/games/，于是 require("gamekit") 会去找 /gamekit.lua、./gamekit.lua，
    全都找不到，返回一长串 "no file ..." 的错误 —— 游戏第一行就挂。

    之前没暴露是因为所有 require 的目标（lvgl/keys/sound/system/…）都是
    luaL_requiref 预注册的 C 模块，走 package.loaded 直接命中，不经过文件搜索器。
    gamekit.lua 是第一个真正的"文件模块"。

    做法：path = "<脚本目录>?.lua;<脚本目录>lib/?.lua;" .. 原 path。
    只加这两项：脚本同目录（main.lua 旁边的 util.lua）与同目录 lib/ 子目录
    （想放几个公用模块时不必和 main.lua 挤在一起）。

    注：真正的越界防护不在这里 —— package.path 是可被脚本读取/改写的普通全局，
    所以下面 lua_searchpath_in_roots() 在**加载时**按真实路径再校验一次。
*/
static void lua_push_script_dir_to_path(lua_State *L, const char *script_path)
{
    if (!L || !script_path || !script_path[0]) {
        return;
    }

    /* 取最后一个路径分隔符（同时兼容 / 和 \） */
    const char *sep = strrchr(script_path, '/');
    const char *bsep = strrchr(script_path, '\\');
    if (!sep || (bsep && bsep > sep)) {
        sep = bsep;
    }
    if (!sep) {
        return;                     /* 纯文件名，没有目录可加 */
    }

    size_t dir_len = (size_t)(sep - script_path) + 1;   /* 含结尾分隔符 */

    /* "?.lua;" + "lib/?.lua;" 共 16 字节 */
    char prefix[192];
    if (dir_len + 16 + 1 > sizeof(prefix)) {
        ESP_LOGW(TAG, "脚本路径过长，跳过 package.path 注入: %s", script_path);
        return;
    }
    memcpy(prefix, script_path, dir_len);
    memcpy(prefix + dir_len, "?.lua;", sizeof("?.lua;") - 1);
    memcpy(prefix + dir_len + 6, "lib/?.lua;", sizeof("lib/?.lua;") - 1);
    prefix[dir_len + 16] = '\0';

    lua_getglobal(L, "package");
    if (!lua_istable(L, -1)) {
        lua_pop(L, 1);              /* 没有 package 库（裁剪版）时直接放弃 */
        return;
    }
    lua_getfield(L, -1, "path");
    const char *old_path = lua_tostring(L, -1);

    /* new = prefix .. old ；old 为空时补 "./?.lua" 保证 require 仍能工作 */
    lua_pushfstring(L, "%s%s", prefix,
                    (old_path && old_path[0]) ? old_path : "./?.lua");
    lua_setfield(L, -3, "path");    /* package.path = new（弹出 new） */
    lua_pop(L, 2);                  /* 弹出 package 与旧的 path */
}

/* 把路径规范化：折叠 //、解析 . 与 ..，结果写回 out。
 *
 * 为什么不用 realpath()：ESP-IDF/newlib 上 realpath 未必存在（还要逐步 resolve
 * 每一级目录、依赖 VFS mount 语义），而这里要防的是**字符串层面的**越界
 * （"../../etc/x.lua"），自己按段折叠就够，且行为在任何工具链上都一样。
 *
 * 返回 false 表示路径非法/过长（例如 ".." 越过了根）。 */
static bool lua_path_normalize(const char *in, char *out, size_t out_size)
{
    if (!in || !out || out_size < 2 || in[0] != '/') {
        return false;
    }
    size_t w = 0;
    out[w++] = '/';
    const char *p = in;
    while (*p) {
        while (*p == '/') {
            p++;
        }
        if (!*p) {
            break;
        }
        const char *seg = p;
        while (*p && *p != '/') {
            p++;
        }
        size_t seg_len = (size_t)(p - seg);

        if (seg_len == 1 && seg[0] == '.') {
            continue;
        }
        if (seg_len == 2 && seg[0] == '.' && seg[1] == '.') {
            if (w <= 1) {
                return false;       /* 已经越过根 */
            }
            /* 回退一段：去掉结尾 '/' 后删到上一个 '/' */
            if (out[w - 1] == '/') {
                w--;
            }
            while (w > 1 && out[w - 1] != '/') {
                w--;
            }
            continue;
        }
        if (w + seg_len + 2 > out_size) {
            return false;
        }
        if (out[w - 1] != '/') {
            out[w++] = '/';
        }
        memcpy(out + w, seg, seg_len);
        w += seg_len;
    }
    if (w >= out_size) {
        return false;
    }
    out[w] = '\0';
    return true;
}

/* 真实路径是否落在允许的根目录内（/sdcard、/spiffs） */
static bool lua_path_in_roots(const char *real_path)
{
    if (!real_path || real_path[0] != '/') {
        return false;
    }
    for (size_t i = 0; i < sizeof(s_module_roots) / sizeof(s_module_roots[0]); i++) {
        size_t n = strlen(s_module_roots[i]);
        if (strncmp(real_path, s_module_roots[i], n) == 0 &&
                (real_path[n] == '\0' || real_path[n] == '/')) {
            return true;
        }
    }
    return false;
}

/* 在 package.path 里查模块，但只返回落在白名单根目录内的文件。
 *
 * 用 Lua 自己的 package.searchpath（5.2+ 提供，本固件是 5.4），不自己拼路径：
 * 别人改过 package.path / 用了 ?; 分号列表也只是多几次查找，语义始终一致。
 *
 * 返回：找到并放行 → 真实路径（写入 out）；找不到 → NULL 且 *err=0；
 *       找到但越界 → NULL 且 *err=1（调用方据此报错，不静默当"没找到"）。
 */
static const char *lua_searchpath_in_roots(lua_State *L, const char *name,
                                           char *out, size_t out_size, int *err)
{
    *err = 0;
    if (!L || !name || !out || out_size == 0) {
        return NULL;
    }

    lua_getglobal(L, "package");
    if (!lua_istable(L, -1)) {
        lua_pop(L, 1);
        return NULL;
    }
    lua_getfield(L, -1, "searchpath");
    if (!lua_isfunction(L, -1)) {
        lua_pop(L, 2);
        return NULL;
    }
    lua_pushstring(L, name);
    lua_pushstring(L, ".lua");
    lua_getfield(L, -3, "path");
    const char *path = lua_tostring(L, -1);
    lua_pushstring(L, (path && path[0]) ? path : "./?.lua");

    if (lua_pcall(L, 3, 1, 0) != LUA_OK) {
        /* searchpath 本身就失败（path 被写坏等）：当没找到，让 require 走原逻辑报错。
           此时栈上是 [package, searchpath, 错误信息] 三项，一个都不能留——
           早先只弹 2 项，错误信息会一直堆在栈上，跑久了栈就满。 */
        lua_pop(L, 3);
        return NULL;
    }

    const char *found = lua_tostring(L, -1);
    if (!found) {
        lua_pop(L, 3);              /* 结果 + searchpath + package */
        return NULL;
    }
    /* searchpath 返回的已把 ? 替换成实参；再规范化一次，把 "../" 折叠掉，
       否则 "/sdcard/apps/x/../../../../etc.lua" 这种能靠字符串前缀蒙过白名单 */
    char norm[256];
    if (!lua_path_normalize(found, norm, sizeof(norm))) {
        lua_pop(L, 3);
        *err = 0;                   /* 路径非法 = 当作找不到，别把怪路径回显出去 */
        ESP_LOGW(TAG, "模块路径非法，忽略: %s -> %s", name, found);
        return NULL;
    }
    /* 规范化后还要真的存在（防止 path 里出现不存在的项导致的假命中） */
    struct stat st;
    if (stat(norm, &st) != 0) {
        lua_pop(L, 3);
        return NULL;
    }
    if (strlen(norm) >= out_size) {
        lua_pop(L, 3);
        return NULL;
    }
    snprintf(out, out_size, "%s", norm);
    lua_pop(L, 3);                  /* 结果 + searchpath + package */

    if (!lua_path_in_roots(out)) {
        *err = 1;
        ESP_LOGW(TAG, "模块路径越界被拒绝: %s -> %s", name, out);
        return NULL;
    }
    return out;
}

/* require searcher：把"脚本目录里的 .lua"变成一个可 require 的模块。
 *
 * Lua 5.4 的 searcher 协议：栈顶是模块名；返回 loader 函数（+ 可选额外参数），
 * 返回 nil 表示本 searcher 不认；返回一个字符串表示报错信息。
 *
 * 返回 loader 时把文件路径通过 lua_pushstring 作为 upvalue 之外的第二个返回值：
 * loadfile 把它编译成 chunk，path 由 require 当作额外参数传给 loader，
 * 这样模块内 debug.getinfo 的 source 就是真实文件名，报错能指到行。 */
static int lua_searcher_device_file(lua_State *L)
{
    const char *name = luaL_checkstring(L, 1);
    char path[256];
    int err = 0;

    if (!lua_searchpath_in_roots(L, name, path, sizeof(path), &err)) {
        if (err) {
            lua_pushfstring(L, "\n\tmodule '%s' refused: path outside /sdcard or /spiffs", name);
            return 1;               /* 报错信息，不是 nil */
        }
        lua_pushnil(L);             /* 交给下一个 searcher */
        return 1;
    }

    /* 大小闸：单个模块文件也得受脚本上限约束，防止误投巨型文件 */
    struct stat st;
    if (stat(path, &st) != 0 || st.st_size <= 0 ||
            st.st_size > LUA_RUNTIME_MAX_SCRIPT_SIZE) {
        lua_pushfstring(L, "\n\tmodule '%s': bad file size (%s)", name, path);
        return 1;
    }

    if (luaL_loadfile(L, path) != LUA_OK) {
        /* 语法错：把编译器原文带出去，比 "no file" 有用得多 */
        lua_pushfstring(L, "\n\tmodule '%s' failed to load: %s", name,
                        lua_tostring(L, -1) ? lua_tostring(L, -1) : "?");
        return 1;
    }
    lua_pushstring(L, path);        /* loader 的额外参数：模块文件路径 */
    return 2;
}

/* 把我们的 searcher 插到 package.searchers 的第 2 位
 * （第 1 位是 preload：先让内置模块和 package.preload 命中，保持原行为；
 *  排在 .lua 文件搜索之前，避免被某个奇怪的 path 项抢先）。
 *
 * 已经存在同名 searcher 时不重复插入 —— lua_runtime_new_state() 每次跑脚本
 * 都会建新 state，但持久 state（lua_runtime_init_persistent）会复用，
 * 重复插入会让 package.searchers 越滚越长。 */
static void lua_install_module_searcher(lua_State *L)
{
    if (!L) {
        return;
    }
    lua_getglobal(L, "package");
    if (!lua_istable(L, -1)) {
        lua_pop(L, 1);
        return;
    }
    lua_getfield(L, -1, "searchers");
    if (!lua_istable(L, -1)) {
        lua_pop(L, 2);
        return;
    }

    /* 去重：遍历现有 searcher，找我们那个（用 C 函数指针比较） */
    lua_Integer n = (lua_Integer)lua_rawlen(L, -1);
    for (lua_Integer i = 1; i <= n; i++) {
        lua_rawgeti(L, -1, i);
        bool same = lua_iscfunction(L, -1) &&
                    lua_tocfunction(L, -1) == lua_searcher_device_file;
        lua_pop(L, 1);
        if (same) {
            lua_pop(L, 2);
            return;
        }
    }

    /* 往后挪一位，把位置 2 让出来。直接操作真表（-1 就是 searchers）：
       早先这里先 lua_pushvalue 复制了一份，结果整个搬移都发生在副本上，
       真表没动，最后 searchers[2] = 我们 等于把标准 package.path 搜索器
       顶掉了——require 的内置模块没受影响，但路径搜索的语义和报错信息
       都跟着变了。搬移必须落在真表上。 */
    for (lua_Integer i = n; i >= 2; i--) {
        lua_rawgeti(L, -1, i);      /* push searchers[i] */
        lua_rawseti(L, -2, i + 1);  /* searchers[i+1] = it（弹出） */
    }

    lua_pushcfunction(L, lua_searcher_device_file);
    lua_rawseti(L, -2, 2);

    lua_pop(L, 2);                  /* searchers + package */
    ESP_LOGI(TAG, "已启用文件模块搜索器（/sdcard、/spiffs 内的 .lua 可 require）");
}

/* 给不给脚本路径都能找到模块：预置一组"全局可及"的搜索目录。
 *
 * 场景：execute_lua 只给一段代码字符串，没有脚本文件，也就没有"同目录"。
 * 这类脚本仍然需要能 require 已装好的库（/sdcard/lib/net_util.lua 之类），
 * 否则"开放 require"只对文件脚本生效，对 AI 现场生成的片段失效 —— 而后者
 * 恰是最常见的入口。
 *
 * 顺序：先 /sdcard/lib、再 /spiffs/lib（共用库的习惯位置），
 * 最后兜底 /sdcard/?.lua 让 require("apps.x.util") 这种点号路径可用。
 * 全部落在白名单根目录内，加载时仍要过 lua_searchpath_in_roots()。 */
static void lua_prepend_global_module_path(lua_State *L)
{
    if (!L) {
        return;
    }
    lua_getglobal(L, "package");
    if (!lua_istable(L, -1)) {
        lua_pop(L, 1);
        return;
    }
    lua_getfield(L, -1, "path");
    const char *old_path = lua_tostring(L, -1);

    lua_pushfstring(L, "/sdcard/lib/?.lua;/spiffs/lib/?.lua;/sdcard/?.lua;%s",
                    (old_path && old_path[0]) ? old_path : "./?.lua");
    lua_setfield(L, -3, "path");
    lua_pop(L, 2);
}

static void load_registered_modules(lua_State *L)
{
    for (size_t i = 0; i < s_module_count; i++) {
        if (s_modules[i].name && s_modules[i].open_fn) {
            luaL_requiref(L, s_modules[i].name, s_modules[i].open_fn, 1);
            lua_pop(L, 1);
        }
    }
}

/* print 输出捕获 */
static int lua_print_capture(lua_State *L)
{
    lua_runtime_exec_ctx_t *ctx = (lua_runtime_exec_ctx_t *)lua_touserdata(
                                      L, lua_upvalueindex(1));
    int top = lua_gettop(L);

    for (int i = 1; i <= top; i++) {
        size_t len = 0;
        const char *text = luaL_tolstring(L, i, &len);

        if (i > 1) {
            /* 多个参数用 tab 分隔 */
            if (ctx && ctx->buf && ctx->len < ctx->size - 1) {
                ctx->buf[ctx->len++] = '\t';
            }
            putchar('\t');
        }

        if (ctx && ctx->buf && ctx->len < ctx->size - 1) {
            size_t room = ctx->size - 1 - ctx->len;
            size_t copy = len < room ? len : room;
            memcpy(ctx->buf + ctx->len, text, copy);
            ctx->len += copy;
            if (copy < len) {
                ctx->truncated = true;
            }
        }

        fwrite(text, 1, len, stdout);
        lua_pop(L, 1);
    }

    if (ctx && ctx->buf && ctx->len < ctx->size - 1) {
        ctx->buf[ctx->len++] = '\n';
        ctx->buf[ctx->len] = '\0';
    }
    putchar('\n');
    fflush(stdout);
    return 0;
}

/* 超时/停止钩子 — 每 10 条指令触发一次 */
/* 外部停止请求：由 lua_runtime_request_stop() 置位，钩子检测后中断脚本。
 * 用于游戏模式长按 BOOT 退出 / stop_lua 立即停止。 */
static volatile bool s_stop_requested;

static void lua_timeout_hook(lua_State *L, lua_Debug *ar)
{
    (void)ar;
    int64_t now = esp_timer_get_time();
    lua_runtime_exec_ctx_t *ctx = NULL;

    /* 每 100 次钩子触发（约 1000 条指令）让出一次调度 */
    static int yield_counter = 0;
    if (++yield_counter >= 10) {
        yield_counter = 0;
        taskYIELD();
    }

    /* 外部停止请求（游戏模式长按 BOOT / stop_lua） */
    if (s_stop_requested) {
        s_stop_requested = false;
        luaL_error(L, "stopped");
    }

    lua_getglobal(L, "__lua_rt_ctx");
    ctx = (lua_runtime_exec_ctx_t *)lua_touserdata(L, -1);
    lua_pop(L, 1);
    if (!ctx) return;

    if (ctx->deadline_us != 0 && now > ctx->deadline_us) {
        luaL_error(L, "execution timed out");
    }

    /* 普通脚本超过 3000ms 仍未完成则主动超时，防止阻塞 TTS；
     * 游戏脚本（timeout_ms=0）不受此限制，改由停止标志中断。 */
    if (ctx->deadline_us != 0) {
        if (ctx->start_us == 0) {
            ctx->start_us = now;
        } else if ((now - ctx->start_us) > 3000000) {
            luaL_error(L, "execution exceeded 3s limit");
        }
    }
}

/* 顺延当前脚本的超时预算：阻塞式 C 函数（ai.ask 等）在等待前调用，
 * 截止时间与 3s 硬限制的 start_us 同步后推，返回后钩子不会立刻误判超时。 */
void lua_runtime_extend_deadline(lua_State *L, int64_t extra_ms)
{
    if (!L || extra_ms <= 0) return;
    lua_getglobal(L, "__lua_rt_ctx");
    lua_runtime_exec_ctx_t *ctx = (lua_runtime_exec_ctx_t *)lua_touserdata(L, -1);
    lua_pop(L, 1);
    if (!ctx || ctx->deadline_us == 0) return;   /* 无截止时间（游戏模式）不处理 */
    ctx->deadline_us += extra_ms * 1000;
    if (ctx->start_us != 0) {
        ctx->start_us += extra_ms * 1000;
    }
}

/* JSON → Lua table 递归推入 */
static void push_json_value(lua_State *L, const cJSON *item)
{
    if (!item || cJSON_IsNull(item)) {
        lua_pushnil(L);
        return;
    }
    if (cJSON_IsBool(item)) {
        lua_pushboolean(L, cJSON_IsTrue(item));
        return;
    }
    if (cJSON_IsNumber(item)) {
        lua_pushnumber(L, item->valuedouble);
        return;
    }
    if (cJSON_IsString(item)) {
        lua_pushstring(L, item->valuestring);
        return;
    }
    if (cJSON_IsArray(item)) {
        lua_newtable(L);
        int index = 1;
        cJSON *child;
        cJSON_ArrayForEach(child, item) {
            push_json_value(L, child);
            lua_rawseti(L, -2, index++);
        }
        return;
    }
    if (cJSON_IsObject(item)) {
        lua_newtable(L);
        cJSON *child;
        cJSON_ArrayForEach(child, item) {
            push_json_value(L, child);
            lua_setfield(L, -2, child->string);
        }
        return;
    }
    lua_pushnil(L);
}

static void set_args_global(lua_State *L, const char *args_json)
{
    if (args_json && args_json[0]) {
        cJSON *root = cJSON_Parse(args_json);
        if (root) {
            push_json_value(L, root);
            cJSON_Delete(root);
        } else {
            lua_newtable(L);
        }
    } else {
        lua_newtable(L);
    }
    lua_setglobal(L, "args");
}

static void append_output(lua_runtime_exec_ctx_t *ctx, const char *text, size_t len)
{
    if (!ctx || !ctx->buf || ctx->size == 0 || !text || len == 0) return;
    if (ctx->len >= ctx->size - 1) {
        ctx->truncated = true;
        return;
    }
    size_t room = ctx->size - 1 - ctx->len;
    size_t copy = len < room ? len : room;
    memcpy(ctx->buf + ctx->len, text, copy);
    ctx->len += copy;
    ctx->buf[ctx->len] = '\0';
    if (copy < len) {
        ctx->truncated = true;
    }
}

/* ==================== 持久状态（避免反复创建销毁 Lua 状态） ==================== */

static lua_State *s_persistent_L = NULL;

void lua_runtime_request_stop(void)
{
    s_stop_requested = true;
}

esp_err_t lua_runtime_init_persistent(void)
{
    if (s_persistent_L) {
        lua_close(s_persistent_L);
    }
    s_persistent_L = lua_runtime_new_state();
    return s_persistent_L ? ESP_OK : ESP_ERR_NO_MEM;
}

esp_err_t lua_runtime_run_string_persistent(const char *chunk,
                                             const char *chunk_name,
                                             uint32_t timeout_ms,
                                             char *output,
                                             size_t output_size)
{
    if (!s_persistent_L) {
        /* 延迟初始化：第一次实际用到时才创建 Lua 状态 */
        s_persistent_L = lua_runtime_new_state();
    }
    if (!s_persistent_L) {
        snprintf(output, output_size, "Error: failed to create Lua state");
        return ESP_ERR_NO_MEM;
    }

    if (!output || output_size == 0) return ESP_ERR_INVALID_ARG;
    output[0] = '\0';
    if (!chunk || !chunk[0]) {
        snprintf(output, output_size, "Error: empty chunk");
        return ESP_ERR_INVALID_ARG;
    }

    /* 清除栈上残留 */
    lua_settop(s_persistent_L, 0);

    lua_runtime_exec_ctx_t ctx = {
        .buf = output,
        .size = output_size,
        .deadline_us = (timeout_ms == 0) ? 0 : esp_timer_get_time() + ((int64_t)timeout_ms * 1000),
        .start_us = 0,
    };

    lua_pushlightuserdata(s_persistent_L, &ctx);
    lua_setglobal(s_persistent_L, "__lua_rt_ctx");

    lua_pushlightuserdata(s_persistent_L, &ctx);
    lua_pushcclosure(s_persistent_L, lua_print_capture, 1);
    lua_setglobal(s_persistent_L, "print");

    lua_sethook(s_persistent_L, lua_timeout_hook, LUA_MASKCOUNT, 10);

    int status = luaL_loadstring(s_persistent_L, chunk);
    if (status != LUA_OK) {
        const char *msg = lua_tostring(s_persistent_L, -1);
        snprintf(output, output_size, "Error: %s", msg ? msg : "compile error");
        lua_close(s_persistent_L);
        s_persistent_L = NULL;
        return ESP_FAIL;
    }

    lua_newtable(s_persistent_L);
    lua_setglobal(s_persistent_L, "args");

    status = lua_pcall(s_persistent_L, 0, 0, 0);
    if (status != LUA_OK) {
        const char *msg = lua_tostring(s_persistent_L, -1);
        if (ctx.len > 0) append_output(&ctx, "\nERROR: ", 8);
        append_output(&ctx, msg ? msg : "unknown Lua error", strlen(msg ? msg : "unknown Lua error"));
        lua_close(s_persistent_L);
        s_persistent_L = NULL;
        return ESP_FAIL;
    }

    if (ctx.len == 0) append_output(&ctx, "Lua completed with no output.\n", 30);
    else if (ctx.truncated) append_output(&ctx, "\n[output truncated]\n", 19);

    lua_settop(s_persistent_L, 0);

    /* 执行完毕，释放 Lua 状态以归还堆内存（下回调用时延迟重建） */
    lua_close(s_persistent_L);
    s_persistent_L = NULL;

    return ESP_OK;
}

/* ==================== 公共 API ==================== */

static void *lua_psram_alloc(void *ud, void *ptr, size_t osize, size_t nsize)
{
    (void)ud;
    (void)osize;
    if (nsize == 0) {
        free(ptr);
        return NULL;
    }
    void *newptr = heap_caps_realloc(ptr, nsize, MALLOC_CAP_SPIRAM | MALLOC_CAP_8BIT);
    if (!newptr && nsize > 0) {
        newptr = realloc(ptr, nsize);
    }
    return newptr;
}

lua_State *lua_runtime_new_state(void)
{
    lua_State *L = lua_newstate(lua_psram_alloc, NULL, 0);
    if (!L) {
        ESP_LOGE(TAG, "lua_newstate 失败 (PSRAM 不足或分配器错误)");
        return NULL;
    }

    luaL_openlibs(L);
    /* 顺序：先铺全局库目录，再装 searcher（searcher 依赖 package.path 已就位）。
       load_registered_modules 放最后：内置模块走 preload/loaded 直接命中，
       不经过我们的 searcher，所以不会互相干扰。 */
    lua_prepend_global_module_path(L);
    lua_install_module_searcher(L);
    s_module_locked = true;
    load_registered_modules(L);
    return L;
}

void lua_runtime_set_args(lua_State *L, const char *args_json)
{
    set_args_global(L, args_json);
}

bool lua_runtime_stop_requested(lua_State *L)
{
    if (!L) return false;
    lua_getglobal(L, "__lua_rt_ctx");
    lua_runtime_exec_ctx_t *ctx = (lua_runtime_exec_ctx_t *)lua_touserdata(L, -1);
    lua_pop(L, 1);
    (void)ctx;
    return s_stop_requested;
}

esp_err_t lua_runtime_run_file(const char *path,
                               const char *args_json,
                               uint32_t timeout_ms,
                               char *output,
                               size_t output_size)
{
    struct stat st;

    if (!output || output_size == 0) {
        return ESP_ERR_INVALID_ARG;
    }
    output[0] = '\0';
    s_stop_requested = false;

    if (!path || !path[0]) {
        snprintf(output, output_size, "Error: path is empty");
        return ESP_ERR_INVALID_ARG;
    }

    /* 入口喂狗 */
    // 跳过 esp_task_wdt_reset，避免在非 WatchDog 订阅的上下文中调用报错

    /* 检查文件存在性 */
    if (stat(path, &st) != 0) {
        snprintf(output, output_size, "Error: Lua script not found: %s", path);
        return ESP_ERR_NOT_FOUND;
    }
    if (st.st_size <= 0 || st.st_size > LUA_RUNTIME_MAX_SCRIPT_SIZE) {
        snprintf(output, output_size, "Error: invalid script size: %ld bytes", (long)st.st_size);
        return ESP_ERR_INVALID_SIZE;
    }

    /* 创建 Lua 状态 */
    lua_State *L = lua_runtime_new_state();
    if (!L) {
        snprintf(output, output_size, "Error: failed to create Lua state");
        return ESP_ERR_NO_MEM;
    }

    /* 设置执行上下文 */
    lua_runtime_exec_ctx_t ctx = {
        .buf = output,
        .size = output_size,
        .deadline_us = (timeout_ms == 0)
                       ? 0
                       : esp_timer_get_time() + ((int64_t)timeout_ms * 1000),
    };

    lua_pushlightuserdata(L, &ctx);
    lua_setglobal(L, "__lua_rt_ctx");

    /* 替换 print */
    lua_pushlightuserdata(L, &ctx);
    lua_pushcclosure(L, lua_print_capture, 1);
    lua_setglobal(L, "print");

    /* 设置 args */
    set_args_global(L, args_json);

    /* 设置超时钩子 */
    lua_sethook(L, lua_timeout_hook, LUA_MASKCOUNT, 10);

    /* 让至少 require 指向脚本同目录：gamekit.lua 这类"文件模块"靠这句才找得到 */
    lua_push_script_dir_to_path(L, path);

    /* 执行文件 */
    int status = luaL_dofile(L, path);

    if (status != LUA_OK) {
        const char *msg = lua_tostring(L, -1);
        if (ctx.len > 0) {
            append_output(&ctx, "\nERROR: ", 8);
        }
        append_output(&ctx,
                      msg ? msg : "unknown Lua error",
                      strlen(msg ? msg : "unknown Lua error"));
        lua_close(L);
        return ESP_FAIL;
    }

    if (ctx.len == 0) {
        append_output(&ctx, "Lua script completed with no output.\n", 36);
    } else if (ctx.truncated) {
        append_output(&ctx, "\n[output truncated]\n", 19);
    }

    lua_close(L);
    return ESP_OK;
}

esp_err_t lua_runtime_run_string(const char *chunk,
                                 const char *chunk_name,
                                 uint32_t timeout_ms,
                                 char *output,
                                 size_t output_size)
{
    if (!output || output_size == 0) {
        return ESP_ERR_INVALID_ARG;
    }
    output[0] = '\0';

    if (!chunk || !chunk[0]) {
        snprintf(output, output_size, "Error: empty chunk");
        return ESP_ERR_INVALID_ARG;
    }

    /* 入口喂狗 */
    // 跳过 esp_task_wdt_reset，避免在非 WatchDog 订阅的上下文中调用报错

    lua_State *L = lua_runtime_new_state();
    if (!L) {
        snprintf(output, output_size, "Error: failed to create Lua state");
        return ESP_ERR_NO_MEM;
    }

    lua_runtime_exec_ctx_t ctx = {
        .buf = output,
        .size = output_size,
        .deadline_us = (timeout_ms == 0)
                       ? 0
                       : esp_timer_get_time() + ((int64_t)timeout_ms * 1000),
    };

    lua_pushlightuserdata(L, &ctx);
    lua_setglobal(L, "__lua_rt_ctx");

    lua_pushlightuserdata(L, &ctx);
    lua_pushcclosure(L, lua_print_capture, 1);
    lua_setglobal(L, "print");

    lua_sethook(L, lua_timeout_hook, LUA_MASKCOUNT, 10);

    /* chunk_name 保留在 API 中以备将来错误报告使用 */
    (void)chunk_name;

    int status = luaL_loadstring(L, chunk);
    if (status != LUA_OK) {
        const char *msg = lua_tostring(L, -1);
        snprintf(output, output_size, "Error: %s", msg ? msg : "compile error");
        lua_close(L);
        return ESP_FAIL;
    }

    /* 加载 args 为空 table（确保全局存在） */
    lua_newtable(L);
    lua_setglobal(L, "args");

    status = lua_pcall(L, 0, 0, 0);
    if (status != LUA_OK) {
        const char *msg = lua_tostring(L, -1);
        if (ctx.len > 0) {
            append_output(&ctx, "\nERROR: ", 8);
        }
        append_output(&ctx,
                      msg ? msg : "unknown Lua error",
                      strlen(msg ? msg : "unknown Lua error"));
        lua_close(L);
        return ESP_FAIL;
    }

    if (ctx.len == 0) {
        append_output(&ctx, "Lua completed with no output.\n", 30);
    } else if (ctx.truncated) {
        append_output(&ctx, "\n[output truncated]\n", 19);
    }

    lua_close(L);
    return ESP_OK;
}
