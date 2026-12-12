/**
 * launcher.c - 开机选择菜单
 *
 * 屏幕显示两个卡片（AI 聊天 / 游戏），A/B 左右切换高亮，BOOT 短按确认。
 * 菜单期间：
 *   - 按键进入游戏事件模式，避免 A/B 误调音量
 *   - wakeup.c 通过 launcher_is_active() 跳过 BOOT 唤醒与长按切换
 */
#include "launcher.h"
#include "launcher_apps.h"

#include <stdio.h>
#include <string.h>
#include <sys/stat.h>

#include "board_compat.h"
#include "config.h"
#include "driver/gpio.h"
#include "eeui_port.h"
#include "esp_log.h"
#include "esp_timer.h"
#include "freertos/FreeRTOS.h"
#include "freertos/task.h"
#include "freertos/semphr.h"
#include "freertos/idf_additions.h"  /* xTaskCreatePinnedToCoreWithCaps */
#include "keys.h"
#include "game_mode.h"
#include "intercom.h"
#include "settings_mode.h"
#include "weather_app.h"

static const char *TAG = "launcher";

#define LAUNCHER_TIMEOUT_US   (12LL * 1000 * 1000)
#define LAUNCHER_POLL_MS      20

/* ── 注册表读取必须跑在内部 RAM 栈上 ──────────────────────────────
 * launcher_async_task 的栈在 PSRAM（见 launcher_open_async 的注释：内部 RAM
 * 最大连续块常不足 4KB，用内部栈菜单根本起不来）。而 fopen 读 SD 卡会走到
 * flash cache 关闭的临界区，IDF 的 esp_task_stack_is_sane_cache_disabled()
 * 要求当前任务栈在内部 RAM，否则直接断言 rst:0xc —— 表现就是开机无限重启。
 * memfix31（设置→WiFi）、memfix32（好友入口）踩过两次，所以入口一律派发到
 * 内部栈的 launcher_entry_task。这里同样派发，用信号量等结果。
 */
static SemaphoreHandle_t s_apps_load_sem = NULL;

static void launcher_apps_load_task(void *arg)
{
    launcher_apps_reload();
    if (s_apps_load_sem != NULL) xSemaphoreGive(s_apps_load_sem);
    vTaskDelete(NULL);
}

/* 同步读一次注册表；任何失败都按"没有动态应用"处理，绝不影响菜单显示 */
static void launcher_apps_load_sync(void)
{
    if (s_apps_load_sem == NULL) {
        s_apps_load_sem = xSemaphoreCreateBinary();
        if (s_apps_load_sem == NULL) {
            ESP_LOGW(TAG, "创建注册表信号量失败，按无动态应用处理");
            return;
        }
    }
    /* 清掉可能残留的脏信号，避免上一次超时后的 give 让这次立刻"假成功" */
    xSemaphoreTake(s_apps_load_sem, 0);

    /* 6KB：fopen/fread 走 VFS + FATFS，调用链本身就要 1~2KB，再加 cJSON 解析 */
    if (xTaskCreatePinnedToCore(launcher_apps_load_task, "apps_load", 6144,
                                NULL, 3, NULL, BOARD_TASK_CORE_0) != pdPASS) {
        ESP_LOGW(TAG, "创建注册表任务失败（内部 RAM 不足），按无动态应用处理");
        return;
    }
    if (xSemaphoreTake(s_apps_load_sem, pdMS_TO_TICKS(2000)) != pdTRUE) {
        ESP_LOGW(TAG, "注册表读取超时，按无动态应用处理");
    }
}

/* AI 装完/卸载完应用后由服务端 refresh_launcher 指令触发。
 *
 * 为什么不能只等"下次打开菜单"：AI 说完"已经卸载了"，屏幕上（桌面还在前台时）
 * 仍然是旧格子，用户得自己按一下键才消失，看着像没生效。
 *
 * 栈必须内部 RAM：launcher_apps_reload() 要 fopen/fread flash 上的注册表，
 * cache 关闭期间 PSRAM 栈会踩 esp_task_stack_is_sane_cache_disabled() 断言。
 */
static void launcher_apps_refresh_task(void *arg)
{
    /* reload 会 free 掉上一代图标像素，而菜单任务可能正好因为按键在重建格子
       （那边持有 LVGL 锁）。重读 + 重建必须在同一把锁下完成，否则会出现
       "图标内存刚被释放、另一任务还在 memcpy" 的野指针。
       锁是递归的，refresh_launcher 内部会再拿一次，不会死锁。 */
    bool locked = eeui_port_lvgl_lock(500);
    launcher_apps_reload();
    /* 桌面不在前台就别动界面：下次打开菜单本来就会重读，这里重建反而会
       在 AI 界面上盖出菜单。 */
    if (launcher_is_active()) {
        eeui_port_refresh_launcher();
    }
    if (locked) eeui_port_lvgl_unlock();
    vTaskDelete(NULL);
}

void launcher_apps_refresh_async(void)
{
    if (xTaskCreatePinnedToCore(launcher_apps_refresh_task, "apps_refresh", 6144,
                                NULL, 3, NULL, BOARD_TASK_CORE_0) != pdPASS) {
        ESP_LOGW(TAG, "刷新桌面失败（内部 RAM 不足），下次开菜单时会自动重读");
    }
}

/* 当前可选择的格子数（内置入口 + 动态应用）。
 *
 * 必须每次按键重算，不能进循环前算一次：
 * 菜单在前台时用户可以直接唤醒 AI（launcher_keep_foreground 让会话在后台跑），
 * AI 装完应用后 refresh_launcher 会在菜单开着的情况下重建网格。此时
 * launcher_apps_total_cells() 已经多了 1，而循环里缓存的旧值会让 A/B 只在旧
 * 范围里循环——图标画出来了，光标却永远移不上去（现场反馈"点不进去"）。
 * 优先用桌面实际建出来的格子数：那才是屏幕上真正能选的东西。
 */
static int launcher_selectable_cells(void)
{
    int n = eeui_port_launcher_cell_count();
    if (n <= 0) n = launcher_apps_total_cells();
    return n > 0 ? n : 1;
}

/* 选中项名称（日志/调试用；原先是一串嵌套三元，加第 7 项后没法维护） */
static const char *launcher_choice_name(int sel)
{
    /* 动态应用：日志里显示应用名，否则装完应用后确认日志会误写成「AI 聊天」 */
    if (sel >= LAUNCHER_CHOICE_COUNT) {
        const launcher_app_t *app = launcher_apps_at(sel - LAUNCHER_CHOICE_COUNT);
        if (app != NULL && app->name[0] != '\0') return app->name;
        return "动态应用";
    }
    switch (sel) {
    case LAUNCHER_CHOICE_GAMES:    return "游戏";
    case LAUNCHER_CHOICE_STORE:    return "应用商店";
    case LAUNCHER_CHOICE_CALENDAR: return "日历";
    case LAUNCHER_CHOICE_EBOOK:    return "电子书";
#ifdef CONFIG_FEATURE_INTERCOM
    case LAUNCHER_CHOICE_INTERCOM: return "好友";
#endif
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

    /* 动态应用入口：每次开菜单重读注册表，AI 装完应用不用重启就出现在桌面上。
       必须在 eeui_port_show_launcher 之前，格子数是它建 UI 的依据。
       走内部栈任务：本任务的栈在 PSRAM，直接 fopen 会触发 cache 断言重启。 */
    launcher_apps_load_sync();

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
            /* A：下一个（含动态应用格）。范围每次重算，见 launcher_selectable_cells */
            int total = launcher_selectable_cells();
            if (sel >= total) sel = total - 1;
            sel = (sel + 1) % total;
            eeui_port_show_launcher(sel);
        }
        if (ev_b == KEYS_EDGE_PRESS) {
            /* B：上一个（含动态应用格） */
            int total = launcher_selectable_cells();
            if (sel >= total) sel = total - 1;
            sel = (sel + total - 1) % total;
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

        /* 每 500ms 轻量刷新状态栏（时钟/WiFi 信号/服务状态灯/电量/充电律动）：
           不能整页重绘——实测频繁全屏重绘会干扰麦克风（唤醒检测失效），
           所以只走 eeui_port_launcher_status_tick（只动小部件，内部带变化检测）。
           这是状态栏之前"冻住不更新"的修复：充电图标、状态灯、电量数字现在
           都能实时变化，不需要再按一下按键才刷新。 */
        static int64_t last_status_us = 0;
        int64_t now_us = esp_timer_get_time();
        if (now_us - last_status_us >= 500 * 1000) {
            last_status_us = now_us;
            eeui_port_launcher_status_tick();
        }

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

    /* 动态应用（AI 现做、注册在 /sdcard/apps/registry.json 里的）排在所有内置
       入口之后，索引不会和枚举撞车，所以放在最前面单独判掉，不动下面的链。 */
    if (choice >= LAUNCHER_CHOICE_COUNT) {
        const launcher_app_t *app = launcher_apps_at(choice - LAUNCHER_CHOICE_COUNT);
        if (app == NULL) {
            ESP_LOGW(TAG, "动态应用索引越界: %d", choice);
            s_task_running = false;
            launcher_open_async();
            vTaskDelete(NULL);
            return;
        }
        ESP_LOGI(TAG, "功能入口：%s（内部栈）%s", app->name, app->script);
        struct stat st;
        if (stat(app->script, &st) != 0) {
            /* 注册表还在、脚本被删了（用户手动清过卡）：给提示，不要空画布跑 Lua */
            ESP_LOGW(TAG, "动态应用脚本不存在: %s", app->script);
            eeui_port_show_hint("应用文件丢失", "让 AI 重新装一次就好", NULL, 2200);
            s_task_running = false;
            launcher_open_async();
            vTaskDelete(NULL);
            return;
        }
        game_mode_enter_file(app->script);
        s_task_running = false;
        vTaskDelete(NULL);
        return;
    }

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
    } else
    if (choice == LAUNCHER_CHOICE_CALENDAR) {
        ESP_LOGI(TAG, "功能入口：日历（内部栈）");
        /* 日历是商店「软件」类安装的 Lua 脚本，与游戏同一目录：
           SD 卡优先、内置存储兜底。没装就直接跑 lua 会在空白画布上抛错，
           这里先给一句人话提示再回菜单。 */
        const char *path = NULL;
        struct stat st;
        if (stat(LAUNCHER_CALENDAR_SD, &st) == 0) {
            path = LAUNCHER_CALENDAR_SD;
        } else if (stat(LAUNCHER_CALENDAR_SPIFFS, &st) == 0) {
            path = LAUNCHER_CALENDAR_SPIFFS;
        }
        if (path == NULL) {
            ESP_LOGW(TAG, "日历未安装：%s 不存在", LAUNCHER_CALENDAR_SD);
            eeui_port_show_hint("日历还没装", "请到「应用商店 · 软件」下载",
                                NULL, 2200);
            s_task_running = false;
            launcher_open_async();
            vTaskDelete(NULL);
            return;
        }
        game_mode_enter_file(path);
    } else
    if (choice == LAUNCHER_CHOICE_EBOOK) {
        ESP_LOGI(TAG, "功能入口：电子书（内部栈）");
        game_mode_enter_file(LAUNCHER_EBOOK_PATH);
    } else
#ifdef CONFIG_FEATURE_INTERCOM
    if (choice == LAUNCHER_CHOICE_INTERCOM) {
        ESP_LOGI(TAG, "功能入口：好友（内部栈）");
        intercom_open();
    } else
#endif
    if (choice == LAUNCHER_CHOICE_SETTINGS) {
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
        TaskHandle_t entry_handle = NULL;
        if (xTaskCreatePinnedToCore(launcher_entry_task, "entry", 8192,
                                    (void *)(intptr_t)choice, 3, &entry_handle,
                                    BOARD_TASK_CORE_0) != pdPASS) {
            /* 内部 RAM 紧张（开机常态只剩几 KB 且最大块 <2KB）时 8KB 内部栈
               创建必然失败。回退 PSRAM 栈：入口任务只做转发/等待（游戏/设置
               的实际工作在各自子任务里），PSRAM 栈足够。 */
            ESP_LOGW(TAG, "内部栈不足，入口任务回退 PSRAM 栈");
            if (xTaskCreatePinnedToCoreWithCaps(launcher_entry_task, "entry",
                                                8192, (void *)(intptr_t)choice, 3,
                                                &entry_handle, BOARD_TASK_CORE_0,
                                                MALLOC_CAP_SPIRAM) != pdPASS) {
                /* 两条路都失败：绝不能停在挂起状态——菜单对象已被 UI-SUSPEND
                   隐藏，什么都不做就是"一片白屏"。恢复界面回菜单。 */
                ESP_LOGE(TAG, "创建功能入口任务失败（内部/PSRAM 均不足），恢复菜单");
                keys_set_game_mode(false);
                eeui_port_set_ui_suspended(false);
                websocket_trigger_ota_check();  /* 补做全屏应用期间跳过的 OTA 检查 */
                s_task_running = false;
                vTaskDelete(NULL);
                return;
            }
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
    /* 从游戏/电子书/设置/天气回到菜单：先冻结重绘，等菜单整个建好再一次性画出来。
       否则中途那次"只有背景"的刷新会让用户看到白闪 + 整屏从上到下扫描。 */
    eeui_port_paint_hold(500);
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
