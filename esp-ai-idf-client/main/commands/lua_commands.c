/**
 * lua_commands.c - Lua 脚本执行指令
 *
 * 处理服务端下发的指令：
 *   - execute_lua: 执行 Lua 代码字符串
 *
 * 移植自 Arduino 版本的 command_handler.cpp
 */
#include "sdkconfig.h"

#if !defined(CONFIG_ENABLE_LUA) || !CONFIG_ENABLE_LUA
/* 功能裁剪：Lua 引擎未编译时提供空实现，避免 main.c 调用点报链接错误 */
void register_lua_commands(void) {}
void lua_commands_stop(void) {}
bool lua_commands_start_file(const char *path, bool game) { (void)path; (void)game; return false; }
#else

#include "command_registry.h"
#include "lua_module_device.h"
#include "config.h"
#include "board_compat.h"
#include "esp_heap_caps.h"
#include "esp_log.h"
#include "cJSON.h"
#include <string.h>
#include <stdio.h>
#include <stdlib.h>

#include "freertos/FreeRTOS.h"
#include "freertos/idf_additions.h"  /* xTaskCreatePinnedToCoreWithCaps */
#include "freertos/task.h"
#include "freertos/queue.h"

#include "lua_runtime.h"
#include "lua_module_delay.h"
#include "lua_module_system.h"
#include "lua_module_json.h"
#include "lua_module_gpio.h"
#include "lua_module_led.h"
#include "lua_module_environmental_sensor.h"
#include "lua_driver_adc.h"
#include "lua_module_ledc.h"
#include "lua_module_storage.h"
#include "lua_driver_i2c.h"
#include "lua_module_button.h"
#include "lua_module_keys.h"
#include "lua_module_sound.h"
#include "game_mode.h"
#include "keys.h"
#include "eeui_port.h"
#include "launcher.h"
#include "lua_driver_uart.h"
#include "lua_driver_pcnt.h"
#include "lua_driver_touch.h"
#include "lua_driver_mcpwm.h"
#include "lua_driver_rmt.h"
#include "lua_module_http.h"
#include "lua_module_net.h"
#include "lua_module_sci.h"
#include "lua_module_thread.h"
#include "lua_module_ai.h"
#include "lua_module_music.h"

// lua_lvgl 声明在 lua_runtime.h 中已有 lua_lvgl_reset()
extern int luaopen_lvgl(lua_State *L);
/* canvas 与 lvgl 同源（同一份实现、同一个 userdata metatable），
   只是单独开一个模块名方便 require("canvas")。见 lua_lvgl.c 末尾注释。 */
extern int luaopen_canvas(lua_State *L);

// 用于上报 Lua 执行结果到服务器
extern esp_err_t websocket_send_text(const char *text);

static const char *TAG = "cmd_lua";

// 执行队列 — 防止 Lua 阻塞 WebSocket 事件回调
#define LUA_TASK_STACK_SIZE 16384
static TaskHandle_t s_lua_task = NULL;
static QueueHandle_t s_lua_queue = NULL;

typedef struct {
    char code[4096];
    bool is_stop;  // true = 仅重置 LVGL，false = 执行 Lua 代码
    bool is_file;  // true = code 字段为文件路径，执行文件而非代码字符串
    bool game;     // true = 游戏脚本：不限时长，可被 stop 中断
} lua_exec_req_t;

static QueueHandle_t s_lua_queue;
static volatile bool s_lua_running;

/** 入队一个 Lua 文件执行请求（游戏模式由 game_mode.c 调用）
 *  注意：lua_exec_req_t 含 4KB 路径缓冲，必须堆分配——
 *  调用方可能是 btn_wakeup 任务（栈仅 4KB），栈上分配会直接溢出重启。
 *  返回 true = 已入队；false = 队列不存在/内存不足/队列满。
 *  调用方必须处理 false：游戏模式此时已经清屏挂起后台 UI，
 *  静默丢弃会让设备停在空白画布上（现场表现：进应用一片空白，只能重启）。 */
bool lua_commands_start_file(const char *path, bool game)
{
    if (!path || !s_lua_queue) {
        return false;
    }
    lua_exec_req_t *req = (lua_exec_req_t *)calloc(1, sizeof(lua_exec_req_t));
    if (!req) {
        ESP_LOGW(TAG, "内存不足，无法启动 Lua 文件: %s", path);
        return false;
    }
    strncpy(req->code, path, sizeof(req->code) - 1);
    req->is_file = true;
    req->game = game;
    bool ok = xQueueSend(s_lua_queue, req, pdMS_TO_TICKS(100)) == pdTRUE;
    if (!ok) {
        ESP_LOGW(TAG, "Lua 队列已满，丢弃文件执行请求: %s", path);
    }
    free(req);
    return ok;
}

/** 中断当前 Lua 脚本（游戏模式退出 / stop_lua 指令调用） */
void lua_commands_stop(void)
{
    /* 只置停止标志，由 Lua 任务在脚本退出后自行清理 LVGL 对象。
     * 不能在这里直接调用 lua_lvgl_reset()：
     *  - 长按 BOOT 的调用方（btn_wakeup）栈只有 4KB，批量删对象容易卡住/溢出
     *  - 删对象会触发整屏重绘，按键任务会被阻塞数秒（表现为"退不出去"） */
    lua_runtime_request_stop();

    /* 兜底复位 keys.set_in_game 标志：这个标志只有 Lua 脚本会置位，
       且只有脚本自己会清。脚本中途出错/被停掉时它就永远停在 true，
       之后 wakeup 长按 BOOT 只会把 'L' 事件推进游戏按键队列——
       没有脚本在消费，用户看到永久空白屏且退不出去，只能重启。 */
    keys_set_in_game(false);

    /* 清理脚本留下的 C 层后台资源：http 服务器在脚本结束后不会自动停止，
       端口与内部 RAM 持续被占（httpd_stop 内部处理关闭流程，栈占用很小） */
    lua_module_http_stop_server();

    /* 停止脚本遗留的音乐播放：网络音频是独立 FreeRTOS 任务，脚本被中断后
       脚本里的 music.stop() 执行不到，音乐会在后台一直播完（用户表现为
       「按停止不停止」）。与 http 服务器同理兜底清理。 */
    lua_module_music_force_stop();
}

// Lua 执行 task
static void lua_exec_task(void *arg)
{
    lua_exec_req_t req;
    char output[4096];

    while (1) {
        if (xQueueReceive(s_lua_queue, &req, portMAX_DELAY) == pdTRUE) {
            if (req.is_stop) {
                ESP_LOGI(TAG, "停止 Lua，重置 LVGL 对象");
                lua_lvgl_reset();
                /* 绘本等脚本通过 device.command("show_image") 显示的图片/文字栏
                   走的是 eeui_port 的 card 追踪表（不在 Lua 对象表里），必须一起清 */
                eeui_port_clear_cards();
                continue;
            }
            esp_err_t err;
            // 游戏请求可能在执行前就已被退出（例如刚进入就长按退出），直接跳过
            if (req.game && !game_mode_active()) {
                continue;
            }
            // 置执行标志：脚本执行中禁止 lua_lvgl_reset 清理对象
            // （表情渲染等可能并发触发 reset，删除执行中的对象会导致崩溃）
            s_lua_running = true;
            lua_lvgl_set_executing(true);
            uint32_t timeout_ms = req.game ? 0 : 5000;  // 0 = 游戏脚本不限时长
            if (req.is_file) {
                ESP_LOGI(TAG, "执行 Lua 文件 (异步): %s", req.code);
                err = lua_runtime_run_file(req.code, NULL, timeout_ms, output, sizeof(output));
            } else {
                ESP_LOGI(TAG, "执行 Lua (异步): %s", req.code);
                err = lua_runtime_run_string(req.code, "execute_lua", timeout_ms, output, sizeof(output));
            }
            lua_lvgl_set_executing(false);
            s_lua_running = false;
            if (req.game) {
                // 游戏结束/退出后清掉游戏画面，恢复正常界面
                lua_lvgl_reset();
                eeui_port_clear_cards();
                /* 自愈：脚本"自己结束"（成功返回或中途出错）而游戏模式还挂着时，
                   设备会停在「游戏模式 + 空白画布」。此时 keys_in_game() 仍为
                   true，长按/短按 BOOT 只是把事件推进游戏按键队列——没有脚本
                   在消费，用户看到的就是永久空白屏，只能重启。
                   （正常退出路径是长按 BOOT：wakeup 会先 game_mode_exit() 再让
                   脚本停掉，走到这里时 game_mode_active() 已经是 false，不会
                   重复退出。） */
                if (game_mode_active()) {
                    if (err != ESP_OK && output[0] != '\0') {
                        /* 取错误第一行，屏上给人话提示，别让用户对着白屏猜 */
                        char first_line[96];
                        size_t k = 0;
                        for (; output[k] && output[k] != '\n' && k < sizeof(first_line) - 1; k++) {
                            first_line[k] = (output[k] == '\r') ? ' ' : output[k];
                        }
                        first_line[k] = '\0';
                        ESP_LOGE(TAG, "应用异常退出，屏上提示: %s", first_line);
                        eeui_port_show_hint("应用出错了", first_line, NULL, 2200);
                    }
                    ESP_LOGW(TAG, "游戏脚本自行结束，自动退出游戏模式并回功能菜单");
                    game_mode_exit();
                    launcher_open_async();
                }
            }
            if (err != ESP_OK) {
                ESP_LOGE(TAG, "Lua 执行失败: %s", output);
                // 上报错误到服务器（堆分配，避免栈溢出）
                char *err_report = malloc(4608);
                if (err_report) {
                    snprintf(err_report, 4608,
                             "{\"type\":\"instruct\",\"command_id\":\"lua_result\",\"data\":\"error: %.4000s\"}",
                             output);
                    websocket_send_text(err_report);
                    free(err_report);
                }
            } else {
                ESP_LOGI(TAG, "Lua 执行成功: %s", output);
                // 对输出做 JSON 转义（换行/引号/反斜线等），堆分配避免栈溢出
                // output 最大 4096，每个字符最坏转义为 2 字节，故 escaped 需 8192
                char *escaped = malloc(8192);
                if (escaped) {
                    size_t j = 0;
                    for (size_t i = 0; output[i] && j < 8190; i++) {
                        char c = output[i];
                        switch (c) {
                            case '\n': escaped[j++] = '\\'; escaped[j++] = 'n'; break;
                            case '\r': escaped[j++] = '\\'; escaped[j++] = 'r'; break;
                            case '\t': escaped[j++] = '\\'; escaped[j++] = 't'; break;
                            case '"':  escaped[j++] = '\\'; escaped[j++] = '"'; break;
                            case '\\': escaped[j++] = '\\'; escaped[j++] = '\\'; break;
                            default:   escaped[j++] = c; break;
                        }
                    }
                    escaped[j] = '\0';
                    // 上报执行结果到服务器（堆分配，避免栈溢出）
                    char *result_report = malloc(4608);
                    if (result_report) {
                        int len = snprintf(result_report, 4608,
                                 "{\"type\":\"instruct\",\"command_id\":\"lua_result\",\"data\":\"%.4000s\"}",
                                 escaped);
                        ESP_LOGI(TAG, "发送 lua_result (%d bytes)", len);
                        esp_err_t send_err = websocket_send_text(result_report);
                        if (send_err != ESP_OK) {
                            ESP_LOGE(TAG, "发送 lua_result 失败: %s", esp_err_to_name(send_err));
                        }
                        free(result_report);
                    }
                    free(escaped);
                }
            }
        }
    }
    vTaskDelete(NULL);
}

// 注册所有 Lua 扩展模块
static void register_lua_modules(void)
{
    lua_runtime_register_module("delay",  luaopen_delay);
    lua_runtime_register_module("system", luaopen_system);
    lua_runtime_register_module("json",   luaopen_json);
    lua_runtime_register_module("gpio",   luaopen_gpio);
    lua_runtime_register_module("led",    luaopen_led);
    lua_runtime_register_module("lvgl",   luaopen_lvgl);
    /* 画布：脚本自己逐图元绘制，每帧重绘不新建 LVGL 对象（见 lua_lvgl.c 的
       canvas 段落）。lvgl.img 只能读成品裸位图文件，AI 现场生成的脚本用不了，
       canvas 才是"脚本画图"的正路。 */
    lua_runtime_register_module("canvas", luaopen_canvas);
    lua_runtime_register_module("environmental_sensor", luaopen_environmental_sensor);
    lua_runtime_register_module("adc",    luaopen_adc);
    lua_runtime_register_module("ledc",   luaopen_ledc);
    lua_runtime_register_module("storage", luaopen_storage);
    lua_runtime_register_module("i2c",    luaopen_i2c);
    lua_runtime_register_module("button", luaopen_button);
    lua_runtime_register_module("keys",   luaopen_keys);
    lua_runtime_register_module("sound",  luaopen_sound);
    lua_runtime_register_module("uart",   luaopen_uart);
    lua_runtime_register_module("pcnt",   luaopen_pcnt);
    lua_runtime_register_module("rmt",    luaopen_rmt);
    lua_runtime_register_module("http",   luaopen_http);
    lua_runtime_register_module("net",    luaopen_net);
    lua_runtime_register_module("sci",    luaopen_sci);
    lua_runtime_register_module("thread", luaopen_thread);
    lua_runtime_register_module("ai",    luaopen_ai);
    lua_runtime_register_module("music", luaopen_music);
    /* 通用设备指令桥：脚本用 device.command(id, params) 控制全部 instruct 指令 */
    lua_runtime_register_module("device", luaopen_lua_module_device);
#if CONFIG_IDF_TARGET_ESP32 || CONFIG_IDF_TARGET_ESP32S2 || CONFIG_IDF_TARGET_ESP32S3 || CONFIG_IDF_TARGET_ESP32C2 || CONFIG_IDF_TARGET_ESP32C6
    lua_runtime_register_module("touch",  luaopen_touch);
#endif
#if CONFIG_IDF_TARGET_ESP32 || CONFIG_IDF_TARGET_ESP32S2 || CONFIG_IDF_TARGET_ESP32S3 || CONFIG_IDF_TARGET_ESP32C6 || CONFIG_IDF_TARGET_ESP32P4
    lua_runtime_register_module("mcpwm",  luaopen_mcpwm);
#endif
    ESP_LOGI(TAG, "Lua 模块注册完成: delay, system, json, gpio, led, lvgl, canvas, environmental_sensor, adc, ledc, storage, i2c, button, keys, sound, uart, pcnt, rmt, http, net, sci, thread, ai, music, touch, mcpwm");
}

// execute_lua: 执行 Lua 代码（异步到独立 task）
static esp_err_t cmd_execute_lua(cJSON *json)
{
    cJSON *data = cJSON_GetObjectItem(json, "data");

    if (!data || !cJSON_IsString(data)) {
        ESP_LOGW(TAG, "execute_lua data 字段缺失或非字符串");
        return ESP_OK;
    }

    const char *lua_code = data->valuestring;
    if (!s_lua_queue) {
        ESP_LOGW(TAG, "Lua 队列未初始化");
        return ESP_OK;
    }

    lua_exec_req_t req = {0};
    if (strlen(lua_code) >= sizeof(req.code)) {
        ESP_LOGW(TAG, "Lua 代码过长 (%zu 字节)，将被截断到 %zu 字节",
                 strlen(lua_code), sizeof(req.code) - 1);
    }
    strncpy(req.code, lua_code, sizeof(req.code) - 1);
    req.code[sizeof(req.code) - 1] = '\0';

    if (xQueueSend(s_lua_queue, &req, pdMS_TO_TICKS(100)) != pdTRUE) {
        ESP_LOGW(TAG, "Lua 队列已满，丢弃请求");
    }

    return ESP_OK;
}

// execute_lua_file: 执行 Lua 文件（异步到独立 task，避免阻塞 WebSocket 事件回调）
static esp_err_t cmd_execute_lua_file(cJSON *json)
{
    cJSON *data = cJSON_GetObjectItem(json, "data");

    if (!data || !cJSON_IsString(data)) {
        ESP_LOGW(TAG, "execute_lua_file data 字段缺失或非字符串");
        return ESP_OK;
    }

    const char *path = data->valuestring;

    if (!s_lua_queue) {
        ESP_LOGW(TAG, "Lua 队列未初始化");
        return ESP_OK;
    }

    if (strlen(path) >= 4096) {
        ESP_LOGW(TAG, "Lua 文件路径过长 (%zu 字节)，无法入队", strlen(path));
        return ESP_OK;
    }

    lua_exec_req_t req = {0};
    strncpy(req.code, path, sizeof(req.code) - 1);
    req.code[sizeof(req.code) - 1] = '\0';
    req.is_file = true;

    if (xQueueSend(s_lua_queue, &req, pdMS_TO_TICKS(100)) != pdTRUE) {
        ESP_LOGW(TAG, "Lua 队列已满，丢弃 execute_lua_file 请求");
    } else {
        ESP_LOGI(TAG, "execute_lua_file 已入队: %s", path);
    }

    return ESP_OK;
}

// stop_lua: 停止 Lua 执行
// 先请求中断（游戏脚本可能正在长循环），没有脚本运行时直接清屏
static esp_err_t cmd_stop_lua(cJSON *json)
{
    ESP_LOGI(TAG, "收到停止 Lua 请求");
    lua_commands_stop();
    return ESP_OK;
}

// lua_dev_level: 外部给 Lua 脚本授权能力等级（0 只读 / 1 常规 / 2 可信）
// data = "0"/"1"/"2"。这是 cap 栅栏的唯一提权入口：脚本自己调
// device.set_level(2) 会失败，必须由服务端下发本条指令或用户按键确认。
static esp_err_t cmd_lua_dev_level(cJSON *json)
{
    cJSON *data = cJSON_GetObjectItem(json, "data");
    int lv = 1;
    if (data && cJSON_IsString(data)) {
        lv = atoi(data->valuestring);
    } else if (data && cJSON_IsNumber(data)) {
        lv = (int)data->valuedouble;
    }
    if (lv < LUA_DEV_LEVEL_READONLY) lv = LUA_DEV_LEVEL_READONLY;
    if (lv > LUA_DEV_LEVEL_TRUSTED) lv = LUA_DEV_LEVEL_TRUSTED;

    extern void lua_module_device_grant_level(int level);
    lua_module_device_grant_level(lv);

    char reply[128];
    snprintf(reply, sizeof(reply),
             "{\"type\":\"instruct\",\"command_id\":\"device_state_result\","
             "\"data\":\"lua_dev_level=%d\"}", lv);
    extern esp_err_t websocket_send_text(const char *text);
    websocket_send_text(reply);
    return ESP_OK;
}

// game_mode: 服务端切换游戏模式，data = "on" / "off" / "toggle"
static esp_err_t cmd_game_mode(cJSON *json)
{
    cJSON *data = cJSON_GetObjectItem(json, "data");
    const char *mode = (data && cJSON_IsString(data)) ? data->valuestring : "toggle";

    if (strcmp(mode, "on") == 0) {
        game_mode_enter();
    } else if (strcmp(mode, "off") == 0) {
        game_mode_exit();
    } else if (strncmp(mode, "play:", 5) == 0) {
        game_mode_enter_file(mode + 5);
    } else {
        game_mode_toggle();
    }
    ESP_LOGI(TAG, "game_mode: %s -> %s", mode, game_mode_active() ? "on" : "off");
    return ESP_OK;
}

// lua_ai_response: 服务端对 Lua ai 模块请求的应答（唤醒阻塞中的 ai.ask）
static esp_err_t cmd_lua_ai_response(cJSON *json)
{
    lua_ai_on_response(json);
    return ESP_OK;
}

void register_lua_commands(void)
{
    // 首次使用时注册模块
    register_lua_modules();

    // 常驻脚本指令（daemon_start/stop/list）
    // 以前只在 luaopen_lua_module_device 里注册，代价是「从没用过 Lua 的设备」
    // 注册表里根本没有这三条 —— 服务端目录/能力页也就看不到它们。
    // 挪到开机注册，让「注册表 = 完整指令清单」这个前提真正成立。
    {
        extern void register_lua_daemon_commands(void);
        register_lua_daemon_commands();
    }

    // 创建 Lua 执行队列和 task，避免阻塞 WebSocket 事件回调
    s_lua_queue = xQueueCreate(4, sizeof(lua_exec_req_t));
    if (s_lua_queue) {
        /* 栈优先放内部 RAM：Lua 脚本可能调用 storage/system 写 SPIFFS/NVS，
           关 cache 时任务栈必须在内部 RAM（PSRAM 栈会触发
           esp_task_stack_is_sane_cache_disabled 断言重启）。
           内部连续块不足时回退 PSRAM 栈，保证进游戏/电子书/画画仍可用。 */
        BaseType_t ok = xTaskCreatePinnedToCore(lua_exec_task, "lua_exec",
                                                LUA_TASK_STACK_SIZE, NULL, 3,
                                                &s_lua_task, BOARD_TASK_CORE_0);
        bool internal_stack = (ok == pdPASS);
        if (ok != pdPASS) {
            ESP_LOGW(TAG, "内部栈不足，lua_exec 回退 PSRAM 栈（Lua 写 flash 有风险）");
            ok = xTaskCreatePinnedToCoreWithCaps(lua_exec_task, "lua_exec",
                                                 LUA_TASK_STACK_SIZE, NULL, 3,
                                                 &s_lua_task, BOARD_TASK_CORE_0,
                                                 BOARD_STACK_CAPS_AUDIO);
        }
        if (ok != pdPASS) {
            /* 两条路都失败：绝不能留着队列空转——请求会入队但永远没人消费，
               表现为进应用后一片空白且 BOOT 退不出去。直接废掉队列，
               让 lua_commands_start_file 立刻失败、调用方给屏上提示。 */
            ESP_LOGE(TAG, "lua_exec 任务创建失败（内部/PSRAM 均不足），禁用 Lua 队列");
            vQueueDelete(s_lua_queue);
            s_lua_queue = NULL;
        } else {
            ESP_LOGI(TAG, "Lua 执行任务已创建（%s栈 %d 字节）",
                     internal_stack ? "内部" : "PSRAM", LUA_TASK_STACK_SIZE);
        }
    }

    static command_entry_t cmds[] = {
        {
            .type = "instruct", .command_id = "execute_lua",
            .handler = cmd_execute_lua, .description = "执行 Lua 代码",
            /* 【为什么可信档】任意代码执行等于把设备完全交给脚本：
               可写 SD、可改 NVS、可调其它指令。这是权限模型的地基——
               若它自己只是"常规"，Lua 的等级栅栏就毫无意义（任何脚本
               都能用 device.command("execute_lua", ...) 越权）。 */
            .cap = CMD_CAP_TRUSTED, .data_kind = CMD_DATA_STRING
        },
        {
            .type = "instruct", .command_id = "execute_lua_file",
            .handler = cmd_execute_lua_file, .description = "执行 Lua 文件",
            .cap = CMD_CAP_TRUSTED, .data_kind = CMD_DATA_STRING
        },
        {
            .type = "instruct", .command_id = "stop_lua",
            .handler = cmd_stop_lua, .description = "停止 Lua 执行",
            /* 停止是安全方向操作，常规档，且不抢显示锁（否则正在跑的
               脚本占着 display 时连"停"都停不掉） */
            .cap = CMD_CAP_STANDARD, .data_kind = CMD_DATA_NONE
        },
        {
            .type = "instruct", .command_id = "game_mode",
            .handler = cmd_game_mode, .description = "进入/退出游戏模式",
            /* 会整屏切换到游戏并锁定交互 → 持续独占 display */
            .cap = CMD_CAP_TRUSTED, .data_kind = CMD_DATA_STRING,
            .resource = CMD_RES_DISPLAY
        },
        {
            .type = "instruct", .command_id = "lua_ai_response",
            .handler = cmd_lua_ai_response, .description = "Lua ai 模块服务端应答",
            /* 内部回环指令：唤醒脚本里阻塞中的 ai.ask，常规档 */
            .cap = CMD_CAP_STANDARD, .data_kind = CMD_DATA_JSON
        },
        {
            .type = "instruct", .command_id = "lua_dev_level",
            .handler = cmd_lua_dev_level, .description = "给 Lua 脚本授权能力等级 0/1/2",
            /* 本条是 cap 栅栏的**提权入口**本身：若它只是常规档，任何脚本
               都能 device.command("lua_dev_level", 2) 给自己提权，栅栏等于不存在。
               必须是可信档——也就是只有已授权（或服务端）才能调用。 */
            .cap = CMD_CAP_TRUSTED, .data_kind = CMD_DATA_STRING
        },
    };
    for (int i = 0; i < sizeof(cmds) / sizeof(cmds[0]); i++) {
        command_registry_add(&cmds[i]);
    }
    ESP_LOGI(TAG, "Lua 指令注册完成: execute_lua, execute_lua_file, stop_lua, "
                  "game_mode, lua_ai_response, lua_dev_level");
}

#endif /* CONFIG_ENABLE_LUA */
