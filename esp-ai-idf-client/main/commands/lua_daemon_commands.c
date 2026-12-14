/**
 * lua_daemon_commands.c - 常驻 Lua 脚本管理指令
 *
 * 解决「脚本只能在 launcher 里点开跑、跑几秒就被硬超时杀掉」的问题。
 * 常驻脚本（环境监测、按键宏、定时播报）需要长期活着，且不能占着
 * websocket/主任务。
 *
 * 做法：把脚本放到**独立 task** 里执行，与 ws 任务解耦：
 *   daemon_start  起 task 执行 execute_lua_file；脚本内部自己
 *                 while + device.wait() 维持常驻（device.wait 会顺延超时预算）
 *   daemon_stop   置停止位（lua_module_device_request_stop）让脚本优雅退出，
 *                 超时仍在跑就强制删 task
 *   daemon_list   列出当前常驻项（名字/状态/路径）
 *
 * 为什么复用 execute_lua_file：读文件、错误上报、stop 联动它都处理好了，
 * 另开一条执行路径等于把边界情况重写一遍。
 *
 * idf.py reconfigure（或改动 CMakeLists）才会被收集。
 */
#include <stdio.h>
#include <string.h>

#include "cJSON.h"
#include "esp_err.h"
#include "esp_log.h"
#include "freertos/FreeRTOS.h"
#include "freertos/task.h"

#include "command_registry.h"
#include "lua_module_device.h"

static const char *TAG = "lua_daemon";

#define DAEMON_MAX          4
#define DAEMON_NAME_MAX     24
#define DAEMON_PATH_MAX     96
#define DAEMON_STOP_WAIT_MS 3000
#define DAEMON_TASK_STACK   12288

typedef struct {
    bool used;
    volatile bool running;
    char name[DAEMON_NAME_MAX];
    char path[DAEMON_PATH_MAX];
    TaskHandle_t task;
} daemon_slot_t;

static daemon_slot_t s_slots[DAEMON_MAX];

static const char *json_str(cJSON *root, const char *key)
{
    cJSON *v = cJSON_GetObjectItem(root, key);
    if (v && cJSON_IsString(v) && v->valuestring) return v->valuestring;
    return NULL;
}

/* 取脚本路径：兼容 path / file 两种字段名 */
static const char *req_path(cJSON *root)
{
    const char *p = json_str(root, "path");
    if (!p) p = json_str(root, "file");
    return p;
}

/* 把 {"data": "..."} 或 {"data": {...}} 统一成可读的 cJSON 根。
   返回值若不是 json 本身，调用方负责删除。 */
static cJSON *unwrap_data(cJSON *json)
{
    cJSON *data = cJSON_GetObjectItem(json, "data");
    if (!data) return json;
    if (cJSON_IsString(data) && data->valuestring) {
        cJSON *parsed = cJSON_Parse(data->valuestring);
        return parsed ? parsed : json;
    }
    if (cJSON_IsObject(data)) return data;
    return json;
}

static daemon_slot_t *slot_by_name(const char *name)
{
    if (!name) return NULL;
    for (int i = 0; i < DAEMON_MAX; i++) {
        if (s_slots[i].used && strcmp(s_slots[i].name, name) == 0) return &s_slots[i];
    }
    return NULL;
}

static daemon_slot_t *slot_alloc(void)
{
    for (int i = 0; i < DAEMON_MAX; i++) {
        if (!s_slots[i].used) return &s_slots[i];
    }
    return NULL;
}

/* 独立 task：执行一次脚本文件；脚本内部自己 while + device.wait() 常驻 */
static void daemon_task(void *arg)
{
    daemon_slot_t *slot = (daemon_slot_t *)arg;
    if (!slot) { vTaskDelete(NULL); return; }

    ESP_LOGI(TAG, "daemon [%s] start: %s", slot->name, slot->path);

    cJSON *payload = cJSON_CreateObject();
    if (payload) {
        cJSON_AddStringToObject(payload, "type", "instruct");
        cJSON_AddStringToObject(payload, "command_id", "execute_lua_file");

        cJSON *data = cJSON_CreateObject();
        cJSON_AddStringToObject(data, "path", slot->path);
        cJSON_AddStringToObject(data, "file", slot->path);  /* 兼容旧字段名 */
        char *s = cJSON_PrintUnformatted(data);
        cJSON_Delete(data);
        if (s) {
            cJSON_AddStringToObject(payload, "data", s);
            cJSON_free(s);
        }

        esp_err_t err = commands_dispatch("instruct", "execute_lua_file", payload);
        if (err != ESP_OK) {
            ESP_LOGW(TAG, "daemon [%s] dispatch failed: %s", slot->name, esp_err_to_name(err));
        }
        cJSON_Delete(payload);
    }

    ESP_LOGI(TAG, "daemon [%s] exit", slot->name);
    slot->running = false;
    slot->task = NULL;
    vTaskDelete(NULL);
}

/* daemon_start {name?, path} */
static esp_err_t cmd_daemon_start(cJSON *json)
{
    cJSON *root = unwrap_data(json);

    const char *path = req_path(root);
    if (!path || !path[0]) {
        ESP_LOGW(TAG, "daemon_start: missing path");
        if (root != json) cJSON_Delete(root);
        return ESP_ERR_INVALID_ARG;
    }

    char name[DAEMON_NAME_MAX];
    const char *given = json_str(root, "name");
    if (given && given[0]) {
        snprintf(name, sizeof(name), "%s", given);
    } else {
        const char *base = strrchr(path, '/');
        base = base ? base + 1 : path;
        snprintf(name, sizeof(name), "%s", base);
        char *dot = strrchr(name, '.');
        if (dot) *dot = '\0';
    }
    if (root != json) cJSON_Delete(root);

    daemon_slot_t *exist = slot_by_name(name);
    if (exist) {
        if (exist->running) {
            ESP_LOGI(TAG, "daemon [%s] already running", name);
            return ESP_OK;
        }
        snprintf(exist->path, sizeof(exist->path), "%s", path);
        exist->running = true;
        if (xTaskCreate(daemon_task, "lua_daemon", DAEMON_TASK_STACK, exist, 3,
                        &exist->task) != pdPASS) {
            exist->running = false;
            exist->task = NULL;
            return ESP_ERR_NO_MEM;
        }
        return ESP_OK;
    }

    daemon_slot_t *slot = slot_alloc();
    if (!slot) {
        ESP_LOGW(TAG, "daemon slots full (%d)", DAEMON_MAX);
        return ESP_ERR_NO_MEM;
    }
    memset(slot, 0, sizeof(*slot));
    slot->used = true;
    slot->running = true;
    snprintf(slot->name, sizeof(slot->name), "%s", name);
    snprintf(slot->path, sizeof(slot->path), "%s", path);

    if (xTaskCreate(daemon_task, "lua_daemon", DAEMON_TASK_STACK, slot, 3,
                    &slot->task) != pdPASS) {
        slot->used = false;
        slot->running = false;
        slot->task = NULL;
        return ESP_ERR_NO_MEM;
    }

    ESP_LOGI(TAG, "daemon [%s] started -> %s", slot->name, slot->path);
    return ESP_OK;
}

/* daemon_stop {name} 或 {path} */
static esp_err_t cmd_daemon_stop(cJSON *json)
{
    cJSON *root = unwrap_data(json);

    const char *name = json_str(root, "name");
    daemon_slot_t *slot = NULL;
    if (name) {
        slot = slot_by_name(name);
    } else {
        const char *path = req_path(root);
        for (int i = 0; i < DAEMON_MAX && path; i++) {
            if (s_slots[i].used && strcmp(s_slots[i].path, path) == 0) {
                slot = &s_slots[i];
                break;
            }
        }
    }
    if (root != json) cJSON_Delete(root);

    if (!slot) {
        ESP_LOGW(TAG, "daemon_stop: not found");
        return ESP_ERR_NOT_FOUND;
    }

    lua_module_device_request_stop();

    int waited = 0;
    while (slot->running && waited < DAEMON_STOP_WAIT_MS) {
        vTaskDelay(pdMS_TO_TICKS(50));
        waited += 50;
    }
    if (slot->running && slot->task) {
        ESP_LOGW(TAG, "daemon [%s] not exited in %dms, force kill", slot->name, DAEMON_STOP_WAIT_MS);
        vTaskDelete(slot->task);
        slot->task = NULL;
        slot->running = false;
    }

    slot->used = false;
    slot->name[0] = '\0';
    slot->path[0] = '\0';
    ESP_LOGI(TAG, "daemon stopped");
    return ESP_OK;
}

/* daemon_list -> data 字符串，与 sd_list 等一致 */
static esp_err_t cmd_daemon_list(cJSON *json)
{
    (void)json;
    char items[448];
    items[0] = '\0';
    int n = 0;
    size_t off = 0;

    for (int i = 0; i < DAEMON_MAX; i++) {
        if (!s_slots[i].used) continue;
        int written = snprintf(items + off, sizeof(items) - off, ";item=%s|%s|%s",
                               s_slots[i].name,
                               s_slots[i].running ? "running" : "stopped",
                               s_slots[i].path);
        if (written <= 0 || (size_t)written >= sizeof(items) - off) break;
        off += (size_t)written;
        n++;
    }

    ESP_LOGI(TAG, "daemon_count=%d%s", n, items);
    return ESP_OK;
}

static command_entry_t s_entry_start;
static command_entry_t s_entry_stop;
static command_entry_t s_entry_list;

void register_lua_daemon_commands(void)
{
    s_entry_start.type = "instruct";
    s_entry_start.command_id = "daemon_start";
    s_entry_start.handler = cmd_daemon_start;
    s_entry_start.description = "启动常驻脚本";
    /* 常驻脚本会持续跑代码并长期持有资源，等同于 execute_lua 的加强版
       → 可信档；参数是需要常驻的脚本路径（字符串） */
    s_entry_start.cap = CMD_CAP_TRUSTED;
    s_entry_start.data_kind = CMD_DATA_STRING;

    s_entry_stop.type = "instruct";
    s_entry_stop.command_id = "daemon_stop";
    s_entry_stop.handler = cmd_daemon_stop;
    s_entry_stop.description = "停止常驻脚本";
    s_entry_stop.cap = CMD_CAP_STANDARD;
    s_entry_stop.data_kind = CMD_DATA_NONE;

    s_entry_list.type = "instruct";
    s_entry_list.command_id = "daemon_list";
    s_entry_list.handler = cmd_daemon_list;
    s_entry_list.description = "列出常驻脚本";
    s_entry_list.cap = CMD_CAP_READONLY;
    s_entry_list.data_kind = CMD_DATA_NONE;

    command_registry_add(&s_entry_start);
    command_registry_add(&s_entry_stop);
    command_registry_add(&s_entry_list);

    ESP_LOGI(TAG, "daemon commands registered: daemon_start/stop/list");
}