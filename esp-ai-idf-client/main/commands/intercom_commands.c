/**
 * intercom_commands.c - 好友文字消息相关指令
 *
 * intercom_iat_result: 好友口述消息的语音识别结果。
 * 设备在消息编辑页短按 BOOT 开始口述（start source=intercom_dictation），
 * 服务端听写模式不走 LLM/TTS，识别完成后经本指令把文本回给设备，
 * 用户确认后由 intercom.c 组包 intercom_text 转发给好友。
 */

#include "command_registry.h"
#include "config.h"
#include "intercom.h"
#include "cJSON.h"

static esp_err_t cmd_intercom_iat_result(cJSON *json)
{
    cJSON *data = cJSON_GetObjectItem(json, "data");
    const char *text = cJSON_IsString(data) ? data->valuestring : "";
    intercom_on_iat_result(text);
    return ESP_OK;
}

void register_intercom_commands(void)
{
    extern void command_registry_add(command_entry_t *entry);
    static command_entry_t cmd_intercom_iat_entry = {
        .type = "instruct",
        .command_id = "intercom_iat_result",
        .handler = cmd_intercom_iat_result,
        .description = "好友口述消息的语音识别结果（听写模式）",
        /* 服务端下发的识别结果，设备侧只做展示/播报，常规档 */
        .cap = CMD_CAP_STANDARD, .data_kind = CMD_DATA_STRING,
        .resource = CMD_RES_MIC,
    };
    command_registry_add(&cmd_intercom_iat_entry);
}
