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

    做法：path = "<脚本目录>?.lua;" .. 原 path，只加一项，不影响别处。 ]]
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

    char prefix[192];
    if (dir_len + sizeof("?.lua;") > sizeof(prefix)) {
        ESP_LOGW(TAG, "脚本路径过长，跳过 package.path 注入: %s", script_path);
        return;
    }
    memcpy(prefix, script_path, dir_len);
    memcpy(prefix + dir_len, "?.lua;", sizeof("?.lua;"));   /* 含结尾 '\0' */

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
