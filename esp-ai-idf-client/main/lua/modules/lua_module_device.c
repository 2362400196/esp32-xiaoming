/**
 * lua_module_device.c - Lua 通用设备指令桥
 *
 * 目标：让开发者/用户用 Lua 控制设备**所有**功能，而不是只有绘图和玩小游戏。
 *
 * === 为什么是「通用桥」而不是 50 个专用函数 ===
 * 设备端 50 条 instruct 指令在 C 里已经全部实现好了（分片写 SD、配置重连、
 * OTA 进度……）。若为每条指令单独包一个 Lua 函数，等于把同一份知识维护两遍：
 * C 侧新增指令时脚本层必须同步跟进，否则「脚本能控制所有功能」立刻失效。
 * 这里只暴露 device.command(id, params)，内部直调 commands_dispatch，
 * 于是指令表里有什么，脚本就能调什么，永远自动对齐。
 *
 * === 为什么走 commands_dispatch 而不是自己发 websocket ===
 * 自己拼报文意味着脚本能伪造任意帧（含冒充鉴权），且绕开指令表的约束。
 * 走 dispatch 相当于「本机调用」：不经过网络、受指令白名单与能力等级约束。
 *
 * === 线程模型（重要） ===
 * websocket 任务收到指令 → 入环形队列（只 memcpy，不碰 Lua）。
 * 脚本任务调 device.poll() → 出队并按订阅关系回调。
 * 绝不跨任务调 Lua：ESP-IDF 里两个任务同时动一个 lua_State 必崩。
 */
#include "lua_module_device.h"

#include <stdio.h>
#include <string.h>

#include "cJSON.h"
#include "esp_err.h"
#include "esp_log.h"
#include "esp_timer.h"
#include "freertos/FreeRTOS.h"
#include "freertos/task.h"
#include "lauxlib.h"
#include "nvs.h"

#include "command_registry.h"
#include "lua_runtime.h"

static const char *TAG = "lua_device";

/* ============================================================
 *  指令清单：直接读固件注册表，不再维护第二份表
 *
 * 历史上这里有 k_cmds[]，和 command_entry_t 各自一份，加指令要改两处，
 * 漏一处就出现「能力页有、Lua 里没有」这种诡异现象（install_app /
 * uninstall_app 就曾漏在这张表外）。现在等级与资源都写在注册条目上，
 * 这里用 command_registry_find() 直接取，单一真相源。
 * ============================================================ */

#define DEV_CMD_TYPE "instruct"

static const command_entry_t *find_cmd(const char *id)
{
    if (!id) return NULL;
    return command_registry_find(DEV_CMD_TYPE, id);
}

/* 统计可寻址指令数（带 command_id 的 instruct 条目） */
static void count_cb(const command_entry_t *e, void *ctx)
{
    if (e->command_id) {
        (*(int *)ctx)++;
    }
}

static int dev_command_count(void)
{
    int n = 0;
    command_registry_foreach(DEV_CMD_TYPE, count_cb, &n);
    return n;
}

/* ============================================================
 *  上行事件环形队列（跨任务安全）
 * ============================================================ */
#define DEVQ_DEPTH    12
#define DEVQ_ID_MAX   40
#define DEVQ_DATA_MAX 192

typedef struct {
    char type[16];
    char id[DEVQ_ID_MAX];
    char data[DEVQ_DATA_MAX];
} dev_ev_t;

static dev_ev_t s_q[DEVQ_DEPTH];
static volatile int s_q_head;
static volatile int s_q_tail;
static volatile int s_q_count;
static portMUX_TYPE s_q_mux = portMUX_INITIALIZER_UNLOCKED;

/* ============================================================
 *  订阅表
 * ============================================================ */
#define DEV_SUB_MAX 10

typedef struct {
    char key[DEVQ_ID_MAX];
    int ref;
    bool used;
} dev_sub_t;

static dev_sub_t s_subs[DEV_SUB_MAX];
static lua_State *s_L;
static volatile bool s_stop_req;
static volatile uint32_t s_poll_depth;

/* ============================================================
 *  能力等级 + 资源锁
 * ============================================================ */
#define DEV_NVS_NS  "lua_dev"
#define DEV_NVS_KEY "level"
#define DEV_RES_MAX 6

static const char *k_res_names[DEV_RES_MAX] = {
    "display", "audio", "storage", "mic", "gpio", "net",
};

typedef struct {
    char owner[24];
    int64_t expire_us;
} dev_res_t;

static dev_res_t s_res[DEV_RES_MAX];
static int s_level = LUA_DEV_LEVEL_STANDARD;

static void dev_level_load(void)
{
    nvs_handle_t h;
    uint8_t v = LUA_DEV_LEVEL_STANDARD;
    if (nvs_open(DEV_NVS_NS, NVS_READONLY, &h) == ESP_OK) {
        if (nvs_get_u8(h, DEV_NVS_KEY, &v) != ESP_OK) {
            v = LUA_DEV_LEVEL_STANDARD;
        }
        nvs_close(h);
    }
    if (v > LUA_DEV_LEVEL_TRUSTED) v = LUA_DEV_LEVEL_TRUSTED;
    s_level = (int)v;
}

static void dev_level_save(int level)
{
    nvs_handle_t h;
    if (nvs_open(DEV_NVS_NS, NVS_READWRITE, &h) == ESP_OK) {
        nvs_set_u8(h, DEV_NVS_KEY, (uint8_t)level);
        nvs_commit(h);
        nvs_close(h);
    }
}

/* 显式占用：返回 NULL = 成功；否则返回占用者名字 */
static const char *res_claim(int idx, const char *owner, int64_t ttl_us)
{
    if (idx < 0 || idx >= DEV_RES_MAX) return NULL;
    int64_t now = esp_timer_get_time();
    if (s_res[idx].expire_us > now && s_res[idx].owner[0] != '\0'
        && strcmp(s_res[idx].owner, owner) != 0) {
        return s_res[idx].owner;
    }
    strncpy(s_res[idx].owner, owner, sizeof(s_res[idx].owner) - 1);
    s_res[idx].owner[sizeof(s_res[idx].owner) - 1] = '\0';
    s_res[idx].expire_us = now + (ttl_us > 0 ? ttl_us : 60000000LL);
    return NULL;
}

/* 执行指令前只**检查**冲突，不替脚本占资源。
   若每条命令都长期占资源，另一个脚本 60 秒内连音量都改不了。 */
static const char *res_conflict(int idx, const char *owner)
{
    if (idx < 0 || idx >= DEV_RES_MAX) return NULL;
    int64_t now = esp_timer_get_time();
    if (s_res[idx].expire_us > now && s_res[idx].owner[0] != '\0'
        && strcmp(s_res[idx].owner, owner) != 0) {
        return s_res[idx].owner;
    }
    return NULL;
}

static void res_release(int idx, const char *owner)
{
    if (idx < 0 || idx >= DEV_RES_MAX) return;
    if (owner && strcmp(s_res[idx].owner, owner) != 0) return;
    s_res[idx].owner[0] = '\0';
    s_res[idx].expire_us = 0;
}

static int res_index(const char *name)
{
    if (!name) return -1;
    for (int i = 0; i < DEV_RES_MAX; i++) {
        if (strcmp(k_res_names[i], name) == 0) return i;
    }
    return -1;
}

/* 脚本身份：每个 Lua 状态唯一，否则两个脚本 owner 相同会让冲突检测失效 */
static char s_owner[24] = "lua-000000";

/* ============================================================
 *  Lua table → cJSON
 * ============================================================ */
static cJSON *table_to_json(lua_State *L, int idx, int depth)
{
    if (depth > 6) return NULL;
    if (!lua_istable(L, idx)) return NULL;

    cJSON *obj = cJSON_CreateObject();
    if (!obj) return NULL;

    lua_pushnil(L);
    while (lua_next(L, idx) != 0) {
        char keybuf[32];
        const char *k = NULL;
        if (lua_type(L, -2) == LUA_TSTRING) {
            k = lua_tostring(L, -2);
        } else if (lua_type(L, -2) == LUA_TNUMBER) {
            snprintf(keybuf, sizeof(keybuf), "%d", (int)lua_tointeger(L, -2));
            k = keybuf;
        }
        if (k) {
            switch (lua_type(L, -1)) {
            case LUA_TBOOLEAN:
                cJSON_AddBoolToObject(obj, k, lua_toboolean(L, -1));
                break;
            case LUA_TNUMBER:
                cJSON_AddNumberToObject(obj, k, (double)lua_tonumber(L, -1));
                break;
            case LUA_TSTRING:
                cJSON_AddStringToObject(obj, k, lua_tostring(L, -1));
                break;
            case LUA_TTABLE: {
                cJSON *sub = table_to_json(L, lua_gettop(L), depth + 1);
                if (sub) cJSON_AddItemToObject(obj, k, sub);
                break;
            }
            default:
                break;
            }
        }
        lua_pop(L, 1);
    }
    return obj;
}

/* 把 Lua 传来的参数表按**注册条目声明的形态**编码进 data。
 *
 * 【为什么不再靠参数个数猜】旧实现是「单键+标量发裸值，多键发 JSON」的
 * 启发式，为了同时兼容 strtol 型 handler（set_volume "60"）和 JSON 型
 * handler（sd_write {path,content}）。这个规则只要 handler 多一个可选参数
 * 就会静默失效：{volume=60} 编码成 "60" 正常，{volume=60, fade=true} 就变成
 * 整串 JSON，strtol 解析失败回落默认值 → 音量瞬间 100%；set_brightness
 * 同源问题解析成 0 → 黑屏（两起都真实发生过）。
 *
 * 现在形态由 command_registry 的 data_kind 字段声明，这里只负责按声明编码：
 *   NONE   → 不加 data（无参指令）
 *   NUMBER → 单键数值转 "60"（%g，去冗余零）
 *   STRING → 单键字符串/布尔原样
 *   JSON   → 整串 JSON 透传
 *
 * 声明与实际传参不符时**直接报错**，不猜、不改道：
 * 让脚本作者当场看见 "set_volume expects number, got table"，比默默把
 * 音量开到最大安全得多。 */
static bool add_params_as_data(cJSON *payload, cJSON *params, uint8_t kind,
                               char *err, size_t errlen)
{
    /* 无参指令：忽略多余参数不报错（脚本多写一个字段不至于让整条失败） */
    if (kind == (CMD_DATA_NONE - 1)) {
        return true;
    }

    /* JSON：整串透传（sd_write 的 path+content、show_card、show_image{url,text}）。
       必须在"单键对象"检查之前处理——多键表是 JSON 类型的正常用法。 */
    if (kind == (CMD_DATA_JSON - 1)) {
        if (!params) {
            snprintf(err, errlen, "missing parameter");
            return false;
        }
        char *s = cJSON_PrintUnformatted(params);
        if (!s) {
            snprintf(err, errlen, "encode failed");
            return false;
        }
        cJSON_AddStringToObject(payload, "data", s);
        cJSON_free(s);
        return true;
    }

    /* 取"唯一那个值"：单键对象则取它的值；纯标量由调用方包成单键对象 */
    cJSON *only = NULL;
    if (cJSON_IsObject(params)) {
        int n = cJSON_GetArraySize(params);
        if (n != 1 || !params->child || params->child->next) {
            snprintf(err, errlen, "expects a single key, got %d keys", n);
            return false;
        }
        only = params->child;
    } else if (params) {
        only = params;   /* 脚本直接传标量：device.command("set_volume", 60) */
    } else {
        snprintf(err, errlen, "missing parameter");
        return false;
    }

    if (kind == (CMD_DATA_NUMBER - 1)) {
        if (!cJSON_IsNumber(only)) {
            snprintf(err, errlen, "expects number, got %s", only->string ? only->string : "non-number");
            return false;
        }
        char num[40];
        /* %g 去掉冗余零：60 → "60"，0.6 → "0.6"，180 → "180" */
        snprintf(num, sizeof(num), "%g", only->valuedouble);
        cJSON_AddStringToObject(payload, "data", num);
        return true;
    }

    if (kind == (CMD_DATA_STRING - 1)) {
        if (cJSON_IsString(only) && only->valuestring) {
            cJSON_AddStringToObject(payload, "data", only->valuestring);
            return true;
        }
        if (cJSON_IsBool(only)) {
            cJSON_AddStringToObject(payload, "data", cJSON_IsTrue(only) ? "true" : "false");
            return true;
        }
        /* 数值也允许（有些 STRING 型 handler 收数字模式，如 set_rotation "180"） */
        if (cJSON_IsNumber(only)) {
            char num[40];
            snprintf(num, sizeof(num), "%g", only->valuedouble);
            cJSON_AddStringToObject(payload, "data", num);
            return true;
        }
        snprintf(err, errlen, "expects string, got unsupported type");
        return false;
    }

    /* JSON：整串透传（sd_write 的 path+content、show_card、tts_subtitle） */
    char *s = cJSON_PrintUnformatted(params);
    if (!s) {
        snprintf(err, errlen, "encode failed");
        return false;
    }
    cJSON_AddStringToObject(payload, "data", s);
    cJSON_free(s);
    return true;
}

/* ============================================================
 *  核心：执行一条指令
 * ============================================================ */
static int exec_command(lua_State *L, const char *id, cJSON *params)
{
    const command_entry_t *cmd = find_cmd(id);
    if (!cmd) {
        lua_pushboolean(L, 0);
        lua_pushfstring(L, "unknown command: %s (see device.list())", id);
        return 2;
    }
    uint8_t cmd_level = command_entry_level(cmd);
    if ((int)cmd_level > s_level) {
        lua_pushboolean(L, 0);
        lua_pushfstring(L, "%s needs level %d, current level %d",
                        id, (int)cmd_level, s_level);
        return 2;
    }

    int ridx = res_index(cmd->resource);
    if (ridx >= 0) {
        const char *holder = res_conflict(ridx, s_owner);
        if (holder) {
            lua_pushboolean(L, 0);
            lua_pushfstring(L, "%s busy (held by %s)", cmd->resource, holder);
            return 2;
        }
    }

    cJSON *payload = cJSON_CreateObject();
    if (!payload) {
        lua_pushboolean(L, 0);
        lua_pushstring(L, "out of memory");
        return 2;
    }
    cJSON_AddStringToObject(payload, "type", "instruct");
    cJSON_AddStringToObject(payload, "command_id", id);

    /* 按条目声明的形态编码参数；不一致就报错，不猜 */
    char errbuf[96] = {0};
    if (!add_params_as_data(payload, params, command_entry_data_kind(cmd),
                            errbuf, sizeof(errbuf))) {
        cJSON_Delete(payload);
        lua_pushboolean(L, 0);
        lua_pushfstring(L, "%s %s", id, errbuf);
        return 2;
    }

    esp_err_t err = commands_dispatch("instruct", id, payload);
    cJSON_Delete(payload);

    if (err != ESP_OK) {
        lua_pushboolean(L, 0);
        lua_pushfstring(L, "dispatch failed: %s", esp_err_to_name(err));
        return 2;
    }
    lua_pushboolean(L, 1);
    return 1;
}

static int l_command(lua_State *L)
{
    const char *id = luaL_checkstring(L, 1);
    cJSON *params = NULL;
    if (lua_gettop(L) >= 2 && lua_istable(L, 2)) {
        params = table_to_json(L, 2, 0);
    } else if (lua_gettop(L) >= 2 && lua_isstring(L, 2)) {
        /* 裸字符串：device.command("sd_list", "/sdcard") */
        params = cJSON_CreateString(lua_tostring(L, 2));
    } else if (lua_gettop(L) >= 2 && lua_isnumber(L, 2)) {
        /* 裸数值：device.command("set_volume", 60) */
        params = cJSON_CreateNumber((double)lua_tonumber(L, 2));
    } else if (lua_gettop(L) >= 2 && lua_isboolean(L, 2)) {
        params = cJSON_CreateBool(lua_toboolean(L, 2));
    }
    int n = exec_command(L, id, params);
    if (params) cJSON_Delete(params);
    return n;
}

static int l_noarg(lua_State *L)
{
    const char *id = lua_tostring(L, lua_upvalueindex(1));
    return exec_command(L, id, NULL);
}

static void reg_noarg(lua_State *L, const char *lua_name, const char *cmd_id)
{
    lua_pushstring(L, cmd_id);
    lua_pushcclosure(L, l_noarg, 1);
    lua_setfield(L, -2, lua_name);
}

/* device.volume(v) —— 字段名对齐 C 侧 handler: volume */
static int l_volume(lua_State *L)
{
    int v = (int)luaL_checkinteger(L, 1);
    if (v < 0) v = 0;
    if (v > 100) v = 100;
    cJSON *p = cJSON_CreateObject();
    cJSON_AddNumberToObject(p, "volume", v);
    int n = exec_command(L, "set_volume", p);
    cJSON_Delete(p);
    return n;
}

/* device.emotion("快乐") —— 立即切换表情 */
static int l_emotion(lua_State *L)
{
    const char *name = luaL_checkstring(L, 1);
    cJSON *p = cJSON_CreateObject();
    cJSON_AddStringToObject(p, "emotion", name);
    int n = exec_command(L, "set_emotion", p);
    cJSON_Delete(p);
    return n;
}

/* device.brightness(v) —— 字段名对齐: brightness */
static int l_brightness(lua_State *L)
{
    int v = (int)luaL_checkinteger(L, 1);
    if (v < 0) v = 0;
    if (v > 100) v = 100;
    cJSON *p = cJSON_CreateObject();
    cJSON_AddNumberToObject(p, "brightness", v);
    int n = exec_command(L, "set_brightness", p);
    cJSON_Delete(p);
    return n;
}

/* device.write_file(path, content) —— 对齐 sd_write: path / content */
static int l_write_file(lua_State *L)
{
    const char *path = luaL_checkstring(L, 1);
    const char *content = luaL_checkstring(L, 2);
    cJSON *p = cJSON_CreateObject();
    cJSON_AddStringToObject(p, "path", path);
    cJSON_AddStringToObject(p, "content", content);
    int n = exec_command(L, "sd_write", p);
    cJSON_Delete(p);
    return n;
}

/* device.card(tbl) —— 对齐 show_card: card */
static int l_card(lua_State *L)
{
    luaL_checktype(L, 1, LUA_TTABLE);
    cJSON *card = table_to_json(L, 1, 0);
    if (!card) {
        lua_pushboolean(L, 0);
        lua_pushstring(L, "card must be a table");
        return 2;
    }
    cJSON *p = cJSON_CreateObject();
    cJSON_AddItemToObject(p, "card", card);
    int n = exec_command(L, "show_card", p);
    cJSON_Delete(p);
    return n;
}

/* device.list()：直接遍历固件注册表，没有第二份清单 */
static void list_entry_cb(const command_entry_t *e, void *ctx)
{
    lua_State *L = (lua_State *)ctx;
    if (!e->command_id) return;  /* 只列可寻址的指令 */

    uint8_t lv = command_entry_level(e);
    lua_newtable(L);
    lua_pushinteger(L, lv);
    lua_setfield(L, -2, "level");
    /* 参数形态给个可读名字，脚本作者照这个传参就不会撞到参数不匹配报错 */
    static const char *k_kind_names[] = {"none", "number", "string", "json"};
    uint8_t dk = command_entry_data_kind(e);
    lua_pushstring(L, (dk < 4) ? k_kind_names[dk] : "none");
    lua_setfield(L, -2, "param");
    if (e->resource) {
        lua_pushstring(L, e->resource);
        lua_setfield(L, -2, "resource");
    }
    if (e->description) {
        lua_pushstring(L, e->description);
        lua_setfield(L, -2, "desc");
    }
    lua_pushboolean(L, ((int)lv <= s_level) ? 1 : 0);
    lua_setfield(L, -2, "allowed");
    lua_setfield(L, -2, e->command_id);
}

static int l_list(lua_State *L)
{
    lua_newtable(L);
    command_registry_foreach(DEV_CMD_TYPE, list_entry_cb, L);
    return 1;
}

/* ============================================================
 *  订阅 / 事件分发
 * ============================================================ */
static int l_on(lua_State *L)
{
    const char *key = luaL_checkstring(L, 1);
    luaL_checktype(L, 2, LUA_TFUNCTION);

    for (int i = 0; i < DEV_SUB_MAX; i++) {
        if (s_subs[i].used && strcmp(s_subs[i].key, key) == 0) {
            luaL_unref(L, LUA_REGISTRYINDEX, s_subs[i].ref);
            lua_pushvalue(L, 2);
            s_subs[i].ref = luaL_ref(L, LUA_REGISTRYINDEX);
            lua_pushboolean(L, 1);
            return 1;
        }
    }
    for (int i = 0; i < DEV_SUB_MAX; i++) {
        if (!s_subs[i].used) {
            strncpy(s_subs[i].key, key, sizeof(s_subs[i].key) - 1);
            s_subs[i].key[sizeof(s_subs[i].key) - 1] = '\0';
            lua_pushvalue(L, 2);
            s_subs[i].ref = luaL_ref(L, LUA_REGISTRYINDEX);
            s_subs[i].used = true;
            lua_pushboolean(L, 1);
            return 1;
        }
    }
    lua_pushboolean(L, 0);
    lua_pushfstring(L, "too many subscriptions (max %d)", DEV_SUB_MAX);
    return 2;
}

static int l_off(lua_State *L)
{
    const char *key = luaL_checkstring(L, 1);
    for (int i = 0; i < DEV_SUB_MAX; i++) {
        if (s_subs[i].used && strcmp(s_subs[i].key, key) == 0) {
            luaL_unref(L, LUA_REGISTRYINDEX, s_subs[i].ref);
            s_subs[i].used = false;
            s_subs[i].key[0] = '\0';
            lua_pushboolean(L, 1);
            return 1;
        }
    }
    lua_pushboolean(L, 0);
    return 1;
}

static bool q_pop(dev_ev_t *out)
{
    bool got = false;
    taskENTER_CRITICAL(&s_q_mux);
    if (s_q_count > 0) {
        *out = s_q[s_q_head];
        s_q_head = (s_q_head + 1) % DEVQ_DEPTH;
        s_q_count--;
        got = true;
    }
    taskEXIT_CRITICAL(&s_q_mux);
    return got;
}

static int l_poll(lua_State *L)
{
    int handled = 0;
    if (s_poll_depth > 2) {
        lua_pushinteger(L, 0);
        return 1;
    }
    s_poll_depth++;

    dev_ev_t ev;
    while (q_pop(&ev)) {
        for (int i = 0; i < DEV_SUB_MAX; i++) {
            if (!s_subs[i].used) continue;
            if (strcmp(s_subs[i].key, ev.id) != 0
                && strcmp(s_subs[i].key, ev.type) != 0
                && strcmp(s_subs[i].key, "*") != 0) {
                continue;
            }
            lua_rawgeti(L, LUA_REGISTRYINDEX, s_subs[i].ref);
            lua_pushstring(L, ev.id);
            if (ev.data[0]) {
                /* data 原样给脚本（通常是 JSON 字符串，需要时用 json.decode）。
                   这里不自动解析：解析失败给 nil 会把「格式不对」掩盖成「没数据」。 */
                lua_pushstring(L, ev.data);
            } else {
                lua_pushnil(L);
            }
            if (lua_pcall(L, 2, 0, 0) != LUA_OK) {
                ESP_LOGW(TAG, "handler %s failed: %s", ev.id, lua_tostring(L, -1));
                lua_pop(L, 1);
            }
            handled++;
        }
    }

    s_poll_depth--;
    lua_pushinteger(L, handled);
    return 1;
}

/* device.wait(ms)：分发事件 + 让出 CPU + 顺延脚本超时预算（常驻脚本靠它活着） */
static int l_wait(lua_State *L)
{
    int ms = (int)luaL_optinteger(L, 1, 100);
    if (ms < 10) ms = 10;
    if (ms > 5000) ms = 5000;

    l_poll(L);
    lua_pop(L, 1);

    lua_runtime_extend_deadline(L, (int64_t)ms + 3000);
    vTaskDelay(pdMS_TO_TICKS(ms));

    lua_pushboolean(L, s_stop_req ? 0 : 1);
    return 1;
}

/* ============================================================
 *  等级 / 资源 / 状态
 * ============================================================ */
static int l_get_level(lua_State *L)
{
    lua_pushinteger(L, s_level);
    return 1;
}

/* 提权授权位：只能由**外部**（服务端指令 / 用户按键确认）置位，
 * 脚本自己调 set_level 的时候它必须是 false。
 *
 * 【为什么必须有这一位】如果脚本能随便 device.set_level(2)，那 cap 栅栏
 * 的效果就是「要拿权限先喊一声 set_level(2)」——等于没拦。等级系统真正
 * 的价值是「用户/服务端决定让不让这个脚本动设备」，这个决定权不能在
 * 脚本手里。授权位在每次脚本启动时清零，只对本次运行有效。 */
static volatile bool s_level_grant = false;

/* 外部提权入口：由指令（服务端下发）或用户按键调用 */
void lua_module_device_grant_level(int level)
{
    if (level < LUA_DEV_LEVEL_READONLY) level = LUA_DEV_LEVEL_READONLY;
    if (level > LUA_DEV_LEVEL_TRUSTED) level = LUA_DEV_LEVEL_TRUSTED;
    s_level_grant = true;
    s_level = level;
    dev_level_save(level);
    ESP_LOGI(TAG, "capability level -> %d (外部授权)", level);
}

static int l_set_level(lua_State *L)
{
    int lv = (int)luaL_checkinteger(L, 1);
    if (lv < LUA_DEV_LEVEL_READONLY) lv = LUA_DEV_LEVEL_READONLY;
    if (lv > LUA_DEV_LEVEL_TRUSTED) lv = LUA_DEV_LEVEL_TRUSTED;

    /* 降级：脚本可以主动放弃权限（安全方向，随时允许） */
    if (lv <= s_level) {
        s_level = lv;
        dev_level_save(lv);
        ESP_LOGI(TAG, "capability level -> %d (脚本自主降级)", lv);
        lua_pushboolean(L, 1);
        return 1;
    }

    /* 提权：必须等外部授权。返回错误让脚本作者看见，而不是静默不生效 */
    if (!s_level_grant) {
        lua_pushboolean(L, 0);
        lua_pushfstring(L,
            "level %d needs user/server authorization; "
            "current %d. Ask the user to enable it (device level command), "
            "脚本不能自行提权", lv, s_level);
        return 2;
    }
    s_level = lv;
    dev_level_save(lv);
    ESP_LOGI(TAG, "capability level -> %d (已授权范围内)", lv);
    lua_pushboolean(L, 1);
    return 1;
}

static int l_claim(lua_State *L)
{
    const char *res = luaL_checkstring(L, 1);
    int ttl_ms = (int)luaL_optinteger(L, 2, 60000);
    int idx = res_index(res);
    if (idx < 0) {
        lua_pushboolean(L, 0);
        lua_pushfstring(L, "unknown resource: %s", res);
        return 2;
    }
    const char *holder = res_claim(idx, s_owner, (int64_t)ttl_ms * 1000);
    if (holder) {
        lua_pushboolean(L, 0);
        lua_pushstring(L, holder);
        return 2;
    }
    lua_pushboolean(L, 1);
    return 1;
}

static int l_release(lua_State *L)
{
    const char *res = luaL_checkstring(L, 1);
    int idx = res_index(res);
    if (idx >= 0) res_release(idx, s_owner);
    lua_pushboolean(L, idx >= 0);
    return 1;
}

static int l_resources(lua_State *L)
{
    int64_t now = esp_timer_get_time();
    lua_newtable(L);
    for (int i = 0; i < DEV_RES_MAX; i++) {
        lua_newtable(L);
        bool held = s_res[i].expire_us > now && s_res[i].owner[0] != '\0';
        lua_pushboolean(L, held ? 1 : 0);
        lua_setfield(L, -2, "held");
        if (held) {
            lua_pushstring(L, s_res[i].owner);
            lua_setfield(L, -2, "owner");
            lua_pushinteger(L, (lua_Integer)((s_res[i].expire_us - now) / 1000));
            lua_setfield(L, -2, "ttl_ms");
        }
        lua_setfield(L, -2, k_res_names[i]);
    }
    return 1;
}

static int l_stopping(lua_State *L)
{
    lua_pushboolean(L, s_stop_req ? 1 : 0);
    return 1;
}

static int l_name(lua_State *L)
{
    const char *n = luaL_checkstring(L, 1);
    strncpy(s_owner, n, sizeof(s_owner) - 1);
    s_owner[sizeof(s_owner) - 1] = '\0';
    lua_pushboolean(L, 1);
    return 1;
}

/* ============================================================
 *  模块入口
 * ============================================================ */
int luaopen_lua_module_device(lua_State *L)
{
    s_L = L;
    s_stop_req = false;
    /* 授权位每次加载模块清零：授权只对"已被授权的那次运行"有效，
     * 下一个脚本必须重新获得授权，否则等于一次提权永久解放所有后续脚本。 */
    s_level_grant = false;

    /* 订阅表跨 state 失效：s_subs 是静态表，但每个脚本运行都会新建 lua_State
     * （lua_runtime_new_state → luaL_dofile → lua_close），ref 是**那个 state**
     * registry 里的下标。旧脚本关掉后 ref 就成了野值——新脚本调 poll() 时
     * 用新 L 去 lua_rawgeti 旧 ref，会取到新 state 里恰好同下标的任意对象，
     * pcall 保护下不会崩，但会「调错函数」或刷 "attempt to call a number value"。
     * 因此每次加载模块时清空订阅表：新脚本从零订阅，旧回调不再被引用。
     * 注意这里**不能** luaL_unref 旧 ref（旧 L 已关闭，动它就是 use-after-free），
     * 直接清表即可——旧 state 的内存已随 lua_close 释放。 */
    memset(s_subs, 0, sizeof(s_subs));

    /* 每个 Lua 状态一个唯一 owner（同一毫秒启动两个也不会撞：加序号） */
    {
        static unsigned s_seq;
        snprintf(s_owner, sizeof(s_owner), "lua-%06u",
                 (unsigned)((esp_timer_get_time() / 1000) & 0xFFFFFu) + (s_seq++ & 7u));
    }

    dev_level_load();
    // register_lua_daemon_commands 已改到 register_lua_commands() 开机注册，
    // 这里不再重复（command_registry_add 会查重，但不该依赖这个兵保险）。

    lua_newtable(L);

    lua_pushcfunction(L, l_command);    lua_setfield(L, -2, "command");
    lua_pushcfunction(L, l_list);       lua_setfield(L, -2, "list");
    lua_pushcfunction(L, l_on);         lua_setfield(L, -2, "on");
    lua_pushcfunction(L, l_off);        lua_setfield(L, -2, "off");
    lua_pushcfunction(L, l_poll);       lua_setfield(L, -2, "poll");
    lua_pushcfunction(L, l_wait);       lua_setfield(L, -2, "wait");
    lua_pushcfunction(L, l_get_level);  lua_setfield(L, -2, "level");
    lua_pushcfunction(L, l_set_level);  lua_setfield(L, -2, "set_level");
    lua_pushcfunction(L, l_claim);      lua_setfield(L, -2, "claim");
    lua_pushcfunction(L, l_release);    lua_setfield(L, -2, "release");
    lua_pushcfunction(L, l_resources);  lua_setfield(L, -2, "resources");
    lua_pushcfunction(L, l_stopping);   lua_setfield(L, -2, "stopping");
    lua_pushcfunction(L, l_name);       lua_setfield(L, -2, "name");

    /* 带参数的常用封装（字段名已与 C handler 对齐） */
    lua_pushcfunction(L, l_volume);     lua_setfield(L, -2, "volume");
    lua_pushcfunction(L, l_brightness); lua_setfield(L, -2, "brightness");
    lua_pushcfunction(L, l_write_file); lua_setfield(L, -2, "write_file");
    lua_pushcfunction(L, l_card);       lua_setfield(L, -2, "card");
    lua_pushcfunction(L, l_emotion);    lua_setfield(L, -2, "emotion");

    /* 无参封装：内部走同一套等级/资源检查 */
    reg_noarg(L, "volume_up",        "add_volume");
    reg_noarg(L, "volume_down",      "subtract_volume");
    reg_noarg(L, "get_volume",       "get_volume");
    reg_noarg(L, "battery",          "get_battery");
    reg_noarg(L, "get_brightness",   "get_brightness");
    reg_noarg(L, "screen_on",        "screen_on");
    reg_noarg(L, "screen_off",       "screen_off");
    reg_noarg(L, "get_ip",           "get_ip");
    reg_noarg(L, "list_files",       "sd_list");
    reg_noarg(L, "clear_screen",     "clear_screen");
    reg_noarg(L, "refresh_launcher", "refresh_launcher");
    reg_noarg(L, "restart",          "restart");
    reg_noarg(L, "stop_music",       "stop_music");

    ESP_LOGI(TAG, "device module ready: %d commands, level=%d",
             dev_command_count(), s_level);
    return 1;
}

/* ============================================================
 *  C 侧接口
 * ============================================================ */
void lua_module_device_dispatch_event(const char *type, const char *command_id,
                                      const void *json)
{
    if (!type || !command_id) return;
    if (s_q_count >= DEVQ_DEPTH) return;

    dev_ev_t ev;
    memset(&ev, 0, sizeof(ev));
    strncpy(ev.type, type, sizeof(ev.type) - 1);
    strncpy(ev.id, command_id, sizeof(ev.id) - 1);

    if (json) {
        const cJSON *root = (const cJSON *)json;
        const cJSON *data = cJSON_GetObjectItem(root, "data");
        if (data) {
            if (cJSON_IsString(data) && data->valuestring) {
                strncpy(ev.data, data->valuestring, sizeof(ev.data) - 1);
            } else {
                char *s = cJSON_PrintUnformatted(data);
                if (s) {
                    strncpy(ev.data, s, sizeof(ev.data) - 1);
                    cJSON_free(s);
                }
            }
        }
    }

    taskENTER_CRITICAL(&s_q_mux);
    s_q[s_q_tail] = ev;
    s_q_tail = (s_q_tail + 1) % DEVQ_DEPTH;
    s_q_count++;
    taskEXIT_CRITICAL(&s_q_mux);
}

void lua_module_device_request_stop(void)
{
    s_stop_req = true;
}

void lua_module_device_clear_stop(void)
{
    s_stop_req = false;
}