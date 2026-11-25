/**
 * extras_status_led.h — 板型扩展组件：WS2812 状态灯
 *
 * 三态：
 *   - 等待唤醒（空闲）：灭
 *   - 聆听中（唤醒后/ASR）：listening 颜色
 *   - 说话中（TTS 播报）：speaking 颜色
 *
 * 状态由会话逻辑显式调用 status_led_set_mode() 驱动（与屏幕状态文字同一处），
 * 不订阅 AUDIO_START/STOP：唤醒提示音也走播放链路，订阅事件会把"聆听中"闪掉。
 */
#pragma once

#include <stdint.h>
#include "esp_err.h"
#include "boards/board_interface.h"

#ifdef __cplusplus
extern "C" {
#endif

typedef enum {
    STATUS_LED_MODE_OFF = 0,   // 等待唤醒
    STATUS_LED_MODE_LISTENING, // 聆听中
    STATUS_LED_MODE_SPEAKING,  // 说话中
} status_led_mode_t;

typedef struct {
    int     gpio;          // WS2812 DIN 引脚
    uint8_t brightness;    // 0-255 全局亮度
    uint8_t listening_r, listening_g, listening_b;
    uint8_t speaking_r, speaking_g, speaking_b;
} status_led_config_t;

/** extras 生命周期回调（由 board_init 遍历 extras 调用） */
esp_err_t extras_status_led_init(const void *config);
void      extras_status_led_deinit(void);

/**
 * 设置状态灯颜色。未初始化（板型没有该组件）时安全 no-op。
 * 可在任意任务调用；内部串行化 RMT 发送，单次耗时约 0.3ms。
 * 总开关关闭时只记录目标状态、不点亮，打开后立即恢复。
 */
void status_led_set_mode(status_led_mode_t mode);

/**
 * 状态灯总开关（默认关闭，NVS 持久化）。
 * 关闭时无论会话处于什么状态都不亮；打开后立即按当前会话状态点亮。
 */
void status_led_set_enabled(bool enabled);
bool status_led_is_enabled(void);

#ifdef __cplusplus
}
#endif
