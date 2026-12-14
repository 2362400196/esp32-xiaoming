/**
 * volume_commands.c - 音量控制指令
 *
 * 从 websocket.c 迁移的指令:
 *   - set_volume:      设置音量（0-100 百分比，或 0.0-1.0 系数）
 *   - add_volume:      增加音量
 *   - subtract_volume: 减少音量
 *
 * 音量持久化到 NVS（键 "ext2"），开机自动恢复
 */
#include "command_registry.h"
#include "config.h"
#include "cJSON.h"
#include "nvs.h"
#include <stdlib.h>

static const char *TAG = "cmd_volume";

// 保存音量到 NVS（与 Arduino ext2 键一致）
static void save_volume(float vol)
{
    nvs_handle_t h;
    if (nvs_open("esp-ai-kv", NVS_READWRITE, &h) == ESP_OK) {
        char vol_str[16];
        snprintf(vol_str, sizeof(vol_str), "%.1f", vol);
        esp_err_t ret = nvs_set_str(h, "ext2", vol_str);
        if (ret == ESP_OK) {
            ret = nvs_commit(h);
        }
        if (ret != ESP_OK) {
            ESP_LOGW(TAG, "音量写入NVS失败: %s", esp_err_to_name(ret));
        }
        nvs_close(h);
    }
}

// 音量参数解析：内部统一用 0.0~1.0，但对外兼容 0~100 百分比。
// 历史上能力页示例写的是 {"volume": 60}，旧代码 atof 得到 60.0 后直接被
// audio_set_volume 夹到 1.0 → 实际变成「满音量」，用户感知是「设 60 没反应」。
// 规则：>1 视为百分比（60 → 0.60），≤1 视为系数（0.6 → 0.60）。
// 从可能夹带的 JSON 里取出第一个数值（{"volume":60} → 60）。
// 旧行为是 strtof 失败就回落默认值 —— 音量被拉满 100%，用户完全无感。
static bool volume_from_json(const char *s, float *out)
{
    if (!s || s[0] != '{') return false;
    cJSON *root = cJSON_Parse(s);
    if (!root) return false;
    bool ok = false;
    for (cJSON *it = root->child; it; it = it->next) {
        if (cJSON_IsNumber(it)) {
            *out = (float)it->valuedouble;
            ok = true;
            break;
        }
    }
    cJSON_Delete(root);
    return ok;
}

static float parse_volume_arg(const char *s, float def)
{
    if (!s || !s[0]) return def;
    char *end = NULL;
    float v = strtof(s, &end);
    if (end == s) {
        // 不是数字：若像 JSON 就抽出数值，否则才用默认值
        if (!volume_from_json(s, &v)) return def;
    }
    if (v > 1.0f) v /= 100.0f;         // 百分比形式
    if (v < 0.0f) v = 0.0f;
    if (v > 1.0f) v = 1.0f;
    return v;
}

// set_volume: data 为音量，0~100 百分比（也接受 0.0~1.0），如 "60" / "0.6"
static esp_err_t cmd_set_volume(cJSON *json)
{
    cJSON *data = cJSON_GetObjectItem(json, "data");
    // 无参数时保持当前音量。旧行为是默认 1.0（直接拉满），
    // 一旦某条链路漏传 data，用户就会突然被炸到最大声。
    float cur = audio_get_volume();
    float vol = cur;
    if (data && cJSON_IsString(data)) {
        vol = parse_volume_arg(data->valuestring, cur);
    }
    audio_set_volume(vol);
    save_volume(vol);
    ESP_LOGI(TAG, "设置音量: %.2f (%d%%)", vol, (int)(vol * 100 + 0.5f));
    return ESP_OK;
}

// add_volume: data 为增量，百分比 "10" 或系数 "0.1"
static esp_err_t cmd_add_volume(cJSON *json)
{
    cJSON *data = cJSON_GetObjectItem(json, "data");
    float delta = parse_volume_arg(data ? data->valuestring : NULL, 0.1f);
    float vol = audio_get_volume() + delta;
    if (vol > 1.0f) vol = 1.0f;
    audio_set_volume(vol);
    save_volume(vol);
    ESP_LOGI(TAG, "增加音量: +%.2f → %.2f (%d%%)", delta, vol, (int)(vol * 100 + 0.5f));
    return ESP_OK;
}

// subtract_volume: data 为减量，百分比 "10" 或系数 "0.1"
static esp_err_t cmd_subtract_volume(cJSON *json)
{
    cJSON *data = cJSON_GetObjectItem(json, "data");
    float delta = parse_volume_arg(data ? data->valuestring : NULL, 0.1f);
    float vol = audio_get_volume() - delta;
    if (vol < 0.0f) vol = 0.0f;
    audio_set_volume(vol);
    save_volume(vol);
    ESP_LOGI(TAG, "减少音量: -%.2f → %.2f (%d%%)", delta, vol, (int)(vol * 100 + 0.5f));
    return ESP_OK;
}

// get_volume: 查询当前音量，回复设备状态给服务器（内置工具 get_volume 使用）
static esp_err_t cmd_get_volume(cJSON *json)
{
    extern esp_err_t websocket_send_text(const char *text);
    float vol = audio_get_volume();
    int percent = (int)(vol * 100 + 0.5f);
    if (percent < 0) percent = 0;
    if (percent > 100) percent = 100;
    char reply[96];
    snprintf(reply, sizeof(reply),
             "{\"type\":\"instruct\",\"command_id\":\"device_state_result\",\"data\":\"volume=%d\"}",
             percent);
    websocket_send_text(reply);
    ESP_LOGI(TAG, "查询音量: %d%%", percent);
    return ESP_OK;
}

// 显式注册函数：ESP-IDF 下不用 REGISTER_COMMAND 宏的 constructor 方式，
// 避免链接器优化导致注册失效，也防止 constructor + 显式调用重复注册形成链表环。
void register_volume_commands(void)
{
    extern void command_registry_add(command_entry_t *entry);

    /* 音量全是「一次性可逆调整」，一律 STANDARD；原先误标了 audio 资源锁——
     * 那会让脚本 A 正在播音乐时脚本 B 连调音量都被判 busy，语义完全错误。
     * 音频资源占用应由 play_music / 对讲这类**持续播放**的指令声明。 */
    static command_entry_t cmd_set_volume_entry = {
        .type = "instruct", .command_id = "set_volume",
        .handler = cmd_set_volume, .description = "设置音量",
        .cap = CMD_CAP_STANDARD, .data_kind = CMD_DATA_NUMBER
    };
    static command_entry_t cmd_add_volume_entry = {
        .type = "instruct", .command_id = "add_volume",
        .handler = cmd_add_volume, .description = "增加音量",
        .cap = CMD_CAP_STANDARD, .data_kind = CMD_DATA_NUMBER
    };
    static command_entry_t cmd_subtract_volume_entry = {
        .type = "instruct", .command_id = "subtract_volume",
        .handler = cmd_subtract_volume, .description = "减少音量",
        .cap = CMD_CAP_STANDARD, .data_kind = CMD_DATA_NUMBER
    };
    static command_entry_t cmd_get_volume_entry = {
        .type = "instruct", .command_id = "get_volume",
        .handler = cmd_get_volume, .description = "查询当前音量",
        .cap = CMD_CAP_READONLY, .data_kind = CMD_DATA_NONE
    };

    command_registry_add(&cmd_set_volume_entry);
    command_registry_add(&cmd_add_volume_entry);
    command_registry_add(&cmd_subtract_volume_entry);
    command_registry_add(&cmd_get_volume_entry);
}
