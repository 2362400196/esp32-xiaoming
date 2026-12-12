/**
 * bt_speaker.h - 蓝牙音箱输出（A2DP Source，经典蓝牙）
 *
 * 用户唤醒后说"打开蓝牙"（服务端 LLM 转成 bt_speaker_connect 指令）：
 * - NVS 里有配对记录 → 直接回连上次的音箱
 * - 没有记录 → 经典蓝牙 inquiry 扫描 8 秒，自动连接信号最强的音箱并记忆
 * 连接成功后所有扬声器输出（TTS/音乐/提示音）改路由到蓝牙音箱，本机静音。
 *
 * 仅 ESP32-S31（SOC_BT_CLASSIC_SUPPORTED + Bluedroid 主机栈）可用；
 * 其他目标编译为空壳，audio.c 调用无副作用。
 */
#pragma once

#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>

#include "esp_err.h"

/* 配对结果回调（bt_speaker_result 上报给服务器后转语音播报）。
 * status: "connected"     首次扫描配对成功
 *         "reconnected"   回连上次的音箱成功
 *         "not_found"     扫描没找到音箱
 *         "disconnected"  已断开（用户指令）
 *         "error"         连接失败等异常，name 里带简述 */
typedef void (*bt_speaker_result_fn)(const char *status, const char *name);

esp_err_t bt_speaker_init(void);                 // 开机调用：加载配对记录（蓝牙栈按需懒初始化）
bool bt_speaker_supported(void);                 // 当前目标是否具备经典蓝牙能力
bool bt_speaker_route_active(void);              // 已连接且媒体流运行中：spk 输出应路由到蓝牙
bool bt_speaker_is_connected(void);              // 仅判断 A2DP 是否已连接
void bt_speaker_user_connect(void);              // 异步发起：回连 → 失败/无记录则扫描配对
void bt_speaker_user_disconnect(void);           // 异步断开（保留配对记录）
void bt_speaker_set_result_cb(bt_speaker_result_fn cb);

/* 把 16kHz/16bit/mono PCM 推给蓝牙媒体流（audio.c spk_task 调用）。
 * 不支持/未连接时返回 ESP_ERR_NOT_SUPPORTED，调用方走本地 I2S。
 * 环形缓冲满时丢弃（蓝牙侧按实时速率拉取，正常不会长期积压）。 */
esp_err_t bt_speaker_push_pcm(const int16_t *samples, size_t n);
