/**
 * wifi_store.h - 已连接过的 WiFi 记录（SSID + 密码，存 NVS）
 *
 * 设备每次成功拿到 IP 时由 wifi.c 调用 wifi_store_record() 记录，
 * 设置页读取列表用于切换网络。去重（同 SSID 覆盖密码），最多 5 条，
 * 超出后丢弃最旧的一条。
 */
#pragma once

#include <stdbool.h>
#include <stddef.h>

#ifdef __cplusplus
extern "C" {
#endif

#define WIFI_STORE_MAX 5

/** 记录一次成功连接的 WiFi（内部做去重与上限淘汰） */
void wifi_store_record(const char *ssid, const char *password);

/** 已记录数量 */
int wifi_store_count(void);

/** 读取第 idx 条记录，成功返回 true */
bool wifi_store_get(int idx, char *ssid, size_t ssid_len,
                    char *password, size_t pass_len);

#ifdef __cplusplus
}
#endif
