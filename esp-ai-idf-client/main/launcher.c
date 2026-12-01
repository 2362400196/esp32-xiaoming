/**
 * launcher.c - 开机选择菜单
 *
 * 屏幕显示两个卡片（AI 聊天 / 游戏），A/B 左右切换高亮，BOOT 短按确认。
 * 菜单期间：
 *   - 按键进入游戏事件模式，避免 A/B 误调音量
 *   - wakeup.c 通过 launcher_is_active() 跳过 BOOT 唤醒与长按切换
 */
#include "launcher.h"

#include <stdio.h>
#include <string.h>

#include "board_compat.h"
#include "config.h"
#include "driver/gpio.h"
#include "eeui_port.h"
#include "esp_log.h"
#include "esp_timer.h"
#include "freertos/FreeRTOS.h"
#include "freertos/task.h"
#include "freertos/idf_additions.h"  /* xTaskCreatePinnedToCoreWithCaps */
#include "keys.h"
#include "game_mode.h"
#include "intercom.h"
#include "settings_mode.h"
#include "weather_app.h"

static const char *TAG = "launcher";

#define LAUNCHER_TIMEOUT_US   (12LL * 1000 * 1000)
#define LAUNCHER_POLL_MS      20
#define LAUNCHER_CHOICE_COUNT 7

/* 选中项名称（日志/调试用；原先是一串嵌套三元，加第 7 项后没法维护） */
static const char *launcher_choice_name(int sel)
{
    switch (sel) {
    case LAUNCHER_CHOICE_GAMES:    return "游戏";
    case LAUNCHER_CHOICE_STORE:    return "应用商店";
    case LAUNCHER_CHOICE_EBOOK:    return "电子书";
    case LAUNCHER_CHOICE_INTERCOM: return "好友";
    case LAUNCHER_CHOICE_SETTINGS: return "设置";
    case LAUNCHER_CHOICE_WEATHER:  return "天气";
    default:                       return "AI 聊天";
    }
}

static volatile bool s_launcher_active = false;
static volatile bool s_task_running = false;
/* 语音唤醒命中时由主循环请求关闭菜单（菜单任务在 20ms 轮询里看到后退出） */
static volatile bool s_dismiss_requested = false;
/* 菜单被唤醒打断：会话结束后要回到菜单 */
static volatile bool s_reopen_after_session = false;

bool launcher_is_active(void)
{
    return s_launcher_active;
}

bool launcher_keep_foreground(void)
{
    /* 菜单和游戏/电子书都把 AI 界面挂起了（ui_suspended），
       唤醒时保持页面不动，会话只在后台出声，不打断用户正在看的内容。 */
    return s_launcher_active || game_mode_active();
}

/* 绑定码提示弹窗：交互与升级询问框一致（短按 BOOT 切换选项，长按确认）。
   确认/取消都只收起弹窗，不改变绑定状态；绑定完成由服务端连接状态决定。
   仅在菜单任务内调用（launcher 处于激活态，wakeup 不会消费 BOOT）。 */
static bool launcher_bind_prompt_dialog(void)
{
    const board_config_t *cfg = board_get_config();
    if (!cfg || cfg->wake_button_gpio < 0) return true;

    eeui_port_bind_prompt_show(device_bind_code());

    /* 当前弹窗上显示的绑定码：服务端重连下发新码时刷新 */
    char shown_code[32] = "";
    snprintf(shown_code, sizeof(shown_code), "%s", device_bind_code());

    int gpio = cfg->wake_button_gpio;
    int sel = 0;                                 // 0=确认 1=取消
    /* 消抖：绑定码弹窗里抖动会把"短按切换选项"触发两次 */
    keys_edge_t ebt;
    keys_edge_init(&ebt, gpio);
    bool boot_prev = keys_edge_down(&ebt);        // 弹窗出现时已按住的键不算
    int64_t press_us = 0;
    bool long_done = false;
    bool confirm = false;

    for (;;) {
        /* 后台已完成绑定（服务端接纳连接、待绑定标记被清除）：自动收起弹窗 */
        if (!device_bind_pending()) {
            ESP_LOGI(TAG, "检测到后台已完成绑定，自动关闭绑定码弹窗");
            confirm = true;
            break;
        }
        /* 旧绑定码过期后，服务端每次探测重连都会下发新码：实时刷新显示 */
        if (device_bind_code()[0] != '\0' &&
            strncmp(shown_code, device_bind_code(), sizeof(shown_code)) != 0) {
            snprintf(shown_code, sizeof(shown_code), "%s", device_bind_code());
            eeui_port_bind_prompt_update_code(shown_code);
            ESP_LOGI(TAG, "绑定码已刷新：%s", shown_code);
        }

        keys_edge_poll(&ebt);
        bool boot = keys_edge_down(&ebt);
        int64_t now = esp_timer_get_time();

        if (boot && !boot_prev) {
            press_us = now;
            long_done = false;
        }
        if (boot && !long_done && press_us != 0 && (now - press_us) >= 800 * 1000) {
            long_done = true;
            confirm = (sel == 0);
            ESP_LOGW(TAG, "绑定码弹窗长按确认：%s", confirm ? "确认" : "取消");
            break;
        }
        if (!boot && boot_prev && !long_done && press_us != 0) {
            int64_t dur = now - press_us;
            if (dur >= 50 * 1000 && dur < 800 * 1000) {
                sel ^= 1;
                eeui_port_bind_prompt_choice(sel);
                ESP_LOGI(TAG, "绑定码弹窗选项切换为：%s", sel == 0 ? "确认" : "取消");
            }
            press_us = 0;
        }
        boot_prev = boot;
        vTaskDelay(pdMS_TO_TICKS(LAUNCHER_POLL_MS));
    }

    // 等松手再收起弹窗，避免同一次按键被菜单再消费一次
    for (int i = 0; i < 150 && gpio_get_level(gpio) == 0; i++) {
        vTaskDelay(pdMS_TO_TICKS(LAUNCHER_POLL_MS));
    }
    vTaskDelay(pdMS_TO_TICKS(120));
    eeui_port_bind_prompt_hide();
    return confirm;
}

int launcher_run(void)
{
    if (!display_has_graphic()) return LAUNCHER_CHOICE_AI;

    const board_config_t *cfg = board_get_config();
    if (!cfg) return LAUNCHER_CHOICE_AI;

    int gpio_a = cfg->volume_up_gpio;
    int gpio_b = cfg->volume_down_gpio;
    int gpio_boot = cfg->wake_button_gpio;
    if (gpio_a < 0 || gpio_b < 0 || gpio_boot < 0) {
        /* 板型没配按键时静默 return 会让屏幕「一片空白」：
           开机流程已把 AI 界面挂起，菜单又不创建，只剩 lv_scr_act() 底色。
           新板型适配时最容易漏这一项，这里必须把原因打出来。 */
        ESP_LOGE(TAG, "跳过开机菜单：板型按键未配置 (A=%d B=%d BOOT=%d)，"
                      "请检查板型文件的 BOARD_BATTERY_KEYS",
                 gpio_a, gpio_b, gpio_boot);
        return LAUNCHER_CHOICE_AI;
    }

    ESP_LOGI(TAG, "显示开机菜单（A/B 切换，BOOT 确认）");
    s_launcher_active = true;
    keys_set_game_mode(true);   /* 屏蔽音量键，A/B 只产生事件 */
    eeui_port_set_ui_suspended(true);  /* 菜单期间屏蔽表情/下载进度等后台 UI */

    int sel = 0;
    eeui_port_show_launcher(sel);

    /* 从长按 BOOT 进入时按键还按着，先等松手，避免被立刻当成"确认" */
    int64_t wait_us = esp_timer_get_time();
    while (gpio_get_level(gpio_boot) == 0 &&
           (esp_timer_get_time() - wait_us) < 3000 * 1000) {
        vTaskDelay(pdMS_TO_TICKS(LAUNCHER_POLL_MS));
    }

    int64_t start_us = esp_timer_get_time();
    int choice = LAUNCHER_CHOICE_AI;
    bool done = false;
    bool boot_block = false;   /* 未接弹窗期间的按键不落到菜单上 */

    /* A/B 走统一消抖：机械抖动会被当成"又按了一下"，表现是一次按下翻两格 */
    keys_edge_t ea, eb;
    keys_edge_init(&ea, gpio_a);
    keys_edge_init(&eb, gpio_b);
    keys_edge_sync(&ea);
    keys_edge_sync(&eb);
    int64_t boot_confirm_us = 0;   /* 确认冷却：防止松手抖动触发二次确认 */

    while (!done) {
        /* 语音唤醒命中：菜单立刻让位给 AI 会话（主循环 handle_wakeup 发起） */
        if (s_dismiss_requested) {
            ESP_LOGI(TAG, "语音唤醒，功能菜单让出前台");
            s_dismiss_requested = false;
            choice = LAUNCHER_CHOICE_AI;
            done = true;
            break;
        }

        /* 对讲（来电/通话）优先级最高：菜单立即让步退出，不再周期性置顶，
           否则来电弹窗会被菜单反复盖住（用户看到"弹窗有时候不弹出来"）。
           这里不恢复 UI 挂起/按键模式，统一交给对讲自身接管。 */
        if (intercom_is_active()) {
            ESP_LOGI(TAG, "对讲激活，功能菜单让出前台");
            eeui_port_hide_launcher();
            s_launcher_active = false;
            return LAUNCHER_CHOICE_AI;
        }

        int ev_a = keys_edge_poll(&ea);
        int ev_b = keys_edge_poll(&eb);

        /* 未接来电/新消息弹窗 / OTA 升级页在前台时：菜单不抢焦点、不置顶、不响应按键，
           按键只用于关弹窗；升级结束或弹窗关闭后仍回到原来的菜单界面 */
        if (eeui_port_missed_call_visible() || eeui_port_msg_popup_visible() ||
            eeui_port_ota_visible()) {
            boot_block = true;
            vTaskDelay(pdMS_TO_TICKS(LAUNCHER_POLL_MS));
            continue;
        }
        /* 弹窗关闭时 BOOT 可能还按着：等松手，避免被当成确认 */
        if (boot_block) {
            if (gpio_get_level(gpio_boot) == 0) {
                vTaskDelay(pdMS_TO_TICKS(LAUNCHER_POLL_MS));
                continue;
            }
            boot_block = false;
        }

        /* 联网后服务端下发 show_bind_code：进入系统后自动弹一次绑定码提示，
           确认/取消均收起弹窗，菜单继续保留 */
        char bind_code[32];
        if (device_bind_popup_pending(bind_code, sizeof(bind_code))) {
            ESP_LOGW(TAG, "收到绑定码 %s：弹窗提示用户绑定", bind_code);
            launcher_bind_prompt_dialog();
            keys_edge_sync(&ea);
            keys_edge_sync(&eb);
            continue;
        }

        if (ev_a == KEYS_EDGE_PRESS) {
            /* A：下一个 */
            sel = (sel + 1) % LAUNCHER_CHOICE_COUNT;
            eeui_port_show_launcher(sel);
        }
        if (ev_b == KEYS_EDGE_PRESS) {
            /* B：上一个 */
            sel = (sel + LAUNCHER_CHOICE_COUNT - 1) % LAUNCHER_CHOICE_COUNT;
            eeui_port_show_launcher(sel);
        }

        if (gpio_get_level(gpio_boot) == 0) {
            int64_t press_us = esp_timer_get_time();
            /* 确认冷却：短时间内的第二次"按下"视为同一次按键的抖动 */
            if (boot_confirm_us != 0 && (press_us - boot_confirm_us) < 300 * 1000) {
                vTaskDelay(pdMS_TO_TICKS(LAUNCHER_POLL_MS));
                continue;
            }
            /* 等松手，避免同一次按键再触发唤醒/长按逻辑 */
            while (gpio_get_level(gpio_boot) == 0 &&
                   (esp_timer_get_time() - start_us) < LAUNCHER_TIMEOUT_US) {
                vTaskDelay(pdMS_TO_TICKS(LAUNCHER_POLL_MS));
            }
            /* 松手后再多等两个采样周期：机械抖动会让这里读到一瞬间的"松开"，
               紧接着又变回按下，于是同一次按压被确认两次 */
            for (int i = 0; i < 4; i++) {
                vTaskDelay(pdMS_TO_TICKS(LAUNCHER_POLL_MS));
                if (gpio_get_level(gpio_boot) == 0) {
                    while (gpio_get_level(gpio_boot) == 0) {
                        vTaskDelay(pdMS_TO_TICKS(LAUNCHER_POLL_MS));
                    }
                    i = 0;
                }
            }
            boot_confirm_us = esp_timer_get_time();
            ESP_LOGI(TAG, "BOOT 确认：%s", launcher_choice_name(sel));
            /* 松手后停一会儿：让 wakeup 任务在菜单期间采样到"已松开"，
               否则同一次按键会被当成菜单里的短按（会直接开始第一个游戏） */
            vTaskDelay(pdMS_TO_TICKS(150));
            if ((esp_timer_get_time() - press_us) < 50 * 1000) {
                /* 抖动，继续等待 */
                continue;
            }
            /* 未绑定服务端：选「AI 聊天」不进入 AI 页面，只弹绑定码提示，
               确认/取消后回到功能选择菜单（绑定完成后才允许进入） */
            if (sel == LAUNCHER_CHOICE_AI && device_bind_pending() &&
                device_bind_code()[0] != '\0') {
                ESP_LOGW(TAG, "设备未绑定，拦截进入 AI 聊天，弹窗提示绑定码");
                launcher_bind_prompt_dialog();
                vTaskDelay(pdMS_TO_TICKS(150));
                keys_edge_sync(&ea);
                keys_edge_sync(&eb);
                continue;
            }
            choice = sel;
            done = true;
            break;
        }

        if ((esp_timer_get_time() - start_us) >= LAUNCHER_TIMEOUT_US) {
            /* 菜单是主界面：不自动跳转，保持显示直到用户选择 */
            start_us = esp_timer_get_time();
        }

        /* 不再每 500ms 重绘菜单：实测频繁重绘会干扰麦克风（唤醒检测失效）。
           菜单只在按键切换时刷新，另由 eeui_port_show_launcher 内部做"被覆盖才置顶"。 */

        vTaskDelay(pdMS_TO_TICKS(LAUNCHER_POLL_MS));
    }

    eeui_port_hide_launcher();
    s_launcher_active = false;
    if (choice == LAUNCHER_CHOICE_AI) {
        keys_set_game_mode(false);
        eeui_port_set_ui_suspended(false);
        /* 全屏应用期间跳过的 OTA 检查在这里补做（任务内部自带延时，非阻塞） */
        websocket_trigger_ota_check();
    }
    return choice;
}

/* 功能入口专用任务：栈必须在内部 RAM。
   游戏/电子书/好友/设置在进入时都会读 NVS、SPIFFS 或 SD 目录，flash 关 cache
   期间 IDF 断言 esp_task_stack_is_sane_cache_disabled() 要求当前任务栈在内部
   RAM；而菜单任务 launcher 的栈在 PSRAM，所以入口一律派发到本任务执行。
   （memfix31 实测：设置 → WiFi 网络 必现 rst:0xc；memfix32：好友入口同样必现） */
static void launcher_entry_task(void *arg)
{
    int choice = (int)(intptr_t)arg;

    if (choice == LAUNCHER_CHOICE_GAMES) {
        ESP_LOGI(TAG, "功能入口：游戏（内部栈）");
        game_mode_enter();
    } else if (choice == LAUNCHER_CHOICE_STORE) {
        ESP_LOGI(TAG, "功能入口：应用商店（内部栈）");
        /* 注意：game_mode_enter_store() 内部是 game_mode_enter_file() →
           lua_commands_start_file()，只是把 store.lua 投给 Lua 队列后**立即返回**，
           并不会阻塞。所以这里千万不能再跟一句 launcher_open_async()：
           那会在商店刚建好 2ms 后就把桌面画回去，把商店盖住
           （现场表现：按 BOOT 菜单闪一下又回到桌面，像"点了没反应"）。
           退出商店走长按 BOOT：此时 keys_in_game() 为 false，
           wakeup 会调 game_mode_exit() + launcher_open_async()，
           与游戏菜单（menu.lua）的退出路径完全一致。 */
        game_mode_enter_store();
    } else if (choice == LAUNCHER_CHOICE_EBOOK) {
        ESP_LOGI(TAG, "功能入口：电子书（内部栈）");
        game_mode_enter_file(LAUNCHER_EBOOK_PATH);
    } else if (choice == LAUNCHER_CHOICE_INTERCOM) {
        ESP_LOGI(TAG, "功能入口：好友（内部栈）");
        intercom_open();
    } else if (choice == LAUNCHER_CHOICE_SETTINGS) {
        ESP_LOGI(TAG, "功能入口：设置（内部栈）");
        settings_mode_enter();      /* 阻塞，长按 BOOT 退出 */
        s_task_running = false;
        launcher_open_async();      /* 退出设置后回到功能选择菜单 */
        vTaskDelete(NULL);
        return;
    } else if (choice == LAUNCHER_CHOICE_WEATHER) {
        ESP_LOGI(TAG, "功能入口：天气（内部栈）");
        weather_app_enter();        /* 阻塞，长按 BOOT 退出 */
        s_task_running = false;
        launcher_open_async();      /* 退出天气后回到功能选择菜单 */
        vTaskDelete(NULL);
        return;
    }
    s_task_running = false;
    vTaskDelete(NULL);
}

static void launcher_async_task(void *arg)
{
    int choice = launcher_run();
    if (choice != LAUNCHER_CHOICE_AI) {
        /* s_task_running 保持 true：入口运行期间不允许重开菜单。
           游戏/电子书/好友入口自行接管界面；设置页退出后由入口任务回菜单。 */
        if (xTaskCreatePinnedToCore(launcher_entry_task, "entry", 8192,
                                    (void *)(intptr_t)choice, 3, NULL,
                                    BOARD_TASK_CORE_0) != pdPASS) {
            ESP_LOGE(TAG, "创建功能入口任务失败");
            s_task_running = false;
        }
        vTaskDelete(NULL);
        return;
    }
    if (!s_reopen_after_session) {
        /* 兜底：菜单没显示起来时（如板型按键没配），launcher_run 会提前 return，
           跳过了下面 283 行的解除挂起，ui_suspended 一直是 true →
           display_show_emotion 被丢弃，屏幕停在空白底色（看着就是"一片白"）。
           set_ui_suspended 是幂等的，正常路径重复调用无副作用。 */
        keys_set_game_mode(false);
        eeui_port_set_ui_suspended(false);
        websocket_trigger_ota_check();   /* 补做全屏应用期间跳过的 OTA 检查 */
        /* 选「AI 聊天」：补一次待机渲染（开机期间 AI 界面被挂起，
           菜单关闭后需要恢复）。被语音唤醒打断时由会话接管，不覆盖界面。 */
        display_show_emotion("休息中");
        display_show_status("等待唤醒...");
    }
    s_task_running = false;
    vTaskDelete(NULL);
}

void launcher_open_async(void)
{
    if (s_task_running || s_launcher_active) return;
    s_task_running = true;
    /* 栈放 PSRAM：开机时内部 RAM 最大连续块常不足 4KB，用内部栈会创建失败
       导致开机菜单根本不显示（实测 memfix24：创建功能选择任务失败）。
       栈给 10KB：选「AI 聊天」后本任务要调 display_show_emotion，
       表情 GIF 存在时 lv_gif_set_src 会同步解码首帧，4KB 栈实测溢出重启
       （memfix32：表情下载完成后菜单选 AI 聊天，launcher 栈溢出 rst:0xc）。 */
    if (xTaskCreatePinnedToCoreWithCaps(launcher_async_task, "launcher", 10240, NULL, 3,
                                        NULL, BOARD_TASK_CORE_0,
                                        BOARD_STACK_CAPS_AUDIO) != pdPASS) {
        s_task_running = false;
        ESP_LOGE(TAG, "创建功能选择任务失败");
    }
}

void launcher_dismiss_for_wake(void)
{
    if (!s_launcher_active) return;
    /* 标记会话结束后回菜单，再请求菜单任务退出 */
    s_reopen_after_session = true;
    s_dismiss_requested = true;
    /* 最多等 100ms 让菜单任务完成清理（隐藏菜单 + 恢复 UI 挂起/按键模式），
       否则紧随其后的"聆听中"渲染可能被 ui_suspended 丢掉 */
    for (int i = 0; i < 20 && s_launcher_active; i++) {
        vTaskDelay(pdMS_TO_TICKS(5));
    }
}

void launcher_resume_after_session(void)
{
    if (!s_reopen_after_session) return;
    s_reopen_after_session = false;
    launcher_open_async();
}
