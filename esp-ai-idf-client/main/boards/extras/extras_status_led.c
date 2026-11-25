/**
 * extras_status_led.c — 板型扩展组件：WS2812 状态灯（RMT 驱动）
 *
 * 三态由 status_led_set_mode() 驱动：
 *   等待唤醒 → 灭；聆听中 → 蓝；说话中 → 绿（颜色/亮度板型可配）。
 *
 * RMT 时序（10MHz 分辨率 = 100ns/tick，WS2812B 800kHz）：
 *   T0H=4  T0L=9   T1H=8  T1L=5   RESET=3000（300µs）
 * 数据顺序 GRB，单像素 24bit + 1 个复位 symbol。
 */

#include "extras_status_led.h"
#include "esp_log.h"
#include "driver/rmt_tx.h"
#include "driver/rmt_encoder.h"
#include "freertos/FreeRTOS.h"
#include "freertos/semphr.h"
#include "nvs.h"
#include <string.h>

static const char *TAG = "status_led";

#define LED_RMT_RESOLUTION 10000000
#define LED_T0H 4
#define LED_T0L 9
#define LED_T1H 8
#define LED_T1L 5
#define LED_RESET 3000

#define LED_NVS_NAMESPACE "esp-ai-kv"
#define LED_NVS_KEY       "status_led_on"   // 0/1，默认 0（关闭）

static const status_led_config_t *s_cfg = NULL;
static rmt_channel_handle_t s_chan = NULL;
static rmt_encoder_handle_t s_encoder = NULL;
static SemaphoreHandle_t s_lock = NULL;
static status_led_mode_t s_mode = STATUS_LED_MODE_OFF;   // 当前实际点亮的状态
static status_led_mode_t s_want_mode = STATUS_LED_MODE_OFF;  // 会话期望的状态
static bool s_enabled = false;                          // 总开关，默认关闭

static void led_transmit_grb(uint8_t r, uint8_t g, uint8_t b)
{
    if (!s_chan || !s_encoder) return;

    if (s_lock) xSemaphoreTake(s_lock, portMAX_DELAY);

    /* GRB 顺序 + 亮度缩放 */
    uint32_t bright = s_cfg ? s_cfg->brightness : 255;
    uint8_t data[3] = {
        (uint8_t)((uint32_t)g * bright / 255),
        (uint8_t)((uint32_t)r * bright / 255),
        (uint8_t)((uint32_t)b * bright / 255),
    };

    rmt_symbol_word_t symbols[25];
    int idx = 0;
    for (int i = 0; i < 3; i++) {
        uint8_t byte = data[i];
        for (int bit = 7; bit >= 0; bit--) {
            bool one = (byte & (1 << bit)) != 0;
            symbols[idx].level0 = 1;
            symbols[idx].duration0 = one ? LED_T1H : LED_T0H;
            symbols[idx].level1 = 0;
            symbols[idx].duration1 = one ? LED_T1L : LED_T0L;
            idx++;
        }
    }
    /* 复位：保持低电平 >50µs，WS2812B 要求 >280µs 更稳 */
    symbols[idx].level0 = 0;
    symbols[idx].duration0 = LED_RESET;
    symbols[idx].level1 = 0;
    symbols[idx].duration1 = 0;
    idx++;

    rmt_transmit_config_t tx_cfg = {
        .loop_count = 0,
        .flags.eot_level = 0,
    };
    esp_err_t err = rmt_transmit(s_chan, s_encoder, symbols,
                                 (size_t)idx * sizeof(rmt_symbol_word_t), &tx_cfg);
    if (err == ESP_OK) {
        rmt_tx_wait_all_done(s_chan, pdMS_TO_TICKS(20));
    }

    if (s_lock) xSemaphoreGive(s_lock);
}

esp_err_t extras_status_led_init(const void *config)
{
    s_cfg = (const status_led_config_t *)config;
    if (!s_cfg || s_cfg->gpio < 0) return ESP_ERR_INVALID_ARG;

    rmt_tx_channel_config_t chan_cfg = {
        .gpio_num = s_cfg->gpio,
        .clk_src = RMT_CLK_SRC_DEFAULT,
        .resolution_hz = LED_RMT_RESOLUTION,
        .mem_block_symbols = 64,
        .trans_queue_depth = 1,
        .flags.invert_out = false,
        .flags.with_dma = false,
    };
    esp_err_t err = rmt_new_tx_channel(&chan_cfg, &s_chan);
    if (err != ESP_OK) {
        ESP_LOGE(TAG, "RMT 通道创建失败 (GPIO%d): %s", s_cfg->gpio, esp_err_to_name(err));
        s_chan = NULL;
        return err;
    }

    rmt_copy_encoder_config_t enc_cfg = {};
    err = rmt_new_copy_encoder(&enc_cfg, &s_encoder);
    if (err != ESP_OK) {
        rmt_del_channel(s_chan);
        s_chan = NULL;
        return err;
    }

    err = rmt_enable(s_chan);
    if (err != ESP_OK) {
        rmt_del_encoder(s_encoder);
        rmt_del_channel(s_chan);
        s_encoder = NULL;
        s_chan = NULL;
        return err;
    }

    s_lock = xSemaphoreCreateMutex();

    // 总开关默认关闭；上次用 AI 打开过则从 NVS 恢复
    int32_t saved_on = 0;
    nvs_handle_t h;
    if (nvs_open(LED_NVS_NAMESPACE, NVS_READONLY, &h) == ESP_OK) {
        nvs_get_i32(h, LED_NVS_KEY, &saved_on);
        nvs_close(h);
    }
    s_enabled = (saved_on != 0);
    s_want_mode = STATUS_LED_MODE_OFF;
    s_mode = STATUS_LED_MODE_OFF;
    led_transmit_grb(0, 0, 0);

    ESP_LOGI(TAG, "WS2812 状态灯就绪 (GPIO%d, 亮度 %d, 总开关=%s)",
             s_cfg->gpio, s_cfg->brightness, s_enabled ? "开" : "关");
    return ESP_OK;
}

void extras_status_led_deinit(void)
{
    if (s_chan) {
        rmt_disable(s_chan);
        rmt_del_channel(s_chan);
        s_chan = NULL;
    }
    if (s_encoder) {
        rmt_del_encoder(s_encoder);
        s_encoder = NULL;
    }
    if (s_lock) {
        vSemaphoreDelete(s_lock);
        s_lock = NULL;
    }
    s_cfg = NULL;
    s_mode = STATUS_LED_MODE_OFF;
}

static void led_apply_mode(status_led_mode_t mode)
{
    if (mode == s_mode) return;
    s_mode = mode;

    switch (mode) {
    case STATUS_LED_MODE_LISTENING:
        led_transmit_grb(s_cfg->listening_r, s_cfg->listening_g, s_cfg->listening_b);
        break;
    case STATUS_LED_MODE_SPEAKING:
        led_transmit_grb(s_cfg->speaking_r, s_cfg->speaking_g, s_cfg->speaking_b);
        break;
    case STATUS_LED_MODE_OFF:
    default:
        led_transmit_grb(0, 0, 0);
        break;
    }
}

void status_led_set_mode(status_led_mode_t mode)
{
    if (!s_cfg || !s_chan) return;   // 板型未挂载状态灯
    s_want_mode = mode;
    // 总开关关闭时只记住会话状态，不点亮；AI 打开后立即恢复当前状态
    led_apply_mode(s_enabled ? mode : STATUS_LED_MODE_OFF);
}

void status_led_set_enabled(bool enabled)
{
    if (!s_cfg || !s_chan) return;
    s_enabled = enabled;

    nvs_handle_t h;
    if (nvs_open(LED_NVS_NAMESPACE, NVS_READWRITE, &h) == ESP_OK) {
        nvs_set_i32(h, LED_NVS_KEY, enabled ? 1 : 0);
        nvs_commit(h);
        nvs_close(h);
    }

    led_apply_mode(s_enabled ? s_want_mode : STATUS_LED_MODE_OFF);
    ESP_LOGI(TAG, "状态灯%s", enabled ? "已打开" : "已关闭");
}

bool status_led_is_enabled(void)
{
    return s_enabled;
}
