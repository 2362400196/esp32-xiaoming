/**
 * lua_module_ai.c
 * Lua ai 模块 — 设备脚本调用服务端 AI 能力的 WS 指令桥
 *
 * 通路：Lua → websocket_send_text(lua_ai_request) → 服务端处理
 *       → 服务端下发 instruct lua_ai_response{req_id,...} → 命令注册表
 *       → lua_ai_on_response() 唤醒阻塞中的 Lua。
 *
 *   ai.tts("文本")                    服务端 TTS 播报（复用正常播报通路），立即返回
 *   ans = ai.ask("问题"[, opts])      服务端 LLM 补全，返回文本；失败返回 nil, errmsg
 *                                     opts: {system="...", timeout=15000}
 *   res = ai.call(tool, params[, opts])  调用服务端插件工具（天气/微信/记忆…），
 *                                     params 为 table（转 JSON），返回结果文本
 *   text = ai.listen([opts])          开麦录音 → 服务端 ASR 识别，返回所说文本
 *                                     opts: {timeout=12000}（最长等 30s）
 *
 * 约束：
 *  - 同一时刻只允许一个 in-flight ask（互斥锁串行），并发请求直接报错。
 *  - ask 阻塞前会顺延脚本超时预算（lua_runtime_extend_deadline），
 *    避免脚本 3 秒硬超时把等待中的调用误杀。
 *  - 携带 req_id 配对：超时后的迟到响应会被丢弃，不会污染下一次请求。
 */
#include "lua_module_ai.h"

#include "lauxlib.h"
#include "esp_log.h"
#include "esp_err.h"
#include "esp_timer.h"

#include "lua_runtime.h"   /* lua_runtime_extend_deadline */
#include "lua_module_json.h"  /* lua_json_to_cjson */

#include "freertos/FreeRTOS.h"
#include "freertos/semphr.h"

#include <string.h>
#include <stdint.h>

/* websocket 发送接口（main/websocket.c） */
extern esp_err_t websocket_send_text(const char *text);

static const char *TAG = "lua_ai";

#define AI_RESP_MAX      4096    /* ask 响应文本缓冲 */
#define AI_TIMEOUT_MAX   60000   /* 单次 ask 最长等待 60s */
#define AI_TIMEOUT_MIN   1000

static SemaphoreHandle_t s_ai_mutex;   /* in-flight 请求串行化 */
static SemaphoreHandle_t s_ai_sem;     /* 响应到达信号 */
static char s_ai_resp[AI_RESP_MAX];    /* 响应文本或错误信息 */
static bool s_ai_ok;                   /* 本次响应是否成功 */
static volatile uint32_t s_ai_req_seq; /* 请求序号（也是当前期望的 req_id） */

static void lua_ai_ensure_init(void)
{
    if (s_ai_mutex && s_ai_sem) {
        return;
    }
    /* 仅注册/建状态阶段会走到这里，实际并发概率极低；锁损坏风险可接受 */
    if (!s_ai_mutex) {
        s_ai_mutex = xSemaphoreCreateMutex();
    }
    if (!s_ai_sem) {
        s_ai_sem = xSemaphoreCreateBinary();
    }
}

/* 组装并发送 lua_ai_request 指令。成功返回 ESP_OK。
 * params 非空时挂到请求里（所有权转移给 root，调用方不得再 Delete）。
 * timeout_ms > 0 时作为 timeout 字段下发（服务端据此放宽听写兜底）。 */
static esp_err_t lua_ai_send_request_ex(const char *op, uint32_t req_id,
                                        const char *text, const char *system_prompt,
                                        cJSON *params, int timeout_ms)
{
    cJSON *root = cJSON_CreateObject();
    if (!root) {
        if (params) cJSON_Delete(params);
        return ESP_ERR_NO_MEM;
    }
    cJSON_AddStringToObject(root, "type", "instruct");
    cJSON_AddStringToObject(root, "command_id", "lua_ai_request");
    cJSON_AddNumberToObject(root, "req_id", (double)req_id);
    cJSON_AddStringToObject(root, "op", op);
    cJSON_AddStringToObject(root, "text", text ? text : "");
    if (system_prompt && system_prompt[0]) {
        cJSON_AddStringToObject(root, "system_prompt", system_prompt);
    }
    if (params) {
        cJSON_AddItemToObject(root, "params", params);
    }
    if (timeout_ms > 0) {
        cJSON_AddNumberToObject(root, "timeout", (double)timeout_ms);
    }
    char *body = cJSON_PrintUnformatted(root);
    cJSON_Delete(root);
    if (!body) {
        return ESP_ERR_NO_MEM;
    }
    esp_err_t err = websocket_send_text(body);
    cJSON_free(body);
    if (err != ESP_OK) {
        ESP_LOGW(TAG, "lua_ai_request 发送失败: %s", esp_err_to_name(err));
    }
    return err;
}

/* 兼容旧签名 */
static esp_err_t lua_ai_send_request(const char *op, uint32_t req_id,
                                     const char *text, const char *system_prompt)
{
    return lua_ai_send_request_ex(op, req_id, text, system_prompt, NULL, 0);
}

/* ── 阻塞请求共用逻辑 ──────────────────────────────────────────
 * ai.ask / ai.call / ai.listen 共用：互斥串行 + req_id 配对 +
 * 信号量等待 + 超时预算顺延。 */

/* 开始一次阻塞请求：拿互斥锁、清残留信号量、顺延脚本超时预算。
 * 返回本次 req_id；失败（并发冲突）返回 0（已压入 lua error 或由调用方处理）。 */
static uint32_t ai_blocking_begin(lua_State *L, int timeout_ms)
{
    lua_ai_ensure_init();
    if (xSemaphoreTake(s_ai_mutex, 0) != pdTRUE) {
        luaL_error(L, "ai: another request in flight");
        return 0;
    }
    /* 阻塞前顺延超时预算：等待时长 + 3s 余量 */
    lua_runtime_extend_deadline(L, timeout_ms + 3000);
    s_ai_ok = false;
    s_ai_resp[0] = '\0';
    /* 清掉可能残留的预挂信号量（上一轮超时后的迟到回执）
     * ——否则 take() 立即返回陈旧结果 */
    xSemaphoreTake(s_ai_sem, 0);
    return ++s_ai_req_seq;
}

/* 等待响应并压栈结果（内部释放互斥锁）。
 * 返回压栈个数：1 = 成功文本；2 = nil + errmsg。 */
static int ai_blocking_wait(lua_State *L, int timeout_ms)
{
    bool got = xSemaphoreTake(s_ai_sem, pdMS_TO_TICKS(timeout_ms)) == pdTRUE;
    xSemaphoreGive(s_ai_mutex);
    if (!got) {
        lua_pushnil(L);
        lua_pushstring(L, "timeout");
        return 2;
    }
    if (!s_ai_ok) {
        lua_pushnil(L);
        lua_pushstring(L, s_ai_resp[0] ? s_ai_resp : "server error");
        return 2;
    }
    lua_pushstring(L, s_ai_resp);
    return 1;
}

/* 从 opts table 读 timeout 字段（缺省/非法用默认值），并夹紧到 [min,max] */
static int ai_get_timeout(lua_State *L, int idx, int def, int min, int max)
{
    int timeout_ms = def;
    if (lua_istable(L, idx)) {
        lua_getfield(L, idx, "timeout");
        if (lua_isnumber(L, -1)) {
            timeout_ms = (int)lua_tointeger(L, -1);
        }
        lua_pop(L, 1);
    }
    if (timeout_ms < min) timeout_ms = min;
    if (timeout_ms > max) timeout_ms = max;
    return timeout_ms;
}

/* ── ai.tts(text) ──────────────────────────────────────────────
 * 服务端 TTS 播报（复用正常播报通路，含打断/播放完成回报），立即返回。
 * 返回 true 表示请求已提交；设备未连网/发送失败返回 false。 */
static int l_ai_tts(lua_State *L)
{
    const char *text = luaL_checkstring(L, 1);
    if (!text[0]) {
        lua_pushboolean(L, 0);
        return 1;
    }
    lua_ai_ensure_init();
    esp_err_t err = lua_ai_send_request("tts", 0, text, NULL);
    lua_pushboolean(L, err == ESP_OK);
    return 1;
}

/* ── ai.ask(text[, opts]) ──────────────────────────────────────
 * opts: {system="...", timeout=15000}
 * 成功返回应答文本；失败返回 nil, errmsg（timeout / busy / 服务端错误）。 */
static int l_ai_ask(lua_State *L)
{
    const char *text = luaL_checkstring(L, 1);
    if (!text[0]) {
        lua_pushnil(L);
        lua_pushstring(L, "empty text");
        return 2;
    }

    char system_buf[256] = {0};
    if (lua_istable(L, 2)) {
        lua_getfield(L, 2, "system");
        if (lua_isstring(L, -1)) {
            /* 值还在栈上时立刻拷贝，pop 后指针失效 */
            const char *sys = lua_tostring(L, -1);
            strncpy(system_buf, sys, sizeof(system_buf) - 1);
        }
        lua_pop(L, 1);
    }
    int timeout_ms = ai_get_timeout(L, 2, 15000, AI_TIMEOUT_MIN, AI_TIMEOUT_MAX);

    uint32_t req_id = ai_blocking_begin(L, timeout_ms);
    if (req_id == 0) {
        return 2;   /* luaL_error 已 longjmp，这里防御性返回 */
    }

    esp_err_t err = lua_ai_send_request("ask", req_id, text, system_buf);
    if (err != ESP_OK) {
        xSemaphoreGive(s_ai_mutex);
        lua_pushnil(L);
        lua_pushstring(L, "send failed (offline?)");
        return 2;
    }
    return ai_blocking_wait(L, timeout_ms);
}

/* ── ai.call(tool[, params][, opts]) ───────────────────────────
 * 调用服务端插件工具（与 LLM 使用的工具同一套：天气/微信/记忆/音乐…）。
 * params: 参数 table（转 JSON），可为 nil。
 * opts: {timeout=30000}
 * 成功返回工具结果文本（服务端最长回传 3500 字节）；失败返回 nil, errmsg。 */
static int l_ai_call(lua_State *L)
{
    const char *tool = luaL_checkstring(L, 1);
    if (!tool[0]) {
        lua_pushnil(L);
        lua_pushstring(L, "empty tool name");
        return 2;
    }

    int timeout_ms = AI_TIMEOUT_MAX;
    int params_idx = 0;
    if (lua_gettop(L) >= 2 && !lua_isnil(L, 2)) {
        if (lua_istable(L, 2)) {
            params_idx = 2;
        } else {
            return luaL_error(L, "ai.call: params must be a table");
        }
    }
    if (lua_istable(L, 3)) {
        timeout_ms = ai_get_timeout(L, 3, 30000, AI_TIMEOUT_MIN, AI_TIMEOUT_MAX);
    }

    uint32_t req_id = ai_blocking_begin(L, timeout_ms);
    if (req_id == 0) {
        return 2;
    }

    /* params table → cJSON（失败时传 NULL，服务端按 {} 处理） */
    cJSON *params = NULL;
    if (params_idx) {
        params = lua_json_to_cjson(L, params_idx);
    }

    esp_err_t err = lua_ai_send_request_ex("tool", req_id, tool, NULL, params, 0);
    if (err != ESP_OK) {
        xSemaphoreGive(s_ai_mutex);
        lua_pushnil(L);
        lua_pushstring(L, "send failed (offline?)");
        return 2;
    }
    return ai_blocking_wait(L, timeout_ms);
}

/* ── ai.listen([opts]) ─────────────────────────────────────────
 * 开麦录音 → 服务端 ASR 流式识别 → VAD 断句后返回所说文本。
 * 复用对话录音通路（服务端 iat_start 开麦 / watchdog 兜底）。
 * opts: {timeout=12000} 等待上限（含说话时间），最长 30s。
 * 成功返回识别文本（无人说话返回空串）；失败返回 nil, errmsg。 */
static int l_ai_listen(lua_State *L)
{
    int timeout_ms = ai_get_timeout(L, 1, 12000, 3000, 30000);

    uint32_t req_id = ai_blocking_begin(L, timeout_ms);
    if (req_id == 0) {
        return 2;
    }

    esp_err_t err = lua_ai_send_request_ex("listen", req_id, "", NULL, NULL, timeout_ms);
    if (err != ESP_OK) {
        xSemaphoreGive(s_ai_mutex);
        lua_pushnil(L);
        lua_pushstring(L, "send failed (offline?)");
        return 2;
    }
    return ai_blocking_wait(L, timeout_ms + 5000);
}

/* 服务端响应回调（WS 接收任务上下文，不能阻塞） */
void lua_ai_on_response(cJSON *json)
{
    if (!s_ai_mutex || !s_ai_sem) {
        return;
    }
    cJSON *req_id = cJSON_GetObjectItem(json, "req_id");
    if (!req_id || !cJSON_IsNumber(req_id)) {
        return;
    }
    if ((uint32_t)req_id->valuedouble == 0) {
        return;   /* tts 是 fire-and-forget，无人等待：不消费信号量 */
    }
    if ((uint32_t)req_id->valuedouble != s_ai_req_seq) {
        return;   /* 超时后的迟到响应：丢弃 */
    }
    cJSON *ok = cJSON_GetObjectItem(json, "ok");
    cJSON *text = cJSON_GetObjectItem(json, "text");
    cJSON *err = cJSON_GetObjectItem(json, "error");
    const char *payload = "";
    if (text && cJSON_IsString(text)) {
        payload = text->valuestring;
    } else if (err && cJSON_IsString(err)) {
        payload = err->valuestring;
    }
    strncpy(s_ai_resp, payload, sizeof(s_ai_resp) - 1);
    s_ai_resp[sizeof(s_ai_resp) - 1] = '\0';
    s_ai_ok = ok && cJSON_IsTrue(ok);
    xSemaphoreGive(s_ai_sem);
}

int luaopen_ai(lua_State *L)
{
    lua_ai_ensure_init();
    lua_newtable(L);
    lua_pushcfunction(L, l_ai_tts);
    lua_setfield(L, -2, "tts");
    lua_pushcfunction(L, l_ai_ask);
    lua_setfield(L, -2, "ask");
    lua_pushcfunction(L, l_ai_call);
    lua_setfield(L, -2, "call");
    lua_pushcfunction(L, l_ai_listen);
    lua_setfield(L, -2, "listen");
    return 1;
}
