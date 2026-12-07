/**
 * intercom_stub.c - 好友/语音对讲关闭时的空实现
 *
 * menuconfig 关闭 CONFIG_FEATURE_INTERCOM 时，main/CMakeLists.txt 用本文件
 * 替代 intercom.c 并剔除 commands/intercom_commands.c；这里补齐公共 API
 * 与指令注册函数，使 websocket.c / keys.c / launcher.c / main.c 保持可链接。
 */
#include "intercom.h"

void intercom_open(void)
{
}

bool intercom_is_active(void)
{
    return false;
}

void intercom_handle_json(cJSON *root)
{
    (void)root;
}

void intercom_on_iat_result(const char *text)
{
    (void)text;
}

void intercom_on_session_end(void)
{
}

void intercom_on_disconnected(void)
{
}

/* 对应 commands/intercom_commands.c 被剔除后的注册入口（main.c 调用） */
void register_intercom_commands(void)
{
}
