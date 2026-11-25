#include "keys.h"

#include "boards/board_interface.h"
#include "config.h"
#include "eeui_port.h"
#include "intercom.h"
#include "launcher.h"
#include "power_manager.h"
#include "settings_mode.h"

#include "driver/gpio.h"
#include "esp_log.h"
#include "esp_timer.h"
#include "freertos/FreeRTOS.h"
#include "freertos/queue.h"
#include "freertos/task.h"
#include "nvs.h"

#include <math.h>
#include <stdbool.h>
#include <stdint.h>
#include <stdio.h>

#define TAG "keys"

#define KEY_POLL_MS        10
#define KEY_DEBOUNCE_CNT   3      // 3 × 10ms = 30ms 消抖
#define KEY_REPEAT_DELAY   700    // 长按 700ms 后开始连发
#define KEY_REPEAT_PERIOD  150
#define KEY_GAME_LONG_MS   800    // 游戏模式下长按 B 的判定时间（返回菜单）
#define VOLUME_STEP        0.1f

typedef struct {
    int gpio;
    float delta;
    const char *name;
    int raw;
    int stable_cnt;
    bool pressed;
    bool long_sent;
    int64_t next_repeat_ms;
    char event;
} volume_key_t;

static volume_key_t s_keys[2];
static int s_key_count;
static bool s_volume_dirty;
static volatile bool s_game_mode;
static volatile bool s_in_game;
static QueueHandle_t s_event_q;

void keys_set_game_mode(bool on)
{
    s_game_mode = on;
    if (s_event_q) {
        xQueueReset(s_event_q);
    }
    if (on) {
        // 进入游戏模式时清理按下状态，避免残留的长按连发
        for (int i = 0; i < s_key_count; i++) {
            s_keys[i].pressed = false;
        }
    }
    ESP_LOGI(TAG, "游戏按键模式: %s", on ? "开启" : "关闭");
}

bool keys_game_mode_active(void)
{
    return s_game_mode;
}

void keys_set_in_game(bool on)
{
    s_in_game = on;
}

bool keys_in_game(void)
{
    return s_in_game;
}

bool keys_push_event(char ev)
{
    if (!s_event_q || ev == 0) return false;
    return xQueueSend(s_event_q, &ev, 0) == pdTRUE;
}

char keys_poll_event(void)
{
    if (!s_event_q) {
        return 0;
    }
    char ev = 0;
    return xQueueReceive(s_event_q, &ev, 0) == pdTRUE ? ev : 0;
}

bool keys_a_down(void)
{
    for (int i = 0; i < s_key_count; i++) {
        if (s_keys[i].event == 'a') {
            return gpio_get_level(s_keys[i].gpio) == 0;
        }
    }
    return false;
}

bool keys_b_down(void)
{
    for (int i = 0; i < s_key_count; i++) {
        if (s_keys[i].event == 'b') {
            return gpio_get_level(s_keys[i].gpio) == 0;
        }
    }
    return false;
}

/* BOOT 是否被 UI 占用（统一判断，wakeup 与各界面共用）。
   注意不包含游戏模式：游戏里 BOOT 的短按/长按由 wakeup 转成游戏事件，
   仍需走正常的按下沿检测。 */
bool keys_boot_owned_by_ui(void)
{
    return launcher_is_active() || settings_mode_is_active() || intercom_is_active() ||
           eeui_port_missed_call_visible() || eeui_port_msg_popup_visible() ||
           eeui_port_ota_visible();
}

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
            ESP_LOGW(TAG, "音量保存失败: %s", esp_err_to_name(ret));
        }
        nvs_close(h);
    }
}

static void volume_step(float delta)
{
    float vol = audio_get_volume() + delta;
    if (vol < 0.0f) {
        vol = 0.0f;
    } else if (vol > 1.0f) {
        vol = 1.0f;
    }
    vol = roundf(vol * 10.0f) / 10.0f;

    audio_set_volume(vol);
    eeui_port_render_volume(vol);
    s_volume_dirty = true;
    ESP_LOGI(TAG, "音量 %.0f%%", vol * 100.0f);
}

static void keys_task(void *arg)
{
    /* BOOT 键只在这里做"唤醒屏幕"监听：任何界面/状态下按下都恢复亮度，
       且只读 GPIO，不影响各页面自己的 BOOT 逻辑 */
    const board_config_t *cfg = board_get_config();
    const int boot_gpio = cfg ? cfg->wake_button_gpio : -1;
    int boot_last = boot_gpio >= 0 ? gpio_get_level(boot_gpio) : 1;

    while (1) {
        int64_t now = esp_timer_get_time() / 1000;
        /* 未接来电弹窗 / OTA 升级页期间：A/B 不调音量、不产生游戏按键事件 */
        bool popup = eeui_port_missed_call_visible() || eeui_port_msg_popup_visible() || eeui_port_ota_visible();

        /* 任意按键（A/B/BOOT）按下 → 立即退出省电熄屏/变暗并恢复原亮度 */
        if (boot_gpio >= 0) {
            int lv = gpio_get_level(boot_gpio);
            if (lv != boot_last) {
                boot_last = lv;
                if (lv == 0) power_manager_notify_user_activity();
            }
        }

        for (int i = 0; i < s_key_count; i++) {
            volume_key_t *k = &s_keys[i];
            int level = gpio_get_level(k->gpio);

            if (level != k->raw) {
                k->raw = level;
                k->stable_cnt = 0;
                now = esp_timer_get_time() / 1000;
            } else if (k->stable_cnt < KEY_DEBOUNCE_CNT) {
                k->stable_cnt++;
                if (k->stable_cnt == KEY_DEBOUNCE_CNT) {
                    now = esp_timer_get_time() / 1000;
                    if (level == 0) {
                        /* A/B 按下沿同样立即恢复熄屏亮度（先于各种界面逻辑） */
                        power_manager_notify_user_activity();
                    }
                    if (popup) {
                        k->pressed = false;
                        k->long_sent = true;
                    } else if (s_game_mode) {
                        // 游戏模式：按键只产生事件供 Lua 读取，不调音量
                        k->pressed = (level == 0);
                        if (level == 0) {
                            k->long_sent = false;
                            k->next_repeat_ms = now + KEY_GAME_LONG_MS;
                            if (s_event_q) {
                                xQueueSend(s_event_q, &k->event, 0);
                            }
                        }
                    } else if (level == 0) {
                        volume_step(k->delta);
                        k->pressed = true;
                        k->next_repeat_ms = now + KEY_REPEAT_DELAY;
                    } else if (k->pressed) {
                        k->pressed = false;
                        if (s_volume_dirty) {
                            save_volume(audio_get_volume());
                            s_volume_dirty = false;
                        }
                    }
                }
            } else if (!popup && !s_game_mode && k->pressed && level == 0 && now >= k->next_repeat_ms) {
                volume_step(k->delta);
                k->next_repeat_ms = now + KEY_REPEAT_PERIOD;
            } else if (!popup && s_game_mode && k->pressed && level == 0 && !k->long_sent
                       && now >= k->next_repeat_ms) {
                // 游戏模式：B 长按 800ms 产生 'l' 事件（返回游戏菜单）
                if (k->event == 'b' && s_event_q) {
                    char ev = 'l';
                    k->long_sent = true;
                    xQueueSend(s_event_q, &ev, 0);
                }
            }
        }

        vTaskDelay(pdMS_TO_TICKS(KEY_POLL_MS));
    }
}

void keys_init(void)
{
    const board_config_t *cfg = board_get_config();
    if (!cfg) {
        return;
    }

    s_key_count = 0;
    if (cfg->volume_up_gpio >= 0) {
        s_keys[s_key_count++] = (volume_key_t){
            .gpio = cfg->volume_up_gpio,
            .delta = VOLUME_STEP,
            .name = "A",
            .raw = 1,
            .event = 'a',
        };
    }
    if (cfg->volume_down_gpio >= 0) {
        s_keys[s_key_count++] = (volume_key_t){
            .gpio = cfg->volume_down_gpio,
            .delta = -VOLUME_STEP,
            .name = "B",
            .raw = 1,
            .event = 'b',
        };
    }
    if (s_key_count == 0) {
        return;
    }

    uint64_t mask = 0;
    for (int i = 0; i < s_key_count; i++) {
        mask |= (1ULL << s_keys[i].gpio);
    }
    gpio_config_t io = {
        .pin_bit_mask = mask,
        .mode = GPIO_MODE_INPUT,
        .pull_up_en = GPIO_PULLUP_ENABLE,
        .pull_down_en = GPIO_PULLDOWN_DISABLE,
        .intr_type = GPIO_INTR_DISABLE,
    };
    if (gpio_config(&io) != ESP_OK) {
        ESP_LOGW(TAG, "音量按键 GPIO 配置失败");
        return;
    }

    if (!s_event_q) {
        s_event_q = xQueueCreate(8, sizeof(char));
    }
    xTaskCreate(keys_task, "keys", 3072, NULL, 3, NULL);
    ESP_LOGI(TAG, "音量按键已启动: A=GPIO%d(+), B=GPIO%d(-)",
             s_keys[0].gpio, s_key_count > 1 ? s_keys[1].gpio : -1);
}
