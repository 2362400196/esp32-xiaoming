/**
 * eeui_port.cpp - EEUI 表情显示（LVGL 9 直接驱动，完全对齐 LVGL 8 Lite 版本）
 */
#include "eeui_port.h"
#include "config.h"
#include "battery.h"
#include "board_compat.h"
#include "gif_downloader.h"
#include "boards/board_interface.h"
#include "commands/command_registry.h"
#include "power_manager.h"  /* 省电模式开启时由省电逻辑统一管理背光 */
#include "esp_log.h"
#include "esp_timer.h"
#include "esp_heap_caps.h"
#include "freertos/FreeRTOS.h"
#include "freertos/task.h"
#include "freertos/semphr.h"
#include "driver/spi_master.h"
#include "driver/ledc.h"
#include "esp_lcd_panel_io.h"
#include "esp_lcd_panel_vendor.h"
#include "esp_lcd_panel_ops.h"
#include "esp_wifi.h"

#include "lvgl.h"
#include "libs/gif/lv_gif.h"
#include "draw/sw/lv_draw_sw.h"
#include "core/lv_refr.h"
#include "nvs_flash.h"
#include "nvs.h"
#include "ui_theme.h"
#include "ui_wallpaper.h"
#include <math.h>
#include <time.h>  /* time_t / localtime_r（屏保时钟） */
#include "cJSON.h" /* show_card 卡片 JSON 解析 */
#include <stdlib.h>

/* 天气图标表（fonts/weather_icons.c 生成，ARGB8565；C 文件符号需 extern "C"） */
typedef struct { const char *id; const lv_image_dsc_t *img; } weather_icon_entry_t;
extern "C" {
extern const lv_font_t font_puhui_16_4;
extern const lv_font_t font_puhui_22_4;
// 菜单卡片图标（assets/*.c，56x56 RGB565A8，内容高度统一 38px）
extern const lv_img_dsc_t launcher_ai_icon;
extern const lv_img_dsc_t launcher_games_icon;
extern const lv_img_dsc_t launcher_ebook_icon;
extern const lv_img_dsc_t launcher_friend_icon;
extern const lv_img_dsc_t launcher_settings_icon;
extern const lv_img_dsc_t launcher_store_icon;
extern const lv_img_dsc_t launcher_weather_icon;

// 暂停所有后台 UI 刷新（开机功能选择 / 游戏模式期间，防止后台任务盖住主界面）
static bool s_ui_suspended = false;
// 取锁失败时暂存的挂起/恢复意图：由 LVGL 任务在持锁状态下补执行。
// 之前直接丢弃恢复请求，导致"背光正常但画面全空，只能重启"。
static volatile int8_t s_pending_suspend = -1;  // -1 无, 0 恢复, 1 挂起
static void ui_pending_poll_locked(void);  // 定义在文件末尾，LVGL 任务持锁调用
// 弹窗取锁失败时置位，由 LVGL 任务持锁补删（标志先清，避免 BOOT 被永久占用）
static volatile bool s_missed_hide_pending = false;
static volatile bool s_msgpopup_hide_pending = false;
// 暂停时隐藏的 AI 界面对象（恢复时重新显示）
#define UI_HIDE_MAX 64
static lv_obj_t *s_hidden_objs[UI_HIDE_MAX];
static int s_hidden_cnt = 0;

/* 调用方必须已持有 LVGL 锁 */
static void apply_ui_suspended_locked(bool suspended)
{
    if (s_ui_suspended == suspended) return;
    s_ui_suspended = suspended;

    lv_obj_t *scr = lv_scr_act();
    if (suspended) {
        /* 把 AI 界面所有已有对象整体隐藏：游戏/菜单的 Lua 对象稍后创建，
           这样无论 z-order 如何都不会透出主界面 */
        s_hidden_cnt = 0;
        uint32_t n = lv_obj_get_child_count(scr);
        for (uint32_t i = 0; i < n && s_hidden_cnt < UI_HIDE_MAX; i++) {
            lv_obj_t *c = lv_obj_get_child(scr, i);
            if (!c || lv_obj_has_flag(c, LV_OBJ_FLAG_HIDDEN)) continue;
            lv_obj_add_flag(c, LV_OBJ_FLAG_HIDDEN);
            s_hidden_objs[s_hidden_cnt++] = c;
        }
        ESP_LOGI("eeui_port", "[UI-SUSPEND] 挂起完成：隐藏 %d 个界面对象（scr 子对象 %u 个）",
                 s_hidden_cnt, (unsigned)n);
    } else {
        int restored = 0;
        int stale = 0;
        for (int i = 0; i < s_hidden_cnt; i++) {
            if (s_hidden_objs[i] && lv_obj_is_valid(s_hidden_objs[i])) {
                lv_obj_remove_flag(s_hidden_objs[i], LV_OBJ_FLAG_HIDDEN);
                restored++;
            } else {
                stale++;
            }
        }
        ESP_LOGI("eeui_port", "[UI-SUSPEND] 恢复完成：恢复 %d 个，失效 %d 个", restored, stale);
        s_hidden_cnt = 0;
    }
}

extern "C" bool eeui_port_ui_suspended(void)
{
    return s_ui_suspended;
}

extern "C" void eeui_port_set_ui_suspended(bool suspended)
{
    if (s_ui_suspended == suspended) return;

    /* 必须先取锁成功、再改标志：若先改标志后取锁失败，会残留
       "标志已变、对象未动"的错位状态（表现为开机后首次进对讲白屏） */
    bool locked = false;
    for (int retry = 0; retry < 3; retry++) {
        if (eeui_port_lvgl_lock(300)) { locked = true; break; }
        ESP_LOGW("eeui_port", "set_ui_suspended(%d) LVGL 锁获取失败（第 %d 次）", (int)suspended, retry + 1);
        vTaskDelay(pdMS_TO_TICKS(20));
    }
    if (!locked) {
        /* 不再丢弃请求：记下意图，由 LVGL 任务下一次持锁时补执行 */
        s_pending_suspend = suspended ? 1 : 0;
        ESP_LOGW("eeui_port", "set_ui_suspended(%d) 连续 3 次取锁失败，已记录待补执行",
                 (int)suspended);
        return;
    }
    s_pending_suspend = -1;
    apply_ui_suspended_locked(suspended);
    eeui_port_lvgl_unlock();
}
/* lua_lvgl.c 是 C 文件，C++ 调用需 extern "C"（否则符号被 name-mangle 链接失败） */
#include "sdkconfig.h"
#if defined(CONFIG_ENABLE_LUA) && CONFIG_ENABLE_LUA
void lua_lvgl_reset(void);
#endif
extern const weather_icon_entry_t weather_icon_table[];
extern const int weather_icon_count;
}

/* show_card 卡片对象清理（定义在文件末尾的卡片渲染模块，此处前向声明供 render_emotion 使用） */
static void card_clear_objects(void);

#pragma GCC diagnostic push
#pragma GCC diagnostic ignored "-Wmissing-field-initializers"
// 表情 GIF 不再编译进固件（全部从服务器下载，见 gif_downloader.cpp），
// 仅保留配网必需的静态资源：微信配网二维码 / AP 配网二维码
#include "emos/wx_qrcode.h"
#include "emos/ap_qrcode.h"
#pragma GCC diagnostic pop

static const char *TAG = "eeui_port";

struct EmotionEntry { const char *name; const lv_img_dsc_t *img; };
// 仅保留配网二维码（无服务器时必须可显示）；对话/系统表情全部走服务器下载
//（SPIFFS 缓存 → RAM，见 gif_downloader.cpp），未下载到时显示留空
static const EmotionEntry s_emotions[] = {
    {"请配网",   &wx_qrcode_img},
    {"AP配网",   &ap_qrcode_img},
};
static const int s_emotions_count = sizeof(s_emotions) / sizeof(s_emotions[0]);

// ==================== 全局状态 ====================
static esp_lcd_panel_handle_t s_lcd_panel = NULL;
static esp_lcd_panel_io_handle_t s_panel_io = NULL;
static lv_display_t *s_display = NULL;
static volatile bool s_lvgl_ready = false;
static SemaphoreHandle_t s_lvgl_mutex = NULL;
static esp_timer_handle_t s_tick_timer = NULL;
static esp_timer_handle_t s_signal_timer = NULL;

static lv_obj_t *s_container = NULL;
static lv_obj_t *s_emo_img = NULL;
static lv_obj_t *s_status_label = NULL;
static lv_obj_t *s_bottom_label = NULL;
static lv_obj_t *s_tool_status_label = NULL;  // 工具状态标签（底部，独立于字幕）

// OTA 进度条 UI（对齐 Arduino eeui.cpp render_ota_percent）
static lv_obj_t *s_ota_arc = NULL;
static lv_obj_t *s_ota_label = NULL;
static lv_obj_t *s_ota_info_label = NULL;   // 版本/文件名提示行
static lv_obj_t *s_ota_overlay = NULL;  // 全屏遮罩
static volatile bool s_ota_visible = false;  // 升级页是否在前台（供菜单/按键让位判断）
// 升级询问弹窗（"发现新版本 → 确定/取消"），同样属于 OTA 流程，需让菜单让位
static lv_obj_t *s_ota_prompt = NULL;
static lv_obj_t *s_ota_prompt_btn[2] = {NULL, NULL};
static volatile bool s_ota_prompt_visible = false;
static volatile int s_ota_prompt_sel = 0;
static lv_obj_t *s_ota_status_label = NULL;  // "正在升级" 文字

// 表情下载中提示 UI
static lv_obj_t *s_emo_dl_overlay = NULL;   // 全屏遮罩
static lv_obj_t *s_emo_dl_label = NULL;     // "表情下载中..." 文字
static lv_obj_t *s_emo_dl_bar = NULL;        // 下载进度条（真实进度，0→100 单向）
static lv_timer_t *s_emo_dl_timer = NULL;    // 进度条驱动定时器（不用 lv_anim，见下）
static uint32_t s_emo_dl_ticks = 0;          // 进度条定时器实际执行次数（诊断用）
static volatile int s_emo_dl_progress = 0;   // 真实下载进度 0-100（下载线程写，LVGL 任务读）

static int s_screen_width = 240;
static int s_screen_height = 240;

// 音量、信号 UI 结构体（前移以便 ui_reorder_layers 引用）
struct VolumeUI {
    lv_obj_t *icon;        // 音量图标（canvas）
    lv_obj_t *bar;         // 音量进度条
    lv_obj_t *label;       // 百分比标签
    esp_timer_handle_t hide_timer;
    float current_volume;
} s_vol_ui = {};

struct SignalUI {
    lv_obj_t *canvas;
    int last_strength;
} s_sig_ui = { .canvas = NULL, .last_strength = -1 };

// 机器人模式标志（true=只显示表情，隐藏所有文字/图标/横条）
static bool s_robot_mode = false;

// 电量 UI
struct BatteryUI {
    lv_obj_t *body;        // 电池外框
    lv_obj_t *top;         // 电池正极
    lv_obj_t *label;       // 百分比文字
    lv_obj_t *fill;        // 内部电量条
    lv_obj_t *bolt;        // 充电闪电（充电中显示）
    bool charging;         // 是否充电中
    int x;                 // 电池当前 x
    int y;                 // 电池当前 y
    int percent;
} s_bat_ui = {};

// 闪电折线顶点（lv_line 非 mutable 接口只保存指针，必须是静态存储）
static lv_point_precise_t s_bolt_pts[4];
static lv_timer_t *s_bolt_timer = NULL;

// 位置计算（对齐 Arduino eeui.cpp get_bat_offset）
static int get_bat_offset(int percent)
{
    if (percent < 100 && percent > 10) return 48;
    else if (percent < 10) return 40;
    else return 52;  // 100%
}

// 显示缓冲区指针（根据实际屏幕尺寸动态分配）
static uint8_t *s_buf1 = NULL;
static uint8_t *s_buf2 = NULL;

// ==================== flush 回调 ====================
static void IRAM_ATTR disp_flush_cb(lv_display_t *disp, const lv_area_t *area, uint8_t *px_map)
{
    if (s_lcd_panel) {
        lv_draw_sw_rgb565_swap(px_map, lv_area_get_size(area));
        esp_lcd_panel_draw_bitmap(s_lcd_panel,
                                   area->x1, area->y1,
                                   area->x2 + 1, area->y2 + 1,
                                   px_map);
    }
}

// DMA 传输完成回调（ISR 上下文），通知 LVGL buffer 可重用
static bool IRAM_ATTR on_color_trans_done_cb(esp_lcd_panel_io_handle_t panel_io,
                                              esp_lcd_panel_io_event_data_t *edata,
                                              void *user_ctx)
{
    lv_display_t *disp = (lv_display_t *)user_ctx;
    if (disp) lv_disp_flush_ready(disp);
    return false;
}

// ==================== LVGL tick（5ms）====================
static void IRAM_ATTR lv_tick_cb(void *arg)
{
    if (s_lvgl_ready) lv_tick_inc(5);
}

// ==================== LVGL 主任务 ====================
// 【优先级为什么是 3】LVGL 原来用 1，和 gif_down(1)、spiffs(2) 同在 core 1。
// 下载表情时 gif_downloader 会用内部 RAM 栈的一次性任务("spiffs"，优先级 2)
// 同步写 SPIFFS，写盘期间不让出 CPU，把优先级 1 的 LVGL 整段饿死——现场表现为
// 下载提示页只画出白底+空进度条、文字和进度条 5 秒不动，下载结束才"活"过来。
// 提到 3：高于所有后台工作线程(1~2)，仍低于音频/唤醒(5)，UI 始终能刷新。
static void lvgl_task(void *arg)
{
    ESP_LOGI(TAG, "LVGL 任务启动");
    vTaskDelay(pdMS_TO_TICKS(200));
    s_lvgl_ready = true;
    while (1) {
        if (xSemaphoreTakeRecursive(s_lvgl_mutex, pdMS_TO_TICKS(10)) == pdTRUE) {
            /* 补执行之前因取锁失败被搁置的挂起/恢复请求（已持锁） */
            int8_t pending = s_pending_suspend;
            if (pending >= 0) {
                s_pending_suspend = -1;
                if ((bool)pending != s_ui_suspended) {
                    ESP_LOGI(TAG, "补执行 set_ui_suspended(%d)", (int)pending);
                    apply_ui_suspended_locked(pending != 0);
                }
            }
            ui_pending_poll_locked();
            lv_timer_handler();
            xSemaphoreGiveRecursive(s_lvgl_mutex);
        }
        /* 2ms 间隔：动画期间帧距更稳（菜单切换滑动更顺滑），空闲时 handler 无开销 */
        vTaskDelay(pdMS_TO_TICKS(2));
    }
}

// ==================== 锁包装 ====================
static bool lvgl_lock(uint32_t timeout_ms)
{
    return xSemaphoreTakeRecursive(s_lvgl_mutex, pdMS_TO_TICKS(timeout_ms)) == pdTRUE;
}

static void lvgl_unlock(void)
{
    xSemaphoreGiveRecursive(s_lvgl_mutex);
}

// ==================== 公共锁接口（供 Lua 等外部模块使用）====================
bool eeui_port_lvgl_lock(uint32_t timeout_ms)
{
    if (!s_lvgl_mutex) return false;
    return xSemaphoreTakeRecursive(s_lvgl_mutex, pdMS_TO_TICKS(timeout_ms)) == pdTRUE;
}

void eeui_port_lvgl_unlock(void)
{
    if (s_lvgl_mutex) xSemaphoreGiveRecursive(s_lvgl_mutex);
}

void *eeui_port_get_display(void)
{
    return (void *)s_display;
}

void *eeui_port_get_lcd_panel(void)
{
    return (void *)s_lcd_panel;
}

void *eeui_port_get_panel_io(void)
{
    return (void *)s_panel_io;
}

// ==================== 层级管理 ====================
// 统一把所有 UI 元素移到正确的 z-order：
// 表情 GIF 在最底层，字幕/状态文字在中层，音量/WiFi/电量图标在最前
static void ui_reorder_layers(void)
{
    // 表情 GIF 移到最底层
    if (s_emo_img && lv_obj_is_valid(s_emo_img)) {
        lv_obj_move_background(s_emo_img);
    }
    // 中层：状态文字、底部字幕
    if (s_status_label && lv_obj_is_valid(s_status_label)) {
        lv_obj_move_foreground(s_status_label);
    }
    if (s_bottom_label && lv_obj_is_valid(s_bottom_label)) {
        lv_obj_move_foreground(s_bottom_label);
    }
    // 工具状态标签
    if (s_tool_status_label && lv_obj_is_valid(s_tool_status_label)) {
        lv_obj_move_foreground(s_tool_status_label);
    }
    // 最前：音量图标、WiFi信号图标、电量图标
    if (s_vol_ui.icon && lv_obj_is_valid(s_vol_ui.icon)) {
        lv_obj_move_foreground(s_vol_ui.icon);
    }
    if (s_sig_ui.canvas && lv_obj_is_valid(s_sig_ui.canvas)) {
        lv_obj_move_foreground(s_sig_ui.canvas);
    }
    // 电量图标各组件
    if (s_bat_ui.body && lv_obj_is_valid(s_bat_ui.body)) lv_obj_move_foreground(s_bat_ui.body);
    if (s_bat_ui.top && lv_obj_is_valid(s_bat_ui.top)) lv_obj_move_foreground(s_bat_ui.top);
    if (s_bat_ui.label && lv_obj_is_valid(s_bat_ui.label)) lv_obj_move_foreground(s_bat_ui.label);
    if (s_bat_ui.fill && lv_obj_is_valid(s_bat_ui.fill)) lv_obj_move_foreground(s_bat_ui.fill);
    if (s_bat_ui.bolt && lv_obj_is_valid(s_bat_ui.bolt)) lv_obj_move_foreground(s_bat_ui.bolt);
    // 最后：表情下载提示遮罩必须始终在最上层。下载要 5~10 秒，期间状态文字/
    // 电池/信号仍可能被更新（每次更新都会把自己提到最前），否则提示会被盖住。
    if (s_emo_dl_overlay && lv_obj_is_valid(s_emo_dl_overlay)) {
        lv_obj_move_foreground(s_emo_dl_overlay);
    }
}

// ==================== 初始化 ====================
esp_err_t eeui_port_init(void)
{
    ESP_LOGI(TAG, "初始化 EEUI (LVGL 9 直接驱动)...");

    esp_lcd_panel_io_handle_t panel_io = NULL;
    esp_lcd_panel_handle_t panel = NULL;

    ESP_LOGI(TAG, "初始化 SPI LCD...");
    spi_bus_config_t bus_config = {};
    bus_config.sclk_io_num = board_get_config()->display_spi_clk;
    bus_config.mosi_io_num = board_get_config()->display_spi_mosi;
    bus_config.miso_io_num = -1;
    bus_config.quadwp_io_num = -1;
    bus_config.quadhd_io_num = -1;
    // 注意：必须用板型配置的宽高，不能用 s_screen_width（此时还是 0）！
    // max_transfer_sz=0 会被 ESP-IDF 回退到 SPI 内部 FIFO 大小（64B），
    // 每帧图像被拆成 64B 碎片传输，屏幕刷新极慢/卡死。
    // 设为整帧大小（240x240x2=115200），DMA 一次传输即可
    bus_config.max_transfer_sz = board_get_config()->display_width *
                                 board_get_config()->display_height * 2;
    ESP_ERROR_CHECK(spi_bus_initialize(SPI2_HOST, &bus_config, SPI_DMA_CH_AUTO));

    esp_lcd_panel_io_spi_config_t io_config = {};
    io_config.dc_gpio_num = (gpio_num_t)board_get_config()->display_spi_dc;
    io_config.cs_gpio_num = (gpio_num_t)board_get_config()->display_spi_cs;
    /* 80MHz：ST7789 240x240 焊接在板上时稳定可用；全帧 SPI 传输 23ms→12ms，
       菜单滑动/表情动画明显更顺滑。
       面包板飞线 + 2.8 寸大屏（240x320，整帧 153KB）用 40MHz 更稳：
       时长由板型的 display_spi_mhz 决定（0 = 80MHz）。 */
    int spi_mhz = board_get_config()->display_spi_mhz;
    if (spi_mhz <= 0) spi_mhz = 80;
    io_config.pclk_hz = spi_mhz * 1000 * 1000;
    ESP_LOGI(TAG, "LCD SPI 时钟: %d MHz", spi_mhz);
    io_config.lcd_cmd_bits = 8;
    io_config.lcd_param_bits = 8;
    io_config.spi_mode = 0;
    io_config.trans_queue_depth = 3;
    ESP_ERROR_CHECK(esp_lcd_new_panel_io_spi((esp_lcd_spi_bus_handle_t)SPI2_HOST,
                                              &io_config, &panel_io));

    esp_lcd_panel_dev_config_t panel_config = {};
    panel_config.reset_gpio_num = (gpio_num_t)board_get_config()->display_rst;
    panel_config.rgb_ele_order = LCD_RGB_ELEMENT_ORDER_RGB;
    panel_config.bits_per_pixel = 16;
    ESP_ERROR_CHECK(esp_lcd_new_panel_st7789(panel_io, &panel_config, &panel));
    ESP_ERROR_CHECK(esp_lcd_panel_reset(panel));
    ESP_ERROR_CHECK(esp_lcd_panel_init(panel));
    /* 颜色反相由板型决定：2.8 寸 IPS（240x320）这类面板出厂就是反相的，
       不发 INVON 会整屏显示成负片（白底变黑底）；1.54 寸屏一直需要反相。 */
    esp_lcd_panel_invert_color(panel, board_get_config()->display_invert);
    ESP_LOGI(TAG, "颜色反相: %s", board_get_config()->display_invert ? "开" : "关");
    ESP_ERROR_CHECK(esp_lcd_panel_disp_on_off(panel, true));

    s_panel_io = panel_io;
    s_lcd_panel = panel;
    s_screen_width = board_get_config()->display_width;
    s_screen_height = board_get_config()->display_height;
    ESP_LOGI(TAG, "LCD 初始化完成: %dx%d", s_screen_width, s_screen_height);

    // 恢复之前保存的旋转状态
    display_restore_rotation();

    // 背光
    int bl_pin = board_get_config()->display_bl;
    if (bl_pin >= 0) {
        ledc_timer_config_t timer_cfg = {};
        timer_cfg.speed_mode = LEDC_LOW_SPEED_MODE;
        timer_cfg.duty_resolution = LEDC_TIMER_8_BIT;
        timer_cfg.timer_num = LEDC_TIMER_2;
        timer_cfg.freq_hz = 5000;
        timer_cfg.clk_cfg = LEDC_AUTO_CLK;
        ledc_timer_config(&timer_cfg);
        ledc_channel_config_t ch_cfg = {};
        ch_cfg.gpio_num = bl_pin;
        ch_cfg.speed_mode = LEDC_LOW_SPEED_MODE;
        ch_cfg.channel = LEDC_CHANNEL_2;
        ch_cfg.timer_sel = LEDC_TIMER_2;
        ch_cfg.duty = 255;
        ch_cfg.hpoint = 0;
        ledc_channel_config(&ch_cfg);
        ESP_LOGI(TAG, "背光初始化完成 (pin=%d)", bl_pin);
    } else {
        ESP_LOGI(TAG, "无背光引脚，跳过");
    }

    // 递归锁：界面回调里（已持锁）可能再调一层会取锁的函数（如壁纸/主题），
    // 普通互斥量会在同任务内自锁死，递归锁对单任务重入直接计数放行。
    s_lvgl_mutex = xSemaphoreCreateRecursiveMutex();
    if (!s_lvgl_mutex) return ESP_ERR_NO_MEM;

    xSemaphoreTakeRecursive(s_lvgl_mutex, portMAX_DELAY);
    lv_init();

    // 根据实际屏幕尺寸动态分配显示缓冲区（DMA-capable 内部 RAM）
    /* 行数自适应：条带越少，SPI 命令开销越小、LVGL 渲染分块越少。
       240x320 整帧 150KB，40MHz 下全帧传输 30ms 已是硬底线；但若按老的
       固定 10 行（4800B）切，一屏要 32 个条带，每带一次 CASET/RASET/RAMWR
       + CS 翻转，开销翻倍，2.8 寸实测明显卡顿、滑动掉帧。
       这里从大到小试：20 行 → 10 行，取第一个能分配到的。
       为什么上限是 20 行而不是 40/80：
       - 条带数的命令开销其实很小（每带 ~20us，16 带才 0.3ms，而全帧传输
         40MHz 下就是 30ms），所以大 buffer 省不了多少；
       - 真正的收益来自**双缓冲**：渲染下一块的同时 DMA 在发上一块，把原来
         「渲染 20ms + 传输 30ms」的串行 50ms 压到 ~30ms；
       - 而显示缓冲是常驻内部 RAM，40 行双缓冲（38KB）实测把最大连续块从
         40KB 打到 11.5KB，触发内存自检告警，表情下载/OTA 会零星失败。
       20 行双缓冲只多占 14KB，最大连续块仍在安全区。

       【只对 320 高屏生效】240x240 的板型（VOX3 / 1.54 寸面包板）本来就流畅，
       而且 VOX3 常驻 AFE+WS 后内部 RAM 极紧，绝不能多占这 14KB。
       所以 240 高仍用原来的 10 行单缓冲，行为与旧固件完全一致，零回归风险。 */
    bool tall_panel = (s_screen_height >= 320);
    static const int s_rows_tall[]   = {20, 10};
    static const int s_rows_normal[] = {10};
    const int *rows_cand  = tall_panel ? s_rows_tall : s_rows_normal;
    const size_t rows_cnt = tall_panel ? 2 : 1;
    size_t buf_size = 0;
    int buf_rows = 0;
    for (size_t i = 0; i < rows_cnt; i++) {
        int rows = rows_cand[i];
        if (rows > s_screen_height) continue;
        size_t bs = (size_t)s_screen_width * (size_t)rows * 2;
        s_buf1 = (uint8_t *)heap_caps_malloc(bs, MALLOC_CAP_INTERNAL | MALLOC_CAP_DMA);
        if (s_buf1) { buf_size = bs; buf_rows = rows; break; }
    }
    s_buf2 = NULL;
    if (!s_buf1) {
        ESP_LOGE(TAG, "显示缓冲区分配失败");
        xSemaphoreGiveRecursive(s_lvgl_mutex);
        vSemaphoreDelete(s_lvgl_mutex); s_lvgl_mutex = NULL;
        return ESP_FAIL;
    }
    /* 第二块做双缓冲：LVGL 渲染下一块的同时 DMA 在发上一块，省掉串行等待。
       只给 320 高屏尝试（240 高板型内存紧且本来够快）；分配失败就退回单缓冲。 */
    if (tall_panel) {
        s_buf2 = (uint8_t *)heap_caps_malloc(buf_size, MALLOC_CAP_INTERNAL | MALLOC_CAP_DMA);
    }
    ESP_LOGI(TAG, "显示缓冲: %d 行 x %d px = %u B, %s", buf_rows, s_screen_width,
             (unsigned)buf_size, s_buf2 ? "双缓冲" : "单缓冲");

    s_display = lv_display_create(s_screen_width, s_screen_height);
    lv_display_set_color_format(s_display, LV_COLOR_FORMAT_RGB565);
    lv_display_set_flush_cb(s_display, disp_flush_cb);
    lv_display_set_buffers(s_display, s_buf1, s_buf2, buf_size,
                           LV_DISPLAY_RENDER_MODE_PARTIAL);

    esp_lcd_panel_io_callbacks_t cbs = {};
    cbs.on_color_trans_done = on_color_trans_done_cb;
    esp_lcd_panel_io_register_event_callbacks(panel_io, &cbs, s_display);

    s_container = lv_obj_create(lv_scr_act());
    lv_obj_set_size(s_container, s_screen_width, s_screen_height);
    lv_obj_align(s_container, LV_ALIGN_TOP_LEFT, 0, 0);
    lv_obj_remove_flag(s_container, LV_OBJ_FLAG_SCROLLABLE);
    lv_obj_set_scrollbar_mode(s_container, LV_SCROLLBAR_MODE_OFF);
    lv_obj_set_style_clip_corner(s_container, true, 0);
    lv_obj_set_style_border_width(s_container, 0, 0);
    lv_obj_set_style_pad_all(s_container, 0, 0);
    lv_obj_set_style_radius(s_container, 0, 0);
    lv_obj_set_style_bg_color(s_container, lv_color_white(), 0);
    /* 屏幕本体底色走壁纸：AI 界面容器始终覆盖全屏，屏幕底色只在
       游戏/菜单/对讲等切换间隙可见——避免这些间隙闪一帧白屏 */
    ui_wallpaper_apply(lv_scr_act());
    xSemaphoreGiveRecursive(s_lvgl_mutex);

    esp_timer_create_args_t tick_args = {};
    tick_args.callback = lv_tick_cb;
    tick_args.arg = NULL;
    tick_args.dispatch_method = ESP_TIMER_TASK;
    tick_args.name = "lv_tick";
    ESP_ERROR_CHECK(esp_timer_create(&tick_args, &s_tick_timer));
    ESP_ERROR_CHECK(esp_timer_start_periodic(s_tick_timer, 5000));

    // 信号强度定时轮询（每 1 秒，Arduino 一致）
    esp_timer_create_args_t sig_args = {};
    sig_args.callback = [] (void*) {
        extern int8_t s_wifi_rssi;  // wifi.c 中维护
        // RSSI 读取和强度计算不需要 LVGL 锁，放在外面避免因锁超时跳过更新
        int strength = 0;
        if (s_wifi_rssi >= -60) strength = 3;
        else if (s_wifi_rssi >= -75) strength = 2;
        else if (s_wifi_rssi >= -90) strength = 1;
        else strength = 0;
        // render_signal 内部自己加锁，不要在外部重复加锁
        eeui_port_render_signal(strength);
    };
    sig_args.name = "sig_poll";
    ESP_ERROR_CHECK(esp_timer_create(&sig_args, &s_signal_timer));
    ESP_ERROR_CHECK(esp_timer_start_periodic(s_signal_timer, 1000000));

    // LVGL 任务（双核 Core 1 / 单核 Core 0, 优先级 1, 16384 栈——GIF 渲染 + LVGL 刷新管线需要大栈）
    BaseType_t ret = xTaskCreatePinnedToCore(lvgl_task, "LVGL", 16384, NULL, 3, NULL, BOARD_TASK_CORE_1);
    if (ret != pdPASS) {
        ESP_LOGE(TAG, "创建 LVGL 任务失败");
        // 清理已创建的资源：timers、display buffers、LCD panel、mutex
        if (s_tick_timer) { esp_timer_stop(s_tick_timer); esp_timer_delete(s_tick_timer); s_tick_timer = NULL; }
        if (s_signal_timer) { esp_timer_stop(s_signal_timer); esp_timer_delete(s_signal_timer); s_signal_timer = NULL; }
        if (s_buf1) { free(s_buf1); s_buf1 = NULL; }
        if (s_buf2) { free(s_buf2); s_buf2 = NULL; }
        if (s_lcd_panel) { esp_lcd_panel_del(s_lcd_panel); s_lcd_panel = NULL; }
        if (s_panel_io) { esp_lcd_panel_io_del(s_panel_io); s_panel_io = NULL; }
        if (s_lvgl_mutex) { vSemaphoreDelete(s_lvgl_mutex); s_lvgl_mutex = NULL; }
        return ESP_FAIL;
    }

    eeui_port_wait_init();

    // LVGL 就绪后，主动创建常驻图标（WiFi 信号、音量、电量）
    // 这些图标需要常驻显示，不能等事件触发才创建
    // 注意：render_* 内部会自己加锁，不能在外层加锁
    eeui_port_render_signal(0);  // 初始无信号（灰色），之后由定时器更新
    eeui_port_render_volume(audio_get_volume());  // 创建音量图标，bar/label 1.5s 后隐藏，icon 常驻
    // 有电池硬件的板型不预渲染（避免开机先显示 100% 再跳变），等 battery.c 首次采样
    const board_config_t *bcfg = board_get_config();
    if (!bcfg || bcfg->battery_adc_gpio < 0) {
        eeui_port_render_battery(100);
    }

    // 创建完所有图标后，统一重排层级
    if (lvgl_lock(200)) {
        ui_reorder_layers();
        lvgl_unlock();
    }

    ESP_LOGI(TAG, "EEUI (LVGL 9 直接驱动) 初始化完成");
    // 字体版本指纹：font_puhui_16_4.c 重新生成后 cmap 数量变化（旧残缺版=54，全量版=96）。
    // 若此日志显示 54 说明固件里还是旧字体（未重新编译/烧录）。
    const lv_font_fmt_txt_dsc_t *fdsc = (const lv_font_fmt_txt_dsc_t *)font_puhui_16_4.dsc;
    ESP_LOGI(TAG, "字体指纹 font_puhui_16_4: cmap_num=%u, line_height=%d (全量版应为 96)",
             (unsigned)fdsc->cmap_num, font_puhui_16_4.line_height);
    return ESP_OK;
}

void eeui_port_wait_init(void)
{
    int wait = 0;
    while (!s_lvgl_ready && wait < 100) {
        vTaskDelay(pdMS_TO_TICKS(10));
        wait++;
    }
}

// ==================== 表情渲染（直接锁，不用 async_call）====================
// 默认优先使用从服务端下载的表情（PSRAM），未下载或下载失败时回退到编译内置 GIF；
// emotion_builtin_only 板型（如 1.54 寸 LCD 官方板）只用编译内置表情，不从服务器下载
static const lv_img_dsc_t *find_emotion_img(const char *name)
{
    // 1. 优先使用服务器下载的表情（SPIFFS 缓存/RAM）
    const lv_img_dsc_t *downloaded = get_downloaded_gif(name);
    if (downloaded) return downloaded;

    // 2. 回退到编译内置的静态资源（仅配网二维码；对话/系统表情不再内置）
    for (int i = 0; i < s_emotions_count; i++) {
        if (strcmp(s_emotions[i].name, name) == 0) return s_emotions[i].img;
    }
    return NULL;
}

void eeui_port_render_emotion(const char *name)
{
    if (s_ui_suspended) return;
    if (!s_lvgl_ready || !name) return;
    // 系统表情渲染时清除 Lua 插件绘制的临时对象（保持原行为）；
    // 注意：show_card 卡片【不】在此清除——卡片与语音播报同步展示
    // （工具调用 → 卡片显示 → TTS 播报，表情变化不应清掉卡片），
    // 卡片由 eeui_port_clear_cards() 在会话边界（唤醒/会话结束）清除。
#if defined(CONFIG_ENABLE_LUA) && CONFIG_ENABLE_LUA
    lua_lvgl_reset();
#endif

    const lv_img_dsc_t *img = find_emotion_img(name);
    if (!img) { ESP_LOGW(TAG, "未找到表情: %s", name); return; }

    if (lvgl_lock(200)) {
        if (s_emo_img != NULL && lv_obj_is_valid(s_emo_img)) {
            // === 复用旧对象，原地更换 canvas 数据 ===
            // 直接操作 lv_gif_t 内部 canvas：不创建新对象、不删除旧对象，
            // 完全避免 LVGL 脏区域刷新导致的黑框闪烁。
            // lv_gif_set_src 内部会清空并重建 canvas，不触发对象级刷新。
            lv_gif_set_src(s_emo_img, img);

            ui_reorder_layers();
            lv_refr_now(NULL);
        } else {
            // 首次创建：没有旧对象可复用
            s_emo_img = lv_gif_create(s_container);
            if (s_emo_img) {
                lv_obj_set_style_bg_opa(s_emo_img, LV_OPA_TRANSP, 0);
                lv_obj_align(s_emo_img, LV_ALIGN_CENTER, 0, 0);
                lv_gif_set_src(s_emo_img, img);

                ui_reorder_layers();
                lv_refr_now(NULL);
            }
        }
        lvgl_unlock();
    }
}

// ==================== OTA 圆形进度条（对齐 Arduino eeui.cpp render_ota_percent）====================
void eeui_port_render_ota_percent(int percent)
{
    if (!s_lvgl_ready) return;
    if (percent < 0) percent = 0;
    if (percent > 100) percent = 100;

    if (lvgl_lock(100)) {
        // 首次调用：创建全屏遮罩，隐藏所有 UI 元素
        if (s_ota_overlay == NULL) {
            // 删除表情 GIF
            if (s_emo_img != NULL && lv_obj_is_valid(s_emo_img)) {
                lv_gif_pause(s_emo_img);
                lv_anim_delete(s_emo_img, NULL);
                lv_obj_delete(s_emo_img);
                s_emo_img = NULL;
            }
            // 删除状态文字
            if (s_status_label != NULL && lv_obj_is_valid(s_status_label)) {
                lv_obj_delete(s_status_label);
                s_status_label = NULL;
            }
            // 删除底部字幕
            if (s_bottom_label != NULL && lv_obj_is_valid(s_bottom_label)) {
                lv_obj_delete(s_bottom_label);
                s_bottom_label = NULL;
            }
            // 删除工具状态文字
            if (s_tool_status_label != NULL && lv_obj_is_valid(s_tool_status_label)) {
                lv_obj_delete(s_tool_status_label);
                s_tool_status_label = NULL;
            }
            // 隐藏电池图标（不删除，保留结构体状态）
            if (s_bat_ui.body != NULL && lv_obj_is_valid(s_bat_ui.body)) {
                lv_obj_add_flag(s_bat_ui.body, LV_OBJ_FLAG_HIDDEN);
                lv_obj_add_flag(s_bat_ui.top, LV_OBJ_FLAG_HIDDEN);
                lv_obj_add_flag(s_bat_ui.label, LV_OBJ_FLAG_HIDDEN);
                lv_obj_add_flag(s_bat_ui.fill, LV_OBJ_FLAG_HIDDEN);
            }
            // 隐藏音量图标
            if (s_vol_ui.icon != NULL && lv_obj_is_valid(s_vol_ui.icon)) {
                lv_obj_add_flag(s_vol_ui.icon, LV_OBJ_FLAG_HIDDEN);
                lv_obj_add_flag(s_vol_ui.bar, LV_OBJ_FLAG_HIDDEN);
                lv_obj_add_flag(s_vol_ui.label, LV_OBJ_FLAG_HIDDEN);
            }
            // 隐藏信号图标
            if (s_sig_ui.canvas != NULL && lv_obj_is_valid(s_sig_ui.canvas)) {
                lv_obj_add_flag(s_sig_ui.canvas, LV_OBJ_FLAG_HIDDEN);
            }

            // 创建全屏遮罩。必须建在 lv_scr_act() 上而不是 s_container：
            // 开机菜单(launcher)是屏幕级对象，挂在 s_container 里的遮罩永远在它下面，
            // 这就是"OTA 在下载但看不到进度条"的根因。
            s_ota_overlay = lv_obj_create(lv_scr_act());
            lv_obj_remove_style_all(s_ota_overlay);
            lv_obj_set_size(s_ota_overlay, s_screen_width, s_screen_height);
            lv_obj_set_pos(s_ota_overlay, 0, 0);
            lv_obj_set_style_bg_color(s_ota_overlay, lv_color_hex(0x0E1620), 0);
            lv_obj_set_style_bg_opa(s_ota_overlay, LV_OPA_COVER, 0);
            lv_obj_set_style_border_width(s_ota_overlay, 0, 0);
            lv_obj_set_style_radius(s_ota_overlay, 0, 0);
            lv_obj_set_style_pad_all(s_ota_overlay, 0, 0);
            lv_obj_set_scrollbar_mode(s_ota_overlay, LV_SCROLLBAR_MODE_OFF);
            lv_obj_remove_flag(s_ota_overlay, LV_OBJ_FLAG_SCROLLABLE);
            lv_obj_move_foreground(s_ota_overlay);

            /* 240×240 固定行布局（每行独立 y，互不重叠）：
                 标题      y=12 高 22 → 12..34
                 版本行    y=40 高 22 → 40..62
                 进度环    y=74 直径 122 → 74..196（上下各留 ≥10px）
                 百分比    环内居中（约 121..149）
                 状态行    y=206 高 22 → 206..228（距环 10px，距底 12px） */
            /* 屏高比 240 多出来的部分，均分到进度环上下，240x240 时 dy=0 保持原布局 */
            const int dy = (s_screen_height - 240) / 2;
            lv_obj_t *ota_title = lv_label_create(s_ota_overlay);
            lv_obj_set_width(ota_title, s_screen_width);
            lv_obj_set_style_text_align(ota_title, LV_TEXT_ALIGN_CENTER, 0);
            lv_obj_set_style_text_font(ota_title, &font_puhui_16_4, 0);
            lv_obj_set_style_text_color(ota_title, lv_color_hex(0x8FA6B2), 0);
            lv_label_set_text(ota_title, "正在升级固件");
            lv_obj_align(ota_title, LV_ALIGN_TOP_MID, 0, 12);

            // 版本/文件名提示行（下载开始后由 eeui_port_ota_set_info 更新）
            s_ota_info_label = lv_label_create(s_ota_overlay);
            lv_obj_set_width(s_ota_info_label, s_screen_width - 24);
            lv_obj_set_style_text_align(s_ota_info_label, LV_TEXT_ALIGN_CENTER, 0);
            lv_obj_set_style_text_font(s_ota_info_label, &font_puhui_16_4, 0);
            lv_obj_set_style_text_color(s_ota_info_label, lv_color_hex(0x4ECDC4), 0);
            lv_label_set_text(s_ota_info_label, "正在下载新固件");
            lv_label_set_long_mode(s_ota_info_label, LV_LABEL_LONG_DOT);
            lv_obj_align(s_ota_info_label, LV_ALIGN_TOP_MID, 0, 40);

            // 圆形进度环（先建环，再建百分比并居中于环内）
            s_ota_arc = lv_arc_create(s_ota_overlay);
            lv_arc_set_rotation(s_ota_arc, 270);
            lv_arc_set_bg_angles(s_ota_arc, 0, 360);
            lv_arc_set_range(s_ota_arc, 0, 100);
            lv_obj_set_size(s_ota_arc, 122, 122);
            lv_obj_align(s_ota_arc, LV_ALIGN_TOP_MID, 0, 74 + dy);

            // 百分比文字（居中于进度环内）
            s_ota_label = lv_label_create(s_ota_overlay);
            lv_obj_set_style_text_font(s_ota_label, &font_puhui_22_4, 0);
            lv_obj_set_style_text_color(s_ota_label, lv_color_hex(0xFFFFFF), 0);
            lv_label_set_text(s_ota_label, "0%");
            lv_obj_align_to(s_ota_label, s_ota_arc, LV_ALIGN_CENTER, 0, 0);

            // 状态文字（进度环下方，独立一行）
            s_ota_status_label = lv_label_create(s_ota_overlay);
            lv_obj_set_width(s_ota_status_label, 224);
            lv_obj_set_style_text_font(s_ota_status_label, &font_puhui_16_4, 0);
            lv_obj_set_style_text_align(s_ota_status_label, LV_TEXT_ALIGN_CENTER, 0);
            lv_obj_set_style_text_color(s_ota_status_label, lv_color_hex(0x8FA6B2), 0);
            lv_label_set_text(s_ota_status_label, "请勿断电");
            lv_obj_align(s_ota_status_label, LV_ALIGN_TOP_MID, 0, 206 + dy);

            // 移除 knob，不可点击
            lv_obj_remove_style(s_ota_arc, NULL, LV_PART_KNOB);
            lv_obj_remove_flag(s_ota_arc, LV_OBJ_FLAG_CLICKABLE);

            // 弧线颜色样式
            lv_obj_set_style_arc_color(s_ota_arc, lv_color_hex(0x223038), LV_PART_MAIN);
            lv_obj_set_style_arc_width(s_ota_arc, 9, LV_PART_MAIN);
            lv_obj_set_style_arc_color(s_ota_arc, lv_color_hex(0x4ECDC4), LV_PART_INDICATOR);
            lv_obj_set_style_arc_width(s_ota_arc, 9, LV_PART_INDICATOR);
            lv_obj_set_style_arc_rounded(s_ota_arc, true, LV_PART_INDICATOR);
            s_ota_visible = true;
        }

        // 更新进度
        lv_arc_set_value(s_ota_arc, percent);
        lv_label_set_text_fmt(s_ota_label, "%d%%", percent);
        /* 每 500ms 有其它界面（功能菜单）在把自己置顶，这里每次刷新都把升级页压回最前 */
        lv_obj_move_foreground(s_ota_overlay);

        lvgl_unlock();
    }
}

extern "C" bool eeui_port_ota_visible(void)
{
    return s_ota_visible || s_ota_prompt_visible;
}

extern "C" void eeui_port_ota_set_status(const char *text, bool failed){
    if (!s_lvgl_ready || !s_ota_visible) return;
    if (!lvgl_lock(200)) return;
    if (s_ota_status_label && lv_obj_is_valid(s_ota_status_label) && text) {
        lv_label_set_text(s_ota_status_label, text);
        lv_obj_set_style_text_color(
            s_ota_status_label,
            lv_color_hex(failed ? 0xFF7B7D : 0x4ECDC4), 0);
    }
    if (s_ota_arc && lv_obj_is_valid(s_ota_arc)) {
        lv_obj_set_style_arc_color(s_ota_arc,
                                   lv_color_hex(failed ? 0xE5484D : 0x4ECDC4),
                                   LV_PART_INDICATOR);
    }
    if (s_ota_label && lv_obj_is_valid(s_ota_label) && failed) {
        lv_obj_set_style_text_color(s_ota_label, lv_color_hex(0xFF7B7D), 0);
    }
    if (s_ota_overlay && lv_obj_is_valid(s_ota_overlay)) {
        lv_obj_move_foreground(s_ota_overlay);
    }
    lvgl_unlock();
}

/* 更新进度页的版本/文件名提示行（在 eeui_port_render_ota_percent 之后调用） */
extern "C" void eeui_port_ota_set_info(const char *text)
{
    if (!s_lvgl_ready || !s_ota_visible || !text) return;
    if (!lvgl_lock(200)) return;
    if (s_ota_info_label && lv_obj_is_valid(s_ota_info_label)) {
        lv_label_set_text(s_ota_info_label, text);
    }
    if (s_ota_overlay && lv_obj_is_valid(s_ota_overlay)) {
        lv_obj_move_foreground(s_ota_overlay);
    }
    lvgl_unlock();
}

// ==================== 升级询问弹窗（确定 / 取消） ====================
static void ota_prompt_apply_choice(void)
{
    for (int i = 0; i < 2; i++) {
        lv_obj_t *b = s_ota_prompt_btn[i];
        if (b == NULL || !lv_obj_is_valid(b)) continue;
        bool sel = (i == s_ota_prompt_sel);
        lv_obj_set_style_bg_opa(b, sel ? LV_OPA_COVER : LV_OPA_TRANSP, 0);
        lv_obj_set_style_bg_color(b, lv_color_hex(sel ? 0x4ECDC4 : 0x1B242C), 0);
        lv_obj_set_style_border_width(b, sel ? 0 : 1, 0);
        lv_obj_t *txt = lv_obj_get_child(b, 0);
        if (txt && lv_obj_is_valid(txt)) {
            lv_obj_set_style_text_color(txt, lv_color_hex(sel ? 0x0E1620 : 0xB9CBD5), 0);
        }
    }
}

extern "C" void eeui_port_ota_prompt_show(const char *version, const char *size_text,
                                          const char *notes)
{
    if (!s_lvgl_ready) return;
    if (!lvgl_lock(300)) return;
    if (s_ota_prompt && lv_obj_is_valid(s_ota_prompt)) {
        lv_obj_delete(s_ota_prompt);
        s_ota_prompt = NULL;
        s_ota_prompt_btn[0] = s_ota_prompt_btn[1] = NULL;
    }

    s_ota_prompt = lv_obj_create(lv_scr_act());
    lv_obj_remove_style_all(s_ota_prompt);
    lv_obj_set_size(s_ota_prompt, LV_PCT(100), LV_PCT(100));
    lv_obj_set_pos(s_ota_prompt, 0, 0);
    lv_obj_set_style_bg_color(s_ota_prompt, lv_color_hex(0x0B1118), 0);
    lv_obj_set_style_bg_opa(s_ota_prompt, LV_OPA_70, 0);
    lv_obj_clear_flag(s_ota_prompt, LV_OBJ_FLAG_SCROLLABLE);

    /* 240×240 固定行布局（卡片 216×208 @(12,16)，每行独立 y）：
         标题      卡内 y=8   高 28（22px）→ 8..36
         版本行    y=40  高 22（16px）→ 40..62
         大小行    y=64  高 22（16px）→ 64..86
         内容说明  y=88  高 44（16px×2 行，超出截断）→ 88..132
         选项行    y=140 高 34（含高亮框）→ 140..174
         操作说明  y=180 高 22（16px）→ 180..202（卡片内底 208） */
    lv_obj_t *card = lv_obj_create(s_ota_prompt);
    lv_obj_remove_style_all(card);
    lv_obj_set_pos(card, 12, (s_screen_height - 208) / 2);
    lv_obj_set_size(card, 216, 208);
    lv_obj_set_style_radius(card, 14, 0);
    lv_obj_set_style_bg_color(card, lv_color_hex(0x1B242C), 0);
    lv_obj_set_style_bg_opa(card, LV_OPA_COVER, 0);
    lv_obj_set_style_border_width(card, 1, 0);
    lv_obj_set_style_border_color(card, lv_color_hex(0x2C4A52), 0);
    lv_obj_clear_flag(card, LV_OBJ_FLAG_SCROLLABLE);

    lv_obj_t *title = lv_label_create(card);
    lv_obj_set_width(title, 192);
    lv_obj_set_pos(title, 12, 8);
    lv_obj_set_style_text_align(title, LV_TEXT_ALIGN_CENTER, 0);
    lv_obj_set_style_text_font(title, &font_puhui_22_4, 0);
    lv_obj_set_style_text_color(title, lv_color_hex(0xFFFFFF), 0);
    lv_label_set_text(title, "发现新版本");

    char buf[96];
    snprintf(buf, sizeof(buf), "版本  %s", (version && version[0]) ? version : "未知");
    lv_obj_t *ver = lv_label_create(card);
    lv_obj_set_pos(ver, 14, 40);
    lv_obj_set_width(ver, 188);
    lv_obj_set_style_text_font(ver, &font_puhui_16_4, 0);
    lv_obj_set_style_text_color(ver, lv_color_hex(0x4ECDC4), 0);
    lv_label_set_long_mode(ver, LV_LABEL_LONG_DOT);
    lv_label_set_text(ver, buf);

    if (size_text && size_text[0]) {
        snprintf(buf, sizeof(buf), "大小  %s", size_text);
        lv_obj_t *sz = lv_label_create(card);
        lv_obj_set_pos(sz, 14, 64);
        lv_obj_set_width(sz, 188);
        lv_obj_set_style_text_font(sz, &font_puhui_16_4, 0);
        lv_obj_set_style_text_color(sz, lv_color_hex(0x8FA6B2), 0);
        lv_label_set_text(sz, buf);
    }

    /* 升级内容说明：固定两行高度，超出用省略号截断，不会压到选项行 */
    lv_obj_t *desc = lv_label_create(card);
    lv_obj_set_pos(desc, 14, 88);
    lv_obj_set_width(desc, 188);
    lv_obj_set_height(desc, 44);
    lv_obj_set_style_text_font(desc, &font_puhui_16_4, 0);
    lv_obj_set_style_text_color(desc, lv_color_hex(0xB9CBD5), 0);
    lv_label_set_long_mode(desc, LV_LABEL_LONG_DOT);
    lv_label_set_text(desc, (notes && notes[0]) ? notes : "系统更新，修复已知问题");

    /* 选项行：高度 34 足够容纳选中高亮框 */
    static const char *labels[2] = {"确定", "取消"};
    for (int i = 0; i < 2; i++) {
        lv_obj_t *b = lv_obj_create(card);
        lv_obj_remove_style_all(b);
        lv_obj_set_pos(b, 28 + i * 96, 140);
        lv_obj_set_size(b, 84, 34);
        lv_obj_set_style_radius(b, 17, 0);
        lv_obj_clear_flag(b, LV_OBJ_FLAG_SCROLLABLE);
        lv_obj_t *t = lv_label_create(b);
        lv_obj_align(t, LV_ALIGN_CENTER, 0, 0);
        lv_obj_set_style_text_font(t, &font_puhui_16_4, 0);
        lv_label_set_text(t, labels[i]);
        s_ota_prompt_btn[i] = b;
    }

    s_ota_prompt_sel = 0;
    ota_prompt_apply_choice();
    lv_obj_move_foreground(s_ota_prompt);
    s_ota_prompt_visible = true;
    eeui_port_lvgl_unlock();
}

extern "C" void eeui_port_ota_prompt_choice(int idx)
{
    if (!s_ota_prompt_visible) return;
    s_ota_prompt_sel = (idx == 1) ? 1 : 0;
    if (!lvgl_lock(120)) return;
    ota_prompt_apply_choice();
    if (s_ota_prompt && lv_obj_is_valid(s_ota_prompt)) {
        lv_obj_move_foreground(s_ota_prompt);
    }
    eeui_port_lvgl_unlock();
}

extern "C" void eeui_port_ota_prompt_hide(void)
{
    s_ota_prompt_visible = false;
    if (s_ota_prompt == NULL) return;
    if (!lvgl_lock(300)) return;
    if (s_ota_prompt && lv_obj_is_valid(s_ota_prompt)) {
        lv_obj_delete(s_ota_prompt);
    }
    s_ota_prompt = NULL;
    s_ota_prompt_btn[0] = s_ota_prompt_btn[1] = NULL;
    eeui_port_lvgl_unlock();
}

// ==================== 绑定码提示弹窗（确认 / 取消） ====================
// 与升级询问弹窗同一交互模型：BOOT 短按切换选项、长按确认（交互在 launcher.c）。
// 颜色取当前主题；服务端重连下发新码时经 update_code 实时刷新。
static lv_obj_t *s_bind_prompt = NULL;
static lv_obj_t *s_bind_code_label = NULL;
static lv_obj_t *s_bind_btn[2] = {NULL, NULL};
static int s_bind_sel = 0;

static void bind_prompt_apply_choice(void)
{
    const ui_palette_t *pal = ui_theme_palette();
    for (int i = 0; i < 2; i++) {
        lv_obj_t *b = s_bind_btn[i];
        if (b == NULL || !lv_obj_is_valid(b)) continue;
        bool sel = (i == s_bind_sel);
        lv_obj_set_style_bg_color(b, lv_color_hex(sel ? pal->accent : pal->card), 0);
        lv_obj_set_style_bg_opa(b, LV_OPA_COVER, 0);
        lv_obj_set_style_border_width(b, sel ? 0 : 1, 0);
        lv_obj_set_style_border_color(b, lv_color_hex(pal->border), 0);
        lv_obj_t *txt = lv_obj_get_child(b, 0);
        if (txt && lv_obj_is_valid(txt)) {
            lv_obj_set_style_text_color(
                txt, lv_color_hex(sel ? pal->on_accent : pal->text), 0);
        }
    }
}

extern "C" void eeui_port_bind_prompt_show(const char *code)
{
    if (!s_lvgl_ready) return;
    if (!lvgl_lock(300)) return;
    if (s_bind_prompt && lv_obj_is_valid(s_bind_prompt)) {
        lv_obj_delete(s_bind_prompt);
        s_bind_prompt = NULL;
        s_bind_btn[0] = s_bind_btn[1] = NULL;
        s_bind_code_label = NULL;
    }
    const ui_palette_t *pal = ui_theme_palette();

    s_bind_prompt = lv_obj_create(lv_scr_act());
    lv_obj_remove_style_all(s_bind_prompt);
    lv_obj_set_size(s_bind_prompt, LV_PCT(100), LV_PCT(100));
    lv_obj_set_pos(s_bind_prompt, 0, 0);
    lv_obj_set_style_bg_color(s_bind_prompt, lv_color_hex(pal->overlay), 0);
    lv_obj_set_style_bg_opa(s_bind_prompt, LV_OPA_70, 0);
    lv_obj_clear_flag(s_bind_prompt, LV_OBJ_FLAG_SCROLLABLE);

    /* 卡片 216×160 @(12,40)：标题 y=10、绑定码 y=48、选项行 y=104 */
    lv_obj_t *card = lv_obj_create(s_bind_prompt);
    lv_obj_remove_style_all(card);
    lv_obj_set_pos(card, 12, (s_screen_height - 160) / 2);
    lv_obj_set_size(card, 216, 160);
    lv_obj_set_style_radius(card, 14, 0);
    lv_obj_set_style_bg_color(card, lv_color_hex(pal->card), 0);
    lv_obj_set_style_bg_opa(card, LV_OPA_COVER, 0);
    lv_obj_set_style_border_width(card, 1, 0);
    lv_obj_set_style_border_color(card, lv_color_hex(pal->border), 0);
    lv_obj_clear_flag(card, LV_OBJ_FLAG_SCROLLABLE);

    lv_obj_t *title = lv_label_create(card);
    lv_obj_set_width(title, 192);
    lv_obj_set_pos(title, 12, 10);
    lv_obj_set_style_text_align(title, LV_TEXT_ALIGN_CENTER, 0);
    lv_obj_set_style_text_font(title, &font_puhui_22_4, 0);
    lv_obj_set_style_text_color(title, lv_color_hex(pal->text_strong), 0);
    lv_label_set_text(title, "绑定设备");

    s_bind_code_label = lv_label_create(card);
    lv_obj_set_width(s_bind_code_label, 192);
    lv_obj_set_pos(s_bind_code_label, 12, 48);
    lv_obj_set_style_text_align(s_bind_code_label, LV_TEXT_ALIGN_CENTER, 0);
    lv_obj_set_style_text_font(s_bind_code_label, &font_puhui_22_4, 0);
    lv_obj_set_style_text_color(s_bind_code_label, lv_color_hex(pal->accent), 0);
    lv_label_set_text(s_bind_code_label, (code && code[0]) ? code : "--");

    static const char *labels[2] = {"确认", "取消"};
    for (int i = 0; i < 2; i++) {
        lv_obj_t *b = lv_obj_create(card);
        lv_obj_remove_style_all(b);
        lv_obj_set_pos(b, 16 + i * 100, 104);
        lv_obj_set_size(b, 84, 34);
        lv_obj_set_style_radius(b, 17, 0);
        lv_obj_clear_flag(b, LV_OBJ_FLAG_SCROLLABLE);
        lv_obj_t *t = lv_label_create(b);
        lv_obj_align(t, LV_ALIGN_CENTER, 0, 0);
        lv_obj_set_style_text_font(t, &font_puhui_16_4, 0);
        lv_label_set_text(t, labels[i]);
        s_bind_btn[i] = b;
    }

    s_bind_sel = 0;
    bind_prompt_apply_choice();
    lv_obj_move_foreground(s_bind_prompt);
    eeui_port_lvgl_unlock();
}

extern "C" void eeui_port_bind_prompt_update_code(const char *code)
{
    if (!s_bind_prompt || !code || !code[0]) return;
    if (!lvgl_lock(200)) return;
    if (s_bind_code_label && lv_obj_is_valid(s_bind_code_label)) {
        lv_label_set_text(s_bind_code_label, code);
    }
    if (s_bind_prompt && lv_obj_is_valid(s_bind_prompt)) {
        lv_obj_move_foreground(s_bind_prompt);
    }
    eeui_port_lvgl_unlock();
}

extern "C" void eeui_port_bind_prompt_choice(int idx)
{
    if (!s_bind_prompt) return;
    s_bind_sel = (idx == 1) ? 1 : 0;
    if (!lvgl_lock(120)) return;
    bind_prompt_apply_choice();
    if (s_bind_prompt && lv_obj_is_valid(s_bind_prompt)) {
        lv_obj_move_foreground(s_bind_prompt);
    }
    eeui_port_lvgl_unlock();
}

extern "C" void eeui_port_bind_prompt_hide(void)
{
    if (s_bind_prompt == NULL) return;
    if (!lvgl_lock(300)) return;
    if (s_bind_prompt && lv_obj_is_valid(s_bind_prompt)) {
        lv_obj_delete(s_bind_prompt);
    }
    s_bind_prompt = NULL;
    s_bind_code_label = NULL;
    s_bind_btn[0] = s_bind_btn[1] = NULL;
    eeui_port_lvgl_unlock();
}

void eeui_port_clear_ota_progress(void)
{
    if (!s_lvgl_ready) return;
    if (lvgl_lock(100)) {
        // 删除全屏遮罩（自动销毁其子对象 arc + label）
        if (s_ota_overlay && lv_obj_is_valid(s_ota_overlay)) {
            lv_obj_delete(s_ota_overlay);
            s_ota_overlay = NULL;
        }
        s_ota_arc = NULL;
        s_ota_label = NULL;
        s_ota_info_label = NULL;
        s_ota_status_label = NULL;
        s_ota_visible = false;   /* 恢复原界面，菜单/按键可以继续工作 */

        // 恢复隐藏的图标（取消隐藏）
        if (s_bat_ui.body != NULL && lv_obj_is_valid(s_bat_ui.body)) {
            lv_obj_remove_flag(s_bat_ui.body, LV_OBJ_FLAG_HIDDEN);
            lv_obj_remove_flag(s_bat_ui.top, LV_OBJ_FLAG_HIDDEN);
            lv_obj_remove_flag(s_bat_ui.label, LV_OBJ_FLAG_HIDDEN);
            lv_obj_remove_flag(s_bat_ui.fill, LV_OBJ_FLAG_HIDDEN);
        }
        if (s_vol_ui.icon != NULL && lv_obj_is_valid(s_vol_ui.icon)) {
            lv_obj_remove_flag(s_vol_ui.icon, LV_OBJ_FLAG_HIDDEN);
        }
        if (s_sig_ui.canvas != NULL && lv_obj_is_valid(s_sig_ui.canvas)) {
            lv_obj_remove_flag(s_sig_ui.canvas, LV_OBJ_FLAG_HIDDEN);
        }

        lvgl_unlock();
    }
}

// ==================== 状态文字 ====================
void eeui_port_set_status_text(const char *text, bool need_ani, const char *align)
{
    if (s_ui_suspended) return;
    if (!s_lvgl_ready || !text) return;
    if (lvgl_lock(100)) {
        if (s_status_label == NULL) {
            s_status_label = lv_label_create(s_container);
            lv_label_set_long_mode(s_status_label, LV_LABEL_LONG_WRAP);
            lv_obj_set_width(s_status_label, s_screen_width);
            lv_obj_set_style_text_font(s_status_label, &font_puhui_16_4, 0);
            lv_obj_set_style_text_color(s_status_label, lv_color_black(), 0);
            lv_obj_set_style_bg_color(s_status_label, lv_color_white(), 0);
            lv_obj_set_style_bg_opa(s_status_label, LV_OPA_50, 0);
            lv_obj_set_style_pad_left(s_status_label, 3, 0);
            lv_obj_set_style_pad_right(s_status_label, 3, 0);
            lv_obj_move_foreground(s_status_label);
        }
        lv_label_set_text(s_status_label, text);
        lv_obj_update_layout(s_status_label);
        lv_obj_set_pos(s_status_label, 0, 3);
        if (strcmp(align ? align : "top_left", "bottom_center") == 0) {
            lv_coord_t w = lv_obj_get_self_width(s_status_label);
            lv_obj_set_pos(s_status_label, s_screen_width / 2 - w / 2, s_screen_height - 30);
        }
        // 统一重排层级，确保图标在最前
        ui_reorder_layers();
        // 机器人模式下隐藏文字（避免 TTS 播报时重新创建显示）
        if (s_robot_mode) lv_obj_add_flag(s_status_label, LV_OBJ_FLAG_HIDDEN);
        lvgl_unlock();
    }
}

// ==================== 底部字幕 ====================
void eeui_port_set_bottom_text(const char *text)
{
    if (s_ui_suspended) return;
    if (!s_lvgl_ready || !text) return;
    if (lvgl_lock(100)) {
        if (s_bottom_label == NULL) {
            s_bottom_label = lv_label_create(s_container);
            lv_label_set_long_mode(s_bottom_label, LV_LABEL_LONG_WRAP);
            lv_obj_set_width(s_bottom_label, s_screen_width);
            lv_obj_set_style_text_font(s_bottom_label, &font_puhui_16_4, 0);
            lv_obj_set_style_text_color(s_bottom_label, lv_color_make(25, 50, 83), 0);
            lv_obj_set_style_bg_color(s_bottom_label, lv_color_white(), 0);
            lv_obj_set_style_bg_opa(s_bottom_label, LV_OPA_50, 0);
            // 内边距收窄：240px 屏 15 个字(≈236px) 需内容区≥237px，5+5 边距会换行
            lv_obj_set_style_pad_left(s_bottom_label, 1, 0);
            lv_obj_set_style_pad_right(s_bottom_label, 1, 0);
            lv_obj_move_foreground(s_bottom_label);
        }
        lv_label_set_text(s_bottom_label, text);
        lv_obj_update_layout(s_bottom_label);
        lv_coord_t h = lv_obj_get_self_height(s_bottom_label);
        lv_obj_set_pos(s_bottom_label, 0, s_screen_height - h - 5);
        // 统一重排层级，确保图标在最前
        ui_reorder_layers();
        // 机器人模式下隐藏字幕（避免 TTS 播报时重新创建显示）
        if (s_robot_mode) lv_obj_add_flag(s_bottom_label, LV_OBJ_FLAG_HIDDEN);
        lvgl_unlock();
    }
}

// ==================== 工具状态（底部，独立于字幕）====================
// 与字幕同位置但独立标签，显示时覆盖字幕，清除后字幕恢复可见
void eeui_port_set_tool_status_text(const char *text)
{
    if (!s_lvgl_ready || !text) return;
    if (lvgl_lock(100)) {
        if (s_tool_status_label == NULL) {
            s_tool_status_label = lv_label_create(s_container);
            lv_label_set_long_mode(s_tool_status_label, LV_LABEL_LONG_WRAP);
            lv_obj_set_width(s_tool_status_label, s_screen_width);
            lv_obj_set_style_text_font(s_tool_status_label, &font_puhui_16_4, 0);
            lv_obj_set_style_text_color(s_tool_status_label, lv_color_make(80, 80, 200), 0);
            lv_obj_set_style_bg_color(s_tool_status_label, lv_color_white(), 0);
            lv_obj_set_style_bg_opa(s_tool_status_label, LV_OPA_80, 0);
            lv_obj_set_style_pad_left(s_tool_status_label, 5, 0);
            lv_obj_set_style_pad_right(s_tool_status_label, 5, 0);
        }
        lv_label_set_text(s_tool_status_label, text);
        lv_obj_update_layout(s_tool_status_label);
        lv_coord_t h = lv_obj_get_self_height(s_tool_status_label);
        // 与字幕相同位置（底部）
        lv_obj_set_pos(s_tool_status_label, 0, s_screen_height - h - 5);
        // 移到最前，覆盖字幕
        lv_obj_move_foreground(s_tool_status_label);
        // 机器人模式下隐藏工具状态文字
        if (s_robot_mode) lv_obj_add_flag(s_tool_status_label, LV_OBJ_FLAG_HIDDEN);
        lvgl_unlock();
    }
}

void eeui_port_clear_tool_status(void)
{
    if (!s_lvgl_ready || !s_tool_status_label) return;
    if (lvgl_lock(100)) {
        if (s_tool_status_label && lv_obj_is_valid(s_tool_status_label)) {
            lv_obj_delete(s_tool_status_label);
            s_tool_status_label = NULL;
        }
        lvgl_unlock();
    }
}

extern "C" lv_obj_t *eeui_port_get_container(void)
{
    return s_container;
}

// ==================== 背光 ====================
void eeui_port_set_brightness(int percent)
{
    if (percent < 0) percent = 0;
    if (percent > 100) percent = 100;
    // 检查是否配置了背光引脚（未配置时 LEDC 通道未初始化）
    if (board_get_config()->display_bl < 0) {
        ESP_LOGW(TAG, "未配置背光引脚，无法设置亮度");
        return;
    }
    // LEDC_TIMER_8_BIT → max duty = 255
    uint32_t duty = (uint32_t)(percent * 255 / 100);
    esp_err_t ret = ledc_set_duty(LEDC_LOW_SPEED_MODE, LEDC_CHANNEL_2, duty);
    if (ret == ESP_OK) {
        ledc_update_duty(LEDC_LOW_SPEED_MODE, LEDC_CHANNEL_2);
        ESP_LOGI(TAG, "背光亮度: %d%% (duty=%lu)", percent, (unsigned long)duty);
    } else {
        ESP_LOGW(TAG, "设置背光占空比失败: %s", esp_err_to_name(ret));
    }
}

// ==================== 电量 ====================
// 对齐 Arduino eeui.cpp render_battery_todo（12x16 电池外框 + 正极 + 百分比文字 + 内部电量条）
#define BAT_WIDTH  12
#define BAT_HEIGHT 16
#define BAT_TOP_W  4
#define BAT_TOP_H  2

// 充电闪电顶点跟随电池位置更新（收在电池框内，避免线宽把笔画顶出外框）
static void battery_bolt_update_points(void)
{
    int x = s_bat_ui.x;
    int y = s_bat_ui.y;
    s_bolt_pts[0].x = x + 8;  s_bolt_pts[0].y = y + 2;
    s_bolt_pts[1].x = x + 4;  s_bolt_pts[1].y = y + 9;
    s_bolt_pts[2].x = x + 7;  s_bolt_pts[2].y = y + 9;
    s_bolt_pts[3].x = x + 3;  s_bolt_pts[3].y = y + 14;
    if (s_bat_ui.bolt && lv_obj_is_valid(s_bat_ui.bolt)) {
        lv_line_set_points(s_bat_ui.bolt, s_bolt_pts, 4);
    }
}

// 充电动画（400ms 一帧）：
// 1) 闪电明暗闪烁；
// 2) 电量条在“当前电量 55% ↔ 100%”之间律动，形成明显的充能脉冲；
// 3) 电量条统一改成黄色，和放电绿色区分。
static void battery_bolt_timer_cb(lv_timer_t *timer)
{
    static bool phase = false;
    phase = !phase;

    if (s_bat_ui.bolt && lv_obj_is_valid(s_bat_ui.bolt)) {
        lv_obj_set_style_opa(s_bat_ui.bolt, phase ? LV_OPA_COVER : LV_OPA_40, 0);
    }
    if (s_bat_ui.fill && lv_obj_is_valid(s_bat_ui.fill) && s_bat_ui.body) {
        int max_h = BAT_HEIGHT - 4;
        int target = max_h * s_bat_ui.percent / 100;
        int h = phase ? target : target * 55 / 100;
        if (h < 2) h = 2;
        lv_obj_set_size(s_bat_ui.fill, BAT_WIDTH - 4, h);
        lv_obj_set_pos(s_bat_ui.fill, s_bat_ui.x + 2,
                       s_bat_ui.y + 2 + (max_h - h));
        lv_obj_set_style_bg_color(s_bat_ui.fill, lv_color_make(255, 200, 0), 0);
        lv_obj_set_style_bg_opa(s_bat_ui.fill, LV_OPA_COVER, 0);
    }
}

// 恢复放电态电量条（充电动画期间尺寸/颜色被改写，结束时要还原）
static void battery_fill_restore(void)
{
    if (!s_bat_ui.fill || !lv_obj_is_valid(s_bat_ui.fill)) return;
    int max_h = BAT_HEIGHT - 4;
    int h = max_h * s_bat_ui.percent / 100;
    lv_obj_set_size(s_bat_ui.fill, BAT_WIDTH - 4, h);
    lv_obj_set_pos(s_bat_ui.fill, s_bat_ui.x + 2, s_bat_ui.y + 2 + (max_h - h));
    lv_obj_set_style_bg_color(s_bat_ui.fill,
        s_bat_ui.percent <= 20 ? lv_color_make(255, 0, 0) : lv_color_make(0, 180, 80), 0);
    lv_obj_set_style_bg_opa(s_bat_ui.fill, LV_OPA_COVER, 0);
}

void eeui_port_set_charging(bool charging)
{
    s_bat_ui.charging = charging;
    if (!s_lvgl_ready) return;
    // LVGL 可能正在解码 GIF 等长任务，锁超时放宽；拿不到锁时下次轮询会自动重试
    if (!lvgl_lock(500)) return;

    if (charging) {
        if (s_bat_ui.bolt && lv_obj_is_valid(s_bat_ui.bolt) && s_bolt_timer) {
            lvgl_unlock();   // 已处于充电态且动画正常，无需重复设置
            return;
        }
        if (!s_bat_ui.bolt || !lv_obj_is_valid(s_bat_ui.bolt)) {
            s_bat_ui.bolt = lv_line_create(s_container);
            lv_obj_remove_flag(s_bat_ui.bolt, LV_OBJ_FLAG_CLICKABLE);
            lv_obj_remove_flag(s_bat_ui.bolt, LV_OBJ_FLAG_SCROLLABLE);
            lv_obj_set_pos(s_bat_ui.bolt, 0, 0);
            lv_obj_set_size(s_bat_ui.bolt, s_screen_width, s_screen_height);
            lv_obj_set_style_line_width(s_bat_ui.bolt, 2, 0);
            lv_obj_set_style_line_color(s_bat_ui.bolt, lv_color_make(255, 220, 0), 0);
            lv_obj_set_style_line_rounded(s_bat_ui.bolt, true, 0);
            lv_obj_set_style_bg_opa(s_bat_ui.bolt, LV_OPA_TRANSP, 0);
        }
        // 进入充电态时立即把电量条改黄，避免动画首帧出现绿色
        if (s_bat_ui.fill && lv_obj_is_valid(s_bat_ui.fill)) {
            lv_obj_set_style_bg_color(s_bat_ui.fill, lv_color_make(255, 200, 0), 0);
        }
        battery_bolt_update_points();
        if (!s_bolt_timer) {
            s_bolt_timer = lv_timer_create(battery_bolt_timer_cb, 400, NULL);
        }
    } else {
        // 注意：不能用 bolt 是否存在作为条件。
        // hide_battery() 等路径可能已经删掉 bolt，若以此跳过清理，
        // 定时器会继续运行导致拔电后电量条一直脉冲闪烁。
        if (s_bat_ui.bolt) {
            if (lv_obj_is_valid(s_bat_ui.bolt)) lv_obj_delete(s_bat_ui.bolt);
            s_bat_ui.bolt = NULL;
        }
        if (s_bolt_timer) {
            lv_timer_delete(s_bolt_timer);
            s_bolt_timer = NULL;
        }
        battery_fill_restore();
        lvgl_unlock();
        return;
    }

    ui_reorder_layers();
    lvgl_unlock();
}

int eeui_port_render_battery(int percent)
{
    if (s_ui_suspended) return 0;
    if (!s_lvgl_ready) return 0;
    if (percent < 0) percent = 0;
    if (percent > 100) percent = 100;

    if (lvgl_lock(100)) {
        s_bat_ui.percent = percent;
        bool is_low_bat = (percent <= 20);
        int offset_right = get_bat_offset(percent);
        int x = s_screen_width - offset_right;
        int y = 2;
        int fill_h = (BAT_HEIGHT - 4) * percent / 100;

        if (s_bat_ui.body == NULL) {
            // 首次创建：电池外框
            s_bat_ui.body = lv_obj_create(s_container);
            lv_obj_set_size(s_bat_ui.body, BAT_WIDTH, BAT_HEIGHT);
            lv_obj_set_style_radius(s_bat_ui.body, 3, 0);
            lv_obj_set_style_border_width(s_bat_ui.body, 1, 0);
            lv_obj_set_style_border_color(s_bat_ui.body, lv_color_make(80, 80, 80), 0);
            lv_obj_set_style_bg_color(s_bat_ui.body, lv_color_white(), 0);
            lv_obj_set_style_bg_opa(s_bat_ui.body, LV_OPA_TRANSP, 0);
            lv_obj_set_scrollbar_mode(s_bat_ui.body, LV_SCROLLBAR_MODE_OFF);
            lv_obj_remove_flag(s_bat_ui.body, LV_OBJ_FLAG_SCROLLABLE);

            // 电池正极（顶部小方块）
            s_bat_ui.top = lv_obj_create(s_container);
            lv_obj_set_size(s_bat_ui.top, BAT_TOP_W, BAT_TOP_H);
            lv_obj_set_style_radius(s_bat_ui.top, 1, 0);
            lv_obj_set_style_border_width(s_bat_ui.top, 1, 0);
            lv_obj_set_style_border_color(s_bat_ui.top, lv_color_make(80, 80, 80), 0);
            lv_obj_set_style_bg_color(s_bat_ui.top, lv_color_make(80, 80, 80), 0);
            lv_obj_set_style_bg_opa(s_bat_ui.top, LV_OPA_COVER, 0);
            lv_obj_set_scrollbar_mode(s_bat_ui.top, LV_SCROLLBAR_MODE_OFF);
            lv_obj_remove_flag(s_bat_ui.top, LV_OBJ_FLAG_SCROLLABLE);

            // 百分比文字
            s_bat_ui.label = lv_label_create(s_container);
            lv_obj_set_style_text_font(s_bat_ui.label, &font_puhui_16_4, 0);

            // 内部电量条
            s_bat_ui.fill = lv_obj_create(s_container);
            lv_obj_set_style_radius(s_bat_ui.fill, 1, 0);
            lv_obj_set_style_border_width(s_bat_ui.fill, 0, 0);
            lv_obj_set_scrollbar_mode(s_bat_ui.fill, LV_SCROLLBAR_MODE_OFF);
            lv_obj_remove_flag(s_bat_ui.fill, LV_OBJ_FLAG_SCROLLABLE);
        }

        // 更新位置和大小
        lv_obj_set_pos(s_bat_ui.body, x, y);
        lv_obj_set_pos(s_bat_ui.top, x + BAT_WIDTH / 2 - BAT_TOP_W / 2, y - BAT_TOP_H / 2);

        char buf[16];
        snprintf(buf, sizeof(buf), "%d%%", percent);
        lv_label_set_text(s_bat_ui.label, buf);
        lv_obj_set_pos(s_bat_ui.label, x + BAT_WIDTH + 3, y);

        lv_obj_set_size(s_bat_ui.fill, BAT_WIDTH - 4, fill_h);
        lv_obj_set_pos(s_bat_ui.fill, x + 2, y + 2 + (BAT_HEIGHT - 4 - fill_h));

        // 低电量红色，正常绿色，充电中黄色（与放电态明显区分）
        lv_color_t fill_color = is_low_bat ? lv_color_make(255, 0, 0) : lv_color_make(0, 180, 80);
        if (s_bat_ui.charging) fill_color = lv_color_make(255, 200, 0);
        lv_obj_set_style_bg_color(s_bat_ui.fill, fill_color, 0);
        lv_obj_set_style_bg_opa(s_bat_ui.fill, LV_OPA_COVER, 0);

        // 充电闪电跟随电池位置
        s_bat_ui.x = x;
        s_bat_ui.y = y;
        if (s_bat_ui.bolt && lv_obj_is_valid(s_bat_ui.bolt)) {
            battery_bolt_update_points();
        }

        ui_reorder_layers();
        lvgl_unlock();
        return 1;
    }
    return 0;
}

void eeui_port_hide_battery(void)
{
    if (!s_lvgl_ready) return;
    if (lvgl_lock(100)) {
        if (s_bat_ui.body && lv_obj_is_valid(s_bat_ui.body)) lv_obj_delete(s_bat_ui.body);
        if (s_bat_ui.top && lv_obj_is_valid(s_bat_ui.top)) lv_obj_delete(s_bat_ui.top);
        if (s_bat_ui.label && lv_obj_is_valid(s_bat_ui.label)) lv_obj_delete(s_bat_ui.label);
        if (s_bat_ui.fill && lv_obj_is_valid(s_bat_ui.fill)) lv_obj_delete(s_bat_ui.fill);
        if (s_bat_ui.bolt && lv_obj_is_valid(s_bat_ui.bolt)) lv_obj_delete(s_bat_ui.bolt);
        if (s_bolt_timer) {
            lv_timer_delete(s_bolt_timer);
            s_bolt_timer = NULL;
        }
        s_bat_ui = {};
        lvgl_unlock();
    }
}

// ==================== 音量、信号 ====================

// LVGL 9.2 canvas 辅助：填充矩形（逐像素，替代废弃的 lv_canvas_draw_rect）
static void canvas_fill_rect(lv_obj_t *canvas, int x, int y, int w, int h, lv_color_t color, lv_opa_t opa)
{
    for (int row = y; row < y + h; row++) {
        for (int col = x; col < x + w; col++) {
            lv_canvas_set_px(canvas, col, row, color, opa);
        }
    }
}

// LVGL 9.2 canvas 辅助：画点（替代单像素 lv_canvas_draw_rect）
static void canvas_draw_px(lv_obj_t *canvas, int x, int y, lv_color_t color, lv_opa_t opa)
{
    lv_canvas_set_px(canvas, x, y, color, opa);
}

// 音量图标 + 进度条（Arduino 一致）
#define VOL_CANVAS_W 28
#define VOL_CANVAS_H 32
#define VOL_BAR_W 20
#define VOL_BAR_H 140

// 信号强度图标
#define SIG_CANVAS_W 28
#define SIG_CANVAS_H 32

static void volume_hide_cb(void *arg)
{
    // LVGL 忙（开机/重连期间 GIF 解码等）时锁可能超时；失败则重新排程，确保最终隐藏
    if (!lvgl_lock(200)) {
        if (s_vol_ui.hide_timer) {
            esp_timer_start_once(s_vol_ui.hide_timer, 200000);
        }
        return;
    }
    if (s_vol_ui.bar && lv_obj_is_valid(s_vol_ui.bar)) {
        lv_obj_add_flag(s_vol_ui.bar, LV_OBJ_FLAG_HIDDEN);
    }
    if (s_vol_ui.label && lv_obj_is_valid(s_vol_ui.label)) {
        lv_obj_add_flag(s_vol_ui.label, LV_OBJ_FLAG_HIDDEN);
    }
    lvgl_unlock();
}

void eeui_port_render_volume(float volume)
{
    if (s_ui_suspended) return;
    if (!s_lvgl_ready) return;
    if (lvgl_lock(100)) {
        // === 音量图标（LVGL 符号字体，不强制指定字体让系统 fallback）===
        if (s_vol_ui.icon == NULL) {
            s_vol_ui.icon = lv_label_create(s_container);
            lv_label_set_text(s_vol_ui.icon, LV_SYMBOL_VOLUME_MAX);
            /* 音量图标用 LVGL 内置 symbol 字形（仅 montserrat 系列包含），
             * 显式指定避免 fallback 到中文字体（font_puhui_16_4 无 symbol 字形）导致方框 */
            lv_obj_set_style_text_font(s_vol_ui.icon, &lv_font_montserrat_14, 0);
            lv_obj_set_pos(s_vol_ui.icon, 130, 2);
        }

        // 根据实时音量切换符号
        if (volume <= 0.0f) {
            lv_label_set_text(s_vol_ui.icon, LV_SYMBOL_MUTE);
        } else if (volume < 0.5f) {
            lv_label_set_text(s_vol_ui.icon, LV_SYMBOL_VOLUME_MID);
        } else {
            lv_label_set_text(s_vol_ui.icon, LV_SYMBOL_VOLUME_MAX);
        }
        lv_obj_set_style_text_color(s_vol_ui.icon, lv_color_make(80, 80, 80), 0);
        lv_obj_set_pos(s_vol_ui.icon, 130, 2);
        lv_obj_move_foreground(s_vol_ui.icon);

        // === 音量进度条（竖条，Arduino 一致）===
        if (s_vol_ui.bar == NULL) {
            s_vol_ui.bar = lv_bar_create(s_container);
            lv_obj_set_size(s_vol_ui.bar, VOL_BAR_W, VOL_BAR_H);
            lv_bar_set_range(s_vol_ui.bar, 0, 100);
            lv_bar_set_mode(s_vol_ui.bar, LV_BAR_MODE_NORMAL);
            // 进度条位于屏幕左侧中部
            lv_obj_align(s_vol_ui.bar, LV_ALIGN_LEFT_MID, 10, 0);
            // 进度条背景样式
            lv_obj_set_style_bg_color(s_vol_ui.bar, lv_color_make(220, 220, 220), LV_PART_MAIN);
            lv_obj_set_style_bg_opa(s_vol_ui.bar, LV_OPA_50, LV_PART_MAIN);
            lv_obj_set_style_radius(s_vol_ui.bar, 5, LV_PART_MAIN);
            // 进度条指示器样式：蓝紫色渐变
            lv_obj_set_style_bg_color(s_vol_ui.bar, lv_color_make(102, 126, 234), LV_PART_INDICATOR);
            lv_obj_set_style_radius(s_vol_ui.bar, 5, LV_PART_INDICATOR);

            // 百分比标签
            s_vol_ui.label = lv_label_create(s_container);
            lv_obj_set_style_text_font(s_vol_ui.label, &lv_font_montserrat_14, 0);
            lv_label_set_text(s_vol_ui.label, "");
        }

        // 更新进度条位置（始终左侧中部）
        lv_obj_align(s_vol_ui.bar, LV_ALIGN_LEFT_MID, 10, 0);

        // 更新进度条值（Arduino 一致：500ms 动画过渡）
        int val = (int)(volume * 100);
        lv_bar_set_value(s_vol_ui.bar, val, LV_ANIM_ON);
        lv_obj_clear_flag(s_vol_ui.bar, LV_OBJ_FLAG_HIDDEN);
        lv_obj_move_foreground(s_vol_ui.bar);

        char buf[8];
        snprintf(buf, sizeof(buf), "%d%%", val);
        lv_label_set_text(s_vol_ui.label, buf);
        lv_obj_clear_flag(s_vol_ui.label, LV_OBJ_FLAG_HIDDEN);
        lv_obj_align_to(s_vol_ui.label, s_vol_ui.bar, LV_ALIGN_OUT_BOTTOM_MID, 0, 5);

        s_vol_ui.current_volume = volume;

        // 1.5 秒后自动隐藏进度条和标签
        if (s_vol_ui.hide_timer) {
            esp_timer_stop(s_vol_ui.hide_timer);
        }
        if (s_vol_ui.hide_timer == NULL) {
            esp_timer_create_args_t targs = {};
            targs.callback = volume_hide_cb;
            targs.dispatch_method = ESP_TIMER_TASK;
            targs.name = "vol_hide";
            esp_timer_create(&targs, &s_vol_ui.hide_timer);
        }
        esp_timer_start_once(s_vol_ui.hide_timer, 1500000);

        lvgl_unlock();
    }
}

// ==================== 音乐播放器 UI 覆盖层（移植自 xiaozhi-esp32-qingning lcd_display.cc）====================
// 全屏白色覆盖层，包含：歌曲名、艺术家、当前歌词、下句歌词、进度条、当前时间、总时长

static lv_obj_t *s_music_overlay = NULL;             // 覆盖层容器
static lv_obj_t *s_music_song_label = NULL;           // 歌曲名标签
static lv_obj_t *s_music_artist_label = NULL;         // 艺术家标签
static lv_obj_t *s_music_current_lyric = NULL;        // 当前歌词标签
static lv_obj_t *s_music_next_lyric = NULL;           // 下一句歌词标签
static lv_obj_t *s_music_progress_bar = NULL;         // 进度条
static lv_obj_t *s_music_time_label = NULL;           // 当前时间标签
static lv_obj_t *s_music_total_time_label = NULL;     // 总时长标签
static bool s_music_overlay_visible = false;

static void eeui_port_destroy_music_overlay_locked(void)
{
    if (s_music_overlay) {
        lv_obj_delete(s_music_overlay);
        s_music_overlay = NULL;
        s_music_song_label = NULL;
        s_music_artist_label = NULL;
        s_music_current_lyric = NULL;
        s_music_next_lyric = NULL;
        s_music_progress_bar = NULL;
        s_music_time_label = NULL;
        s_music_total_time_label = NULL;
        s_music_overlay_visible = false;
    }
}

static void eeui_port_create_music_overlay_locked(void)
{
    if (s_music_overlay != NULL) return;

    auto screen = lv_scr_act();

    // 创建覆盖层容器 - 不透明白色背景
    s_music_overlay = lv_obj_create(screen);
    lv_obj_set_size(s_music_overlay, s_screen_width, s_screen_height);
    lv_obj_set_style_bg_color(s_music_overlay, lv_color_white(), 0);
    lv_obj_set_style_bg_opa(s_music_overlay, LV_OPA_COVER, 0);
    lv_obj_set_style_radius(s_music_overlay, 0, 0);
    lv_obj_set_style_pad_all(s_music_overlay, 0, 0);
    lv_obj_set_style_border_width(s_music_overlay, 0, 0);
    lv_obj_align(s_music_overlay, LV_ALIGN_TOP_LEFT, 0, 0);
    lv_obj_set_scrollbar_mode(s_music_overlay, LV_SCROLLBAR_MODE_OFF);
    lv_obj_remove_flag(s_music_overlay, LV_OBJ_FLAG_SCROLLABLE);

    // 创建垂直布局容器（中间 90% 区域）
    lv_obj_t *content = lv_obj_create(s_music_overlay);
    lv_obj_set_size(content, (int)(s_screen_width * 0.9f), (int)(s_screen_height * 0.9f));
    lv_obj_set_style_bg_color(content, lv_color_white(), 0);
    lv_obj_set_style_bg_opa(content, LV_OPA_COVER, 0);
    lv_obj_set_style_border_width(content, 0, 0);
    lv_obj_set_style_pad_all(content, 10, 0);
    lv_obj_set_flex_flow(content, LV_FLEX_FLOW_COLUMN);
    lv_obj_set_flex_align(content, LV_FLEX_ALIGN_CENTER, LV_FLEX_ALIGN_CENTER, LV_FLEX_ALIGN_CENTER);
    lv_obj_set_style_pad_row(content, 10, 0);
    lv_obj_align(content, LV_ALIGN_CENTER, 0, 0);
    lv_obj_set_scrollbar_mode(content, LV_SCROLLBAR_MODE_OFF);
    lv_obj_remove_flag(content, LV_OBJ_FLAG_SCROLLABLE);

    // 歌曲名标签 - 顶部
    s_music_song_label = lv_label_create(content);
    lv_obj_set_width(s_music_song_label, (int)(s_screen_width * 0.85f));
    lv_label_set_long_mode(s_music_song_label, LV_LABEL_LONG_SCROLL_CIRCULAR);
    lv_obj_set_style_text_align(s_music_song_label, LV_TEXT_ALIGN_CENTER, 0);
    lv_obj_set_style_text_font(s_music_song_label, &font_puhui_16_4, 0);
    lv_obj_set_style_text_color(s_music_song_label, lv_color_black(), 0);
    lv_label_set_text(s_music_song_label, "未知歌曲");

    // 艺术家标签
    s_music_artist_label = lv_label_create(content);
    lv_obj_set_width(s_music_artist_label, (int)(s_screen_width * 0.85f));
    lv_label_set_long_mode(s_music_artist_label, LV_LABEL_LONG_SCROLL_CIRCULAR);
    lv_obj_set_style_text_align(s_music_artist_label, LV_TEXT_ALIGN_CENTER, 0);
    lv_obj_set_style_text_font(s_music_artist_label, &font_puhui_16_4, 0);
    lv_obj_set_style_text_color(s_music_artist_label, lv_palette_main(LV_PALETTE_GREY), 0);
    lv_label_set_text(s_music_artist_label, "未知艺术家");

    // 当前歌词标签
    s_music_current_lyric = lv_label_create(content);
    lv_obj_set_width(s_music_current_lyric, (int)(s_screen_width * 0.9f));
    lv_label_set_long_mode(s_music_current_lyric, LV_LABEL_LONG_WRAP);
    lv_obj_set_style_text_align(s_music_current_lyric, LV_TEXT_ALIGN_CENTER, 0);
    lv_obj_set_style_text_font(s_music_current_lyric, &font_puhui_16_4, 0);
    lv_obj_set_style_text_color(s_music_current_lyric, lv_color_black(), 0);
    lv_obj_set_style_text_opa(s_music_current_lyric, LV_OPA_COVER, 0);
    lv_label_set_text(s_music_current_lyric, "");
    lv_obj_set_scrollbar_mode(s_music_current_lyric, LV_SCROLLBAR_MODE_OFF);

    // 下一句歌词标签
    s_music_next_lyric = lv_label_create(content);
    lv_obj_set_width(s_music_next_lyric, (int)(s_screen_width * 0.9f));
    lv_label_set_long_mode(s_music_next_lyric, LV_LABEL_LONG_WRAP);
    lv_obj_set_style_text_align(s_music_next_lyric, LV_TEXT_ALIGN_CENTER, 0);
    lv_obj_set_style_text_font(s_music_next_lyric, &font_puhui_16_4, 0);
    lv_obj_set_style_text_color(s_music_next_lyric, lv_palette_main(LV_PALETTE_GREY), 0);
    lv_obj_set_style_text_opa(s_music_next_lyric, LV_OPA_60, 0);
    lv_label_set_text(s_music_next_lyric, "");
    lv_obj_set_scrollbar_mode(s_music_next_lyric, LV_SCROLLBAR_MODE_OFF);

    // 进度条区域
    lv_obj_t *progress_area = lv_obj_create(content);
    lv_obj_set_size(progress_area, (int)(s_screen_width * 0.9f), 36);
    lv_obj_set_style_bg_color(progress_area, lv_color_white(), 0);
    lv_obj_set_style_bg_opa(progress_area, LV_OPA_COVER, 0);
    lv_obj_set_style_border_width(progress_area, 0, 0);
    lv_obj_set_style_pad_all(progress_area, 5, 0);
    lv_obj_remove_flag(progress_area, LV_OBJ_FLAG_SCROLLABLE);
    lv_obj_set_scrollbar_mode(progress_area, LV_SCROLLBAR_MODE_OFF);

    // 当前时间标签 - 左侧
    s_music_time_label = lv_label_create(progress_area);
    lv_obj_set_style_text_font(s_music_time_label, &font_puhui_16_4, 0);
    lv_obj_set_style_text_color(s_music_time_label, lv_color_black(), 0);
    lv_label_set_text(s_music_time_label, "0:00");
    lv_obj_align(s_music_time_label, LV_ALIGN_LEFT_MID, 0, 0);

    // 总时长标签 - 右侧
    s_music_total_time_label = lv_label_create(progress_area);
    lv_obj_set_style_text_font(s_music_total_time_label, &font_puhui_16_4, 0);
    lv_obj_set_style_text_color(s_music_total_time_label, lv_color_black(), 0);
    lv_label_set_text(s_music_total_time_label, "3:00");
    lv_obj_align(s_music_total_time_label, LV_ALIGN_RIGHT_MID, 0, 0);

    // 进度条 - 中间
    s_music_progress_bar = lv_bar_create(progress_area);
    lv_obj_set_size(s_music_progress_bar, (int)(s_screen_width * 0.5f), 6);
    lv_obj_set_style_bg_color(s_music_progress_bar, lv_palette_main(LV_PALETTE_GREY), LV_PART_MAIN);
    lv_obj_set_style_bg_opa(s_music_progress_bar, LV_OPA_30, LV_PART_MAIN);
    lv_obj_set_style_bg_color(s_music_progress_bar, lv_palette_main(LV_PALETTE_BLUE), LV_PART_INDICATOR);
    lv_bar_set_range(s_music_progress_bar, 0, 100);
    lv_bar_set_value(s_music_progress_bar, 0, LV_ANIM_OFF);
    lv_obj_align(s_music_progress_bar, LV_ALIGN_CENTER, 0, 0);

    // 默认隐藏覆盖层
    lv_obj_add_flag(s_music_overlay, LV_OBJ_FLAG_HIDDEN);

    ESP_LOGI(TAG, "音乐播放器覆盖层创建完成");
}

void eeui_port_show_music_player(void)
{
    if (s_ui_suspended) return;
    if (!s_lvgl_ready) return;
    if (lvgl_lock(100)) {
        if (s_music_overlay == NULL) {
            eeui_port_create_music_overlay_locked();
        }
        if (s_music_overlay != NULL) {
            lv_obj_remove_flag(s_music_overlay, LV_OBJ_FLAG_HIDDEN);
            lv_obj_move_foreground(s_music_overlay);
            s_music_overlay_visible = true;
        }
        lvgl_unlock();
    }
}

void eeui_port_hide_music_player(void)
{
    if (!s_lvgl_ready) return;
    // 先恢复电池/音量/WiFi 和销毁覆盖层（需要 LVGL 锁）
    if (lvgl_lock(100)) {
        eeui_port_destroy_music_overlay_locked();

        // 只在非机器人模式下恢复电量/音量/WiFi 图标显示
        // 机器人模式下这些图标应保持隐藏
        if (!s_robot_mode) {
            if (s_bat_ui.body != NULL && lv_obj_is_valid(s_bat_ui.body)) {
                lv_obj_remove_flag(s_bat_ui.body, LV_OBJ_FLAG_HIDDEN);
                lv_obj_remove_flag(s_bat_ui.top, LV_OBJ_FLAG_HIDDEN);
                lv_obj_remove_flag(s_bat_ui.label, LV_OBJ_FLAG_HIDDEN);
                lv_obj_remove_flag(s_bat_ui.fill, LV_OBJ_FLAG_HIDDEN);
            }
            if (s_vol_ui.icon != NULL && lv_obj_is_valid(s_vol_ui.icon)) {
                lv_obj_remove_flag(s_vol_ui.icon, LV_OBJ_FLAG_HIDDEN);
            }
            if (s_sig_ui.canvas != NULL && lv_obj_is_valid(s_sig_ui.canvas)) {
                lv_obj_remove_flag(s_sig_ui.canvas, LV_OBJ_FLAG_HIDDEN);
            }
        }
        lvgl_unlock();
    }
    // 恢复默认表情和状态文字（它们内部自己加锁，不要在锁内调用）
    eeui_port_render_emotion("休息中");
    eeui_port_set_status_text("休息中", true, "top_left");
}

void eeui_port_music_set_song_info(const char *song, const char *artist)
{
    if (!s_lvgl_ready) return;
    if (lvgl_lock(100)) {
        if (s_music_song_label != NULL && song != NULL) {
            lv_label_set_text(s_music_song_label, song);
        }
        if (s_music_artist_label != NULL) {
            if (artist != NULL && strlen(artist) > 0) {
                lv_label_set_text(s_music_artist_label, artist);
            } else {
                lv_label_set_text(s_music_artist_label, "未知艺术家");
            }
        }
        lvgl_unlock();
    }
}

void eeui_port_music_update_lyrics(const char *current_lyric, const char *next_lyric)
{
    if (!s_lvgl_ready) return;
    if (!s_music_overlay_visible) return;
    if (lvgl_lock(100)) {
        if (s_music_current_lyric != NULL && current_lyric != NULL) {
            lv_label_set_text(s_music_current_lyric, current_lyric);
        }
        if (s_music_next_lyric != NULL) {
            if (next_lyric != NULL && strlen(next_lyric) > 0) {
                lv_label_set_text(s_music_next_lyric, next_lyric);
            } else {
                lv_label_set_text(s_music_next_lyric, "");
            }
        }
        lvgl_unlock();
    }
}

void eeui_port_music_update_progress(uint32_t current_ms, uint32_t total_ms)
{
    if (!s_lvgl_ready) return;
    if (!s_music_overlay_visible) return;
    if (lvgl_lock(100)) {
        // 更新进度条
        if (s_music_progress_bar != NULL && total_ms > 0) {
            int progress = (int)((current_ms * 100) / total_ms);
            if (progress > 100) progress = 100;
            lv_bar_set_value(s_music_progress_bar, progress, LV_ANIM_ON);
        }
        // 更新当前时间标签
        if (s_music_time_label != NULL) {
            uint32_t sec = current_ms / 1000;
            uint32_t min = sec / 60;
            sec = sec % 60;
            char buf[16];
            snprintf(buf, sizeof(buf), "%lu:%02lu", (unsigned long)min, (unsigned long)sec);
            lv_label_set_text(s_music_time_label, buf);
        }
        // 更新总时长标签
        if (s_music_total_time_label != NULL && total_ms > 0) {
            uint32_t sec = total_ms / 1000;
            uint32_t min = sec / 60;
            sec = sec % 60;
            char buf[16];
            snprintf(buf, sizeof(buf), "%lu:%02lu", (unsigned long)min, (unsigned long)sec);
            lv_label_set_text(s_music_total_time_label, buf);
        }
        lvgl_unlock();
    }
}

void eeui_port_music_destroy(void)
{
    if (!s_lvgl_ready) return;
    if (lvgl_lock(100)) {
        eeui_port_destroy_music_overlay_locked();
        lvgl_unlock();
    }
}

// ==================== 表情下载中提示 ====================

// 进度条：直接显示下载线程上报的真实进度。
// 【为什么不用 lv_anim / 三角波】之前的实现是 0→100→0 来回扫的"假进度"，
// 现场看着像"没进度还倒着走"。现在进度由 gif_downloader 按"已完成文件数 +
// 当前文件已读字节比例"算好写进 s_emo_dl_progress，只增不减。
// 定时器只负责把新值搬到控件上（LVGL 只能在 LVGL 任务里改控件）。
static void emo_dl_bar_tick(lv_timer_t *t)
{
    (void)t;
    if (s_emo_dl_bar == NULL || !lv_obj_is_valid(s_emo_dl_bar)) return;
    s_emo_dl_ticks++;
    int value = s_emo_dl_progress;
    if (value == lv_bar_get_value(s_emo_dl_bar)) return;
    lv_bar_set_value(s_emo_dl_bar, value, LV_ANIM_OFF);
    ESP_LOGI(TAG, "下载进度 %d%%", value);
    if (s_emo_dl_label != NULL && lv_obj_is_valid(s_emo_dl_label)) {
        lv_label_set_text_fmt(s_emo_dl_label, "表情下载中... %d%%", value);
    }
}

void eeui_port_set_emo_download_progress(int percent)
{
    if (s_ui_suspended) return;
    if (percent < 0) percent = 0;
    if (percent > 100) percent = 100;
    s_emo_dl_progress = percent;
}

void eeui_port_show_emo_downloading(void)
{
    if (s_ui_suspended) return;
    if (!s_lvgl_ready) return;
    if (lvgl_lock(200)) {
        // 已存在则只置顶
        if (s_emo_dl_overlay != NULL && lv_obj_is_valid(s_emo_dl_overlay)) {
            lv_obj_move_foreground(s_emo_dl_overlay);
            lvgl_unlock();
            return;
        }

        // 创建全屏白色遮罩
        s_emo_dl_overlay = lv_obj_create(s_container);
        lv_obj_set_size(s_emo_dl_overlay, s_screen_width, s_screen_height);
        lv_obj_set_pos(s_emo_dl_overlay, 0, 0);
        lv_obj_set_style_bg_color(s_emo_dl_overlay, lv_color_white(), 0);
        lv_obj_set_style_bg_opa(s_emo_dl_overlay, LV_OPA_COVER, 0);
        lv_obj_set_style_border_width(s_emo_dl_overlay, 0, 0);
        lv_obj_set_style_radius(s_emo_dl_overlay, 0, 0);
        lv_obj_set_style_pad_all(s_emo_dl_overlay, 0, 0);
        lv_obj_set_scrollbar_mode(s_emo_dl_overlay, LV_SCROLLBAR_MODE_OFF);
        lv_obj_remove_flag(s_emo_dl_overlay, LV_OBJ_FLAG_SCROLLABLE);
        lv_obj_move_foreground(s_emo_dl_overlay);

        // 进度条（显示真实下载进度，0→100 单向）
        // 【为什么不用圆弧】现场两次都只画出半圈：弧的绘制/局部刷新在这块屏+
        // 这个 LVGL 版本上不可靠（改起止角、改 rotation 都试过）。bar 是纯矩形，
        // 刷新逻辑简单，用户要的"进度条"本来也更适合用 bar 表达。
        s_emo_dl_bar = lv_bar_create(s_emo_dl_overlay);
        lv_obj_set_size(s_emo_dl_bar, 160, 12);
        lv_obj_align(s_emo_dl_bar, LV_ALIGN_CENTER, 0, -12);
        lv_bar_set_range(s_emo_dl_bar, 0, 100);
        lv_bar_set_value(s_emo_dl_bar, 0, LV_ANIM_OFF);
        lv_obj_set_style_bg_color(s_emo_dl_bar, lv_color_hex(0xDDDDDD), LV_PART_MAIN);
        lv_obj_set_style_bg_opa(s_emo_dl_bar, LV_OPA_COVER, LV_PART_MAIN);
        lv_obj_set_style_radius(s_emo_dl_bar, 6, LV_PART_MAIN);
        lv_obj_set_style_bg_color(s_emo_dl_bar, lv_color_hex(0x4A90D9), LV_PART_INDICATOR);
        lv_obj_set_style_radius(s_emo_dl_bar, 6, LV_PART_INDICATOR);

        // 定时器只做"把下载线程写好的百分比搬到控件上"（LVGL 控件只能在 LVGL 任务里改）
        s_emo_dl_ticks = 0;
        s_emo_dl_progress = 0;
        s_emo_dl_timer = lv_timer_create(emo_dl_bar_tick, 80, NULL);

        // 创建提示文字
        s_emo_dl_label = lv_label_create(s_emo_dl_overlay);
        lv_label_set_text(s_emo_dl_label, "表情下载中... 0%");
        lv_obj_set_style_text_font(s_emo_dl_label, &font_puhui_16_4, 0);
        lv_obj_set_style_text_color(s_emo_dl_label, lv_color_hex(0x333333), 0);
        lv_obj_align(s_emo_dl_label, LV_ALIGN_CENTER, 0, 20);

        lvgl_unlock();
    }
    ESP_LOGI(TAG, "显示表情下载中提示");
}

void eeui_port_hide_emo_downloading(void)
{
    if (!s_lvgl_ready) return;
    if (lvgl_lock(200)) {
        if (s_emo_dl_overlay != NULL && lv_obj_is_valid(s_emo_dl_overlay)) {
            // 停止进度条驱动
            if (s_emo_dl_timer) {
                lv_timer_delete(s_emo_dl_timer);
                s_emo_dl_timer = NULL;
            }
            lv_obj_delete(s_emo_dl_overlay);
            s_emo_dl_overlay = NULL;
            s_emo_dl_label = NULL;
            s_emo_dl_bar = NULL;
        }
        lvgl_unlock();
    }

    // 恢复默认表情状态（内部自己加锁，不在锁内调用）
    eeui_port_render_emotion("休息中");
    eeui_port_set_status_text("休息中", true, "top_left");
    ESP_LOGI(TAG, "隐藏表情下载中提示，恢复表情状态（进度条定时器执行 %u 次）",
             (unsigned)s_emo_dl_ticks);

    // 预解码关键表情（"聆听中"、"说话中"），消除首次唤醒时的黑框
    // 原理：首次 GIF 解码需要 LZW 解压 + PSRAM 分配 + 首帧渲染，耗时较长
    // 下载的表情（180x180）比内置的（120x120）大，首次解码更慢
    // 预解码后指令缓存和数据缓存已预热，实际唤醒时解码速度大幅提升
    vTaskDelay(pdMS_TO_TICKS(300));  // 等待"休息中"渲染完成

    const char *prewarm_names[] = {"聆听中", "说话中"};
    for (int i = 0; i < 2; i++) {
        const lv_img_dsc_t *img = find_emotion_img(prewarm_names[i]);
        if (!img) continue;

        if (lvgl_lock(500)) {
            // 创建隐藏的临时 GIF 对象进行预解码
            // lv_gif_set_src 会同步解码首帧（gd_get_frame）
            lv_obj_t *tmp = lv_gif_create(s_container);
            if (tmp) {
                lv_obj_add_flag(tmp, LV_OBJ_FLAG_HIDDEN);  // 隐藏，不影响显示
                lv_gif_set_src(tmp, img);  // 同步解码首帧，预热缓存

                // 立即删除临时对象
                lv_gif_pause(tmp);
                lv_anim_delete(tmp, NULL);
                lv_obj_delete(tmp);
                ESP_LOGI(TAG, "预解码表情: %s", prewarm_names[i]);
            }
            lvgl_unlock();
        }
        vTaskDelay(pdMS_TO_TICKS(50));  // 释放锁让 LVGL 任务运行
    }
    ESP_LOGI(TAG, "表情预解码完成");
}

// ==================== 信号强度图标 ====================

void eeui_port_render_signal(int strength)
{
    if (s_ui_suspended) return;
    if (!s_lvgl_ready) return;
    if (strength == s_sig_ui.last_strength) return;  // 无变化跳过
    s_sig_ui.last_strength = strength;

    if (lvgl_lock(100)) {
        if (s_sig_ui.canvas == NULL) {
            s_sig_ui.canvas = lv_canvas_create(s_container);
            lv_obj_set_size(s_sig_ui.canvas, SIG_CANVAS_W, SIG_CANVAS_H);
            lv_obj_set_style_bg_opa(s_sig_ui.canvas, LV_OPA_TRANSP, 0);
            static uint8_t cbuf[SIG_CANVAS_W * SIG_CANVAS_H * 2];
            lv_canvas_set_buffer(s_sig_ui.canvas, cbuf, SIG_CANVAS_W, SIG_CANVAS_H, LV_COLOR_FORMAT_RGB565);
        }
        // 固定位置：在音量图标(130~144)和电池(x≈188+)之间，不跟随电池跳动
        lv_obj_set_pos(s_sig_ui.canvas, 155, 0);

        // 清空
        lv_canvas_fill_bg(s_sig_ui.canvas, lv_color_white(), LV_OPA_COVER);

        lv_color_t active = lv_color_make(80, 80, 80);
        lv_color_t grey = lv_color_make(215, 215, 215);

        // 弧线中心点（对齐 Arduino：center=(14, 17)）
        // 注意屏幕坐标系 y 轴向下为正，sin(270°)=-1 → y = center_y + radius*sin(rad) = center_y - radius 向上
        const int cx = 14, cy = 17;

        if (strength == 0) {
            // 无信号：灰色信号图标
            // 底部圆点（灰色）
            canvas_fill_rect(s_sig_ui.canvas, cx - 2, cy - 2, 4, 4, grey, LV_OPA_COVER);
            // 三圈弧线全部灰色（对齐 Arduino：240~300, 225~315, 220~320）
            struct { int radius; int start; int end; } arcs[] = {
                {6, 240, 300},
                {10, 225, 315},
                {14, 220, 320},
            };
            for (int i = 0; i < 3; i++) {
                for (int a = arcs[i].start; a <= arcs[i].end; a++) {
                    float rad = a * 3.14159f / 180.0f;
                    int x = cx + (int)(arcs[i].radius * cosf(rad));
                    // 屏幕 y 轴向下，sin(270°)=-1 → y 减小（向上） = 弧线朝上
                    int y = cy + (int)(arcs[i].radius * sinf(rad));
                    if (x >= 0 && x < SIG_CANVAS_W && y >= 0 && y < SIG_CANVAS_H) {
                        canvas_draw_px(s_sig_ui.canvas, x, y, grey, LV_OPA_COVER);
                    }
                }
            }
        } else {
            // 底部圆点
            canvas_fill_rect(s_sig_ui.canvas, cx - 2, cy - 2, 4, 4, active, LV_OPA_COVER);

            // 三圈弧线（对齐 Arduino）
            struct { int radius; int limit; int start; int end; } arcs[] = {
                {6, 1, 240, 300},   // 内圈（strength >= 1）
                {10, 2, 225, 315},  // 中圈（strength >= 2）
                {14, 3, 220, 320},  // 外圈（strength >= 3）
            };
            for (int i = 0; i < 3; i++) {
                lv_color_t color = strength >= arcs[i].limit ? active : grey;
                for (int a = arcs[i].start; a <= arcs[i].end; a++) {
                    float rad = a * 3.14159f / 180.0f;
                    int x = cx + (int)(arcs[i].radius * cosf(rad));
                    // 屏幕 y 轴向下，sin(270°)=-1 → y 减小（向上）= 弧线朝上
                    int y = cy + (int)(arcs[i].radius * sinf(rad));
                    if (x >= 0 && x < SIG_CANVAS_W && y >= 0 && y < SIG_CANVAS_H) {
                        canvas_draw_px(s_sig_ui.canvas, x, y, color, LV_OPA_COVER);
                    }
                }
            }
        }
        lvgl_unlock();
    }
}

// ==================== 屏保（省电模式时钟）====================
// 待机省电时显示：纯黑背景 + 居中大号时间（冒号每秒闪烁）+ 日期星期小字 + 顶部细线装饰。
// 背光同步调暗至 30%（省电），退出屏保时恢复用户设置的亮度。
// 由 power_manager 在待机/活跃状态切换时调用。

static lv_obj_t *s_ss_root = NULL;
static lv_obj_t *s_ss_time_label = NULL;
static lv_obj_t *s_ss_date_label = NULL;
static lv_obj_t *s_ss_deco_line = NULL;
static lv_timer_t *s_ss_timer = NULL;
static int s_ss_brightness_backup = -1;

static void screensaver_tick_cb(lv_timer_t *timer)
{
    if (!s_ss_time_label || !s_ss_date_label) return;
    time_t now = time(NULL);
    struct tm tmv;
    localtime_r(&now, &tmv);
    char buf[16];
    // 大号时间 HH:MM（冒号常显，不闪烁）
    snprintf(buf, sizeof(buf), "%02d:%02d", tmv.tm_hour, tmv.tm_min);
    lv_label_set_text(s_ss_time_label, buf);
    // 日期 + 星期（次级信息，暗灰色）
    static const char *wday_cn[] = {"周日", "周一", "周二", "周三", "周四", "周五", "周六"};
    char date_buf[32];
    snprintf(date_buf, sizeof(date_buf), "%d月%d日 %s", tmv.tm_mon + 1, tmv.tm_mday, wday_cn[tmv.tm_wday]);
    lv_label_set_text(s_ss_date_label, date_buf);
}

// 读取用户设置的亮度（NVS bl_level，set_brightness 指令持久化；未设置过默认 100）
static int screensaver_load_brightness(void)
{
    int level = 100;
    nvs_handle_t h;
    if (nvs_open("esp-ai-kv", NVS_READONLY, &h) == ESP_OK) {
        int32_t v = -1;
        if (nvs_get_i32(h, "bl_level", &v) == ESP_OK && v >= 0 && v <= 100) {
            level = (int)v;
        }
        nvs_close(h);
    }
    return level;
}

bool eeui_port_screensaver_set(bool active)
{
    if (!s_lvgl_mutex || s_display == NULL) return false;  // 无屏/未初始化（C3 headless）
    if (active == (s_ss_root != NULL)) return true;        // 状态未变，已到达目标状态

    if (!lvgl_lock(200)) return false;  // LVGL 锁竞争，调用方应稍后重试

    if (active) {
        // ---- 进入屏保 ----
        // 省电模式开启时，背光由 power_manager 按“变暗→灭屏”两段统一控制，
        // 屏保不再自行调到 30%，避免两套逻辑互相覆盖导致亮度跳变。
        s_ss_brightness_backup = power_manager_is_power_save_enabled() ? -1 : screensaver_load_brightness();
        // 纯黑全屏容器（最顶层，遮住表情/状态）
        s_ss_root = lv_obj_create(lv_scr_act());
        lv_obj_remove_flag(s_ss_root, LV_OBJ_FLAG_SCROLLABLE);
        lv_obj_set_size(s_ss_root, s_screen_width, s_screen_height);
        lv_obj_set_style_bg_color(s_ss_root, lv_color_black(), 0);
        lv_obj_set_style_bg_opa(s_ss_root, LV_OPA_COVER, 0);
        lv_obj_set_style_border_width(s_ss_root, 0, 0);
        lv_obj_set_style_pad_all(s_ss_root, 0, 0);
        lv_obj_set_style_radius(s_ss_root, 0, 0);
        lv_obj_move_foreground(s_ss_root);
        // 装饰：时间上方一条细横线（极简设计，避免画面突兀）
        s_ss_deco_line = lv_obj_create(s_ss_root);
        lv_obj_set_size(s_ss_deco_line, 96, 2);
        lv_obj_set_style_bg_color(s_ss_deco_line, lv_color_hex(0x4A4A4A), 0);
        lv_obj_set_style_bg_opa(s_ss_deco_line, LV_OPA_COVER, 0);
        lv_obj_set_style_border_width(s_ss_deco_line, 0, 0);
        lv_obj_set_style_radius(s_ss_deco_line, 1, 0);
        lv_obj_align(s_ss_deco_line, LV_ALIGN_CENTER, 0, -60);
        // 大号时间（屏幕中央，48px 数字字体）
        s_ss_time_label = lv_label_create(s_ss_root);
        lv_label_set_text(s_ss_time_label, "--:--");
        lv_obj_set_style_text_font(s_ss_time_label, &lv_font_montserrat_48, 0);
        lv_obj_set_style_text_color(s_ss_time_label, lv_color_hex(0xE8E8E8), 0);
        lv_obj_align(s_ss_time_label, LV_ALIGN_CENTER, 0, -10);
        // 日期 + 星期（时间下方，暗灰色次级信息）
        s_ss_date_label = lv_label_create(s_ss_root);
        lv_obj_set_style_text_font(s_ss_date_label, &font_puhui_16_4, 0);
        lv_obj_set_style_text_color(s_ss_date_label, lv_color_hex(0x6E6E6E), 0);
        lv_obj_align(s_ss_date_label, LV_ALIGN_CENTER, 0, 44);
        // 每秒刷新（时间 + 冒号闪烁）
        s_ss_timer = lv_timer_create(screensaver_tick_cb, 1000, NULL);
        screensaver_tick_cb(s_ss_timer);
        // 背光调暗省电（退出时恢复）；省电模式下由 power_manager 负责亮度
        if (s_ss_brightness_backup > 0) {
            eeui_port_set_brightness(30);
        }
        ESP_LOGI(TAG, "屏保已启动（黑底时钟，背光 %s）",
                 s_ss_brightness_backup > 0 ? "30%" : "由省电模式控制");
    } else {
        // ---- 退出屏保 ----
        if (s_ss_timer) { lv_timer_delete(s_ss_timer); s_ss_timer = NULL; }
        if (s_ss_root) { lv_obj_delete(s_ss_root); s_ss_root = NULL; }
        s_ss_root = NULL;
        s_ss_time_label = NULL;
        s_ss_date_label = NULL;
        s_ss_deco_line = NULL;
        // 恢复用户设置的亮度
        if (s_ss_brightness_backup > 0) {
            eeui_port_set_brightness(s_ss_brightness_backup);
            s_ss_brightness_backup = -1;
        }
        ESP_LOGI(TAG, "屏保已退出");
    }

    lvgl_unlock();
    return true;
}

// ==================== 通用卡片渲染（show_card 指令）====================
// 插件下发 JSON 描述的卡片，原生 LVGL 渲染（非 Lua）：
//   - 支持 48px 大号数字字体（mont48）与中文字体（puhui）
//   - 支持天气图标符号（☀☁☂⛅⚡❄，新字体内置）
//   - 卡片对象由系统管理：表情/状态渲染时自动清除（与 Lua 卡片一致）
//
// JSON 协议 v1：
// {
//   "bg": "000000",                                        // 全屏背景色（默认黑，覆盖旧内容）
//   "card": {"x":20,"y":45,"w":200,"h":150,
//            "bg":"1E1E1E","radius":12,"border":"444444"}, // 卡片容器
//   "items": [
//     {"t":"label","text":"☀","x":20,"y":12,"color":"FFD700","font":"puhui"},
//     {"t":"label","text":"30℃","y":8,"color":"FFFFFF","font":"mont48","align":"center"},
//     {"t":"label","text":"北京市","x":52,"y":12,"color":"FFFFFF","font":"puhui"},
//     {"t":"sep","y":86,"color":"3A3A3A"},                  // 容器内水平分隔线
//   ]
// }
// font: "puhui"(16px中文+符号) / "mont48"(48px数字) / 省略=默认14px
// align: "center" 水平居中（x 忽略）

#define MAX_CARD_OBJS 32
static lv_obj_t *s_card_objects[MAX_CARD_OBJS] = {NULL};
static int s_card_object_count = 0;

static void card_track_obj(lv_obj_t *obj)
{
    if (obj && s_card_object_count < MAX_CARD_OBJS) {
        s_card_objects[s_card_object_count++] = obj;
    }
}

static void card_clear_objects(void)
{
    if (s_card_object_count == 0) return;
    for (int i = 0; i < s_card_object_count; i++) {
        if (s_card_objects[i] && lv_obj_is_valid(s_card_objects[i])) {
            lv_obj_delete(s_card_objects[i]);
        }
        s_card_objects[i] = NULL;
    }
    s_card_object_count = 0;
}

static void card_hide_all(void)
{
    for (int i = 0; i < s_card_object_count; i++) {
        if (s_card_objects[i] && lv_obj_is_valid(s_card_objects[i])) {
            lv_obj_add_flag(s_card_objects[i], LV_OBJ_FLAG_HIDDEN);
        }
    }
}

static void card_show_all(void)
{
    for (int i = 0; i < s_card_object_count; i++) {
        if (s_card_objects[i] && lv_obj_is_valid(s_card_objects[i])) {
            lv_obj_remove_flag(s_card_objects[i], LV_OBJ_FLAG_HIDDEN);
        }
    }
}

static lv_color_t card_color(const char *hex)
{
    if (!hex || strlen(hex) < 6) return lv_color_black();
    unsigned long v = strtoul(hex, NULL, 16);
    return lv_color_make((v >> 16) & 0xFF, (v >> 8) & 0xFF, v & 0xFF);
}

static const lv_font_t *card_font(const char *font)
{
    if (!font) return LV_FONT_DEFAULT;
    if (strcmp(font, "puhui") == 0) return &font_puhui_16_4;   /* 中文+天气符号 */
    if (strcmp(font, "mont48") == 0) return &lv_font_montserrat_48; /* 大号数字 */
    return LV_FONT_DEFAULT;
}

static lv_coord_t card_num(cJSON *obj, const char *key, lv_coord_t def)
{
    cJSON *v = cJSON_GetObjectItem(obj, key);
    if (v && cJSON_IsNumber(v)) return (lv_coord_t)v->valuedouble;
    return def;
}

void eeui_port_show_card(const char *json_str)
{
    /* 游戏/功能选择期间不绘制卡片，避免盖住 Lua 界面 */
    if (s_ui_suspended) return;
    if (!s_lvgl_ready || !json_str || !json_str[0]) {
        ESP_LOGW(TAG, "show_card: 未就绪或无数据 (ready=%d)", s_lvgl_ready);
        return;
    }
    ESP_LOGI(TAG, "show_card 收到: %.120s", json_str);

    cJSON *root = cJSON_Parse(json_str);
    if (!root) {
        ESP_LOGW(TAG, "show_card: JSON 解析失败");
        return;
    }
    if (!lvgl_lock(200)) {
        ESP_LOGW(TAG, "show_card: LVGL 锁获取失败（200ms 超时）");
        cJSON_Delete(root);
        return;
    }

    // 1. 全屏背景（默认黑，覆盖旧卡片/旧 Lua 绘制）
    lv_obj_t *bg = lv_obj_create(lv_scr_act());
    lv_obj_remove_flag(bg, LV_OBJ_FLAG_SCROLLABLE);
    lv_obj_set_size(bg, s_screen_width, s_screen_height);
    lv_obj_set_pos(bg, 0, 0);
    lv_obj_set_style_bg_color(bg, card_color(cJSON_GetStringValue(cJSON_GetObjectItem(root, "bg"))), 0);
    lv_obj_set_style_bg_opa(bg, LV_OPA_COVER, 0);
    lv_obj_set_style_border_width(bg, 0, 0);
    lv_obj_set_style_pad_all(bg, 0, 0);
    lv_obj_set_style_radius(bg, 0, 0);
    lv_obj_move_foreground(bg);
    card_track_obj(bg);

    // 2. 卡片容器
    cJSON *card = cJSON_GetObjectItem(root, "card");
    lv_obj_t *container = NULL;
    if (card) {
        lv_coord_t cw = card_num(card, "w", 200);
        lv_coord_t ch = card_num(card, "h", 150);
        container = lv_obj_create(lv_scr_act());
        lv_obj_remove_flag(container, LV_OBJ_FLAG_SCROLLABLE);
        lv_obj_set_size(container, cw, ch);
        lv_obj_set_pos(container, card_num(card, "x", 20), card_num(card, "y", 45));
        lv_obj_set_style_bg_color(container, card_color(cJSON_GetStringValue(cJSON_GetObjectItem(card, "bg"))), 0);
        lv_obj_set_style_bg_opa(container, LV_OPA_COVER, 0);
        lv_obj_set_style_radius(container, card_num(card, "radius", 12), 0);
        lv_obj_set_style_border_width(container, card_num(card, "border_w", 1), 0);
        lv_obj_set_style_border_color(container, card_color(cJSON_GetStringValue(cJSON_GetObjectItem(card, "border"))), 0);
        lv_obj_set_style_pad_all(container, 0, 0);
        card_track_obj(container);
    }

    // 3. items
    cJSON *items = cJSON_GetObjectItem(root, "items");
    if (items && cJSON_IsArray(items)) {
        int n = cJSON_GetArraySize(items);
        for (int i = 0; i < n; i++) {
            cJSON *it = cJSON_GetArrayItem(items, i);
            if (!it) continue;
            const char *t = cJSON_GetStringValue(cJSON_GetObjectItem(it, "t"));
            if (!t) continue;

            if (strcmp(t, "img") == 0) {
                /* 图片元素（天气图标等）：{"t":"img","id":"rain","x":..,"y":..} */
                const char *id = cJSON_GetStringValue(cJSON_GetObjectItem(it, "id"));
                const lv_image_dsc_t *dsc = NULL;
                for (int k = 0; k < weather_icon_count; k++) {
                    if (weather_icon_table[k].id && id &&
                        strcmp(weather_icon_table[k].id, id) == 0) {
                        dsc = weather_icon_table[k].img;
                        break;
                    }
                }
                if (dsc) {
                    lv_obj_t *img = lv_image_create(container ? container : lv_scr_act());
                    lv_image_set_src(img, dsc);
                    lv_obj_set_pos(img, card_num(it, "x", 0), card_num(it, "y", 0));
                    ESP_LOGI(TAG, "show_card img: id=%s @(%d,%d)",
                             id ? id : "?", card_num(it, "x", 0), card_num(it, "y", 0));
                    card_track_obj(img);
                } else {
                    ESP_LOGW(TAG, "show_card img: 未知图标 id=%s", id ? id : "(null)");
                }
                continue;
            }

            if (strcmp(t, "label") == 0) {
                const char *text = cJSON_GetStringValue(cJSON_GetObjectItem(it, "text"));
                const char *font_name = cJSON_GetStringValue(cJSON_GetObjectItem(it, "font"));
                const char *color_hex = cJSON_GetStringValue(cJSON_GetObjectItem(it, "color"));
                const char *align = cJSON_GetStringValue(cJSON_GetObjectItem(it, "align"));
                ESP_LOGI(TAG, "show_card label: text='%s' font=%s color=%s align=%s",
                         text ? text : "(null)", font_name ? font_name : "(默认)",
                         color_hex ? color_hex : "(黑)", align ? align : "left");
                lv_obj_t *lbl = lv_label_create(container ? container : lv_scr_act());
                // 先设置字体再设置文本：确保首次布局就用正确字体（LVGL 9 对
                // 先 text 后 font 的 label 尺寸/渲染可能有顺序依赖）
                lv_obj_set_style_text_font(lbl, card_font(font_name), 0);
                lv_obj_set_style_text_color(lbl, card_color(color_hex), 0);
                lv_label_set_text(lbl, text ? text : "");
                if (align && strcmp(align, "center") == 0) {
                    // 服务端 y 语义 = 距容器顶部的偏移 → 用 TOP_MID 对齐（CENTER 会把
                    // y 当成距卡片中心的偏移，导致元素跑到卡片下部/容器外）
                    lv_obj_align(lbl, LV_ALIGN_TOP_MID, 0, card_num(it, "y", 0));
                } else {
                    lv_obj_set_pos(lbl, card_num(it, "x", 0), card_num(it, "y", 0));
                }
                lv_obj_update_layout(lbl);
                lv_color_t c = card_color(color_hex);
                ESP_LOGI(TAG, "  label诊断: '%s' %dx%d @(%d,%d) 可见=%d 颜色=R%u,G%u,B%u",
                         text ? text : "", lv_obj_get_width(lbl), lv_obj_get_height(lbl),
                         lv_obj_get_x(lbl), lv_obj_get_y(lbl),
                         (int)lv_obj_is_visible(lbl), c.red, c.green, c.blue);
                card_track_obj(lbl);
            } else if (strcmp(t, "sep") == 0 && container) {
                /* 容器内水平分隔线（宽度 = 容器宽 - 2×margin） */
                lv_coord_t margin = card_num(it, "margin", 18);
                lv_obj_t *sep = lv_obj_create(container);
                lv_obj_set_size(sep, (lv_coord_t)lv_obj_get_width(container) - margin * 2, 1);
                lv_obj_set_pos(sep, margin, card_num(it, "y", 0));
                lv_obj_set_style_bg_color(sep, card_color(cJSON_GetStringValue(cJSON_GetObjectItem(it, "color"))), 0);
                lv_obj_set_style_bg_opa(sep, LV_OPA_COVER, 0);
                lv_obj_set_style_border_width(sep, 0, 0);
                card_track_obj(sep);
            }
        }
    }

    cJSON_Delete(root);
    lvgl_unlock();
    ESP_LOGI(TAG, "show_card 渲染完成");
}

// 清除 show_card 卡片（会话边界调用：唤醒/会话结束/断线时让卡片让位恢复表情）
// 与 render_emotion 不同：卡片在会话内（TTS 播报等表情变化）保持显示
void eeui_port_clear_cards(void)
{
    if (!s_lvgl_mutex || s_display == NULL) return;  // 无屏/未初始化（C3 headless）
    if (!lvgl_lock(200)) return;
    card_clear_objects();
    lvgl_unlock();
}

// ==================== 机器人模式 ====================
// 机器人模式：只显示表情 GIF，隐藏所有文字/图标/横条
void eeui_port_set_robot_mode(bool enabled)
{
    s_robot_mode = enabled;
    if (!s_lvgl_ready) return;
    if (!lvgl_lock(100)) return;

    if (enabled) {
        // 隐藏电池图标
        if (s_bat_ui.body && lv_obj_is_valid(s_bat_ui.body)) {
            lv_obj_add_flag(s_bat_ui.body, LV_OBJ_FLAG_HIDDEN);
            lv_obj_add_flag(s_bat_ui.top, LV_OBJ_FLAG_HIDDEN);
            lv_obj_add_flag(s_bat_ui.label, LV_OBJ_FLAG_HIDDEN);
            lv_obj_add_flag(s_bat_ui.fill, LV_OBJ_FLAG_HIDDEN);
        }
        // 隐藏音量图标（含 bar 和 label）
        if (s_vol_ui.icon && lv_obj_is_valid(s_vol_ui.icon)) {
            lv_obj_add_flag(s_vol_ui.icon, LV_OBJ_FLAG_HIDDEN);
            if (s_vol_ui.bar) lv_obj_add_flag(s_vol_ui.bar, LV_OBJ_FLAG_HIDDEN);
            if (s_vol_ui.label) lv_obj_add_flag(s_vol_ui.label, LV_OBJ_FLAG_HIDDEN);
        }
        // 隐藏信号图标
        if (s_sig_ui.canvas && lv_obj_is_valid(s_sig_ui.canvas)) {
            lv_obj_add_flag(s_sig_ui.canvas, LV_OBJ_FLAG_HIDDEN);
        }
        // 隐藏状态文字（顶部横条）
        if (s_status_label && lv_obj_is_valid(s_status_label)) {
            lv_obj_add_flag(s_status_label, LV_OBJ_FLAG_HIDDEN);
        }
        // 隐藏底部字幕
        if (s_bottom_label && lv_obj_is_valid(s_bottom_label)) {
            lv_obj_add_flag(s_bottom_label, LV_OBJ_FLAG_HIDDEN);
        }
        // 隐藏工具状态文字
        if (s_tool_status_label && lv_obj_is_valid(s_tool_status_label)) {
            lv_obj_add_flag(s_tool_status_label, LV_OBJ_FLAG_HIDDEN);
        }
        // 隐藏音乐播放器
        if (s_music_overlay && lv_obj_is_valid(s_music_overlay)) {
            lv_obj_add_flag(s_music_overlay, LV_OBJ_FLAG_HIDDEN);
        }
        // 隐藏 show_card 卡片
        card_hide_all();
        // 隐藏表情下载中提示
        if (s_emo_dl_overlay && lv_obj_is_valid(s_emo_dl_overlay)) {
            lv_obj_add_flag(s_emo_dl_overlay, LV_OBJ_FLAG_HIDDEN);
        }
    } else {
        // 恢复显示：取消隐藏
        if (s_bat_ui.body && lv_obj_is_valid(s_bat_ui.body)) {
            lv_obj_remove_flag(s_bat_ui.body, LV_OBJ_FLAG_HIDDEN);
            lv_obj_remove_flag(s_bat_ui.top, LV_OBJ_FLAG_HIDDEN);
            lv_obj_remove_flag(s_bat_ui.label, LV_OBJ_FLAG_HIDDEN);
            lv_obj_remove_flag(s_bat_ui.fill, LV_OBJ_FLAG_HIDDEN);
        }
        if (s_vol_ui.icon && lv_obj_is_valid(s_vol_ui.icon)) {
            lv_obj_remove_flag(s_vol_ui.icon, LV_OBJ_FLAG_HIDDEN);
        }
        if (s_sig_ui.canvas && lv_obj_is_valid(s_sig_ui.canvas)) {
            lv_obj_remove_flag(s_sig_ui.canvas, LV_OBJ_FLAG_HIDDEN);
        }
        if (s_status_label && lv_obj_is_valid(s_status_label)) {
            lv_obj_remove_flag(s_status_label, LV_OBJ_FLAG_HIDDEN);
        }
        if (s_bottom_label && lv_obj_is_valid(s_bottom_label)) {
            lv_obj_remove_flag(s_bottom_label, LV_OBJ_FLAG_HIDDEN);
        }
        if (s_tool_status_label && lv_obj_is_valid(s_tool_status_label)) {
            lv_obj_remove_flag(s_tool_status_label, LV_OBJ_FLAG_HIDDEN);
        }
        if (s_music_overlay && lv_obj_is_valid(s_music_overlay)) {
            lv_obj_remove_flag(s_music_overlay, LV_OBJ_FLAG_HIDDEN);
        }
        card_show_all();
        if (s_emo_dl_overlay && lv_obj_is_valid(s_emo_dl_overlay)) {
            lv_obj_remove_flag(s_emo_dl_overlay, LV_OBJ_FLAG_HIDDEN);
        }
        // 恢复后统一重排层级
        ui_reorder_layers();
    }

    lvgl_unlock();
    ESP_LOGI(TAG, "机器人模式: %s", enabled ? "开启" : "关闭");
}

bool eeui_port_is_robot_mode(void)
{
    return s_robot_mode;
}

// ==================== 开机选择菜单（launcher，手机桌面式图标网格） ====================
// 正方形图标 + 下方文字，3 列 × 2 行为一页，条目铺满一屏后自动分页；
// A/B 键移动焦点（跨页时轨道整体横移翻页），底部页码圆点指示当前页。
// 全部颜色取自 ui_theme_palette()，三套主题各自成立。
static lv_obj_t *s_launcher = NULL;
static lv_obj_t *s_launcher_track = NULL;  // 图标网格轨道（翻页时整条横移）
/* 尺寸须 >= LAUNCHER_COUNT（宏定义在下方，这里只能写死数字）。
   加天气后是 7 项，数组留 8 个位置，以后加第 8 个不用再动这里。 */
static lv_obj_t *s_launcher_cells[8] = {NULL};
static lv_obj_t *s_launcher_cell_lbl[8] = {NULL};
static lv_obj_t *s_launcher_dots[8] = {NULL};  // 页码圆点
static int s_launcher_dots_n = 0;
static int s_launcher_sel = -1;           // 上次绘制时的选中项
static int s_launcher_page = -1;          // 上次绘制的页码
/* WiFi 信号图标：3 条 lv_line 弧 + 1 个圆点（矢量，背景天然透明）。
   原先用 RGB565 canvas 逐像素画，canvas 没有 alpha，要清掉上一帧只能整块填
   主题底色——纯色背景下看不出来，换成图片壁纸后就是一块突兀的深色方片。 */
static lv_obj_t *s_launcher_wifi_arcs[3] = {NULL, NULL, NULL};
static lv_obj_t *s_launcher_wifi_dot = NULL;
static int s_launcher_wifi_strength = -1;        // 上次绘制的强度（0~3）
static lv_obj_t *s_launcher_bat_fill = NULL;   // 电量填充
static lv_obj_t *s_launcher_bat_label = NULL;  // 电量百分比
static lv_obj_t *s_launcher_offline = NULL;    // 「离线」标识（重连已停止）
static bool s_launcher_offline_shown = false;
static lv_obj_t *s_launcher_srv_dot = NULL;    // 服务连接状态灯（绿=已连接 红=未连接）
static int s_launcher_srv_state = -1;          // 上次绘制状态（0/1）
static lv_obj_t *s_launcher_bat_body = NULL;   // 电池外框（充电时变黄）
static int s_launcher_chg_state = -1;          // 上次充电状态（0/1）

static lv_obj_t *launcher_rect(lv_obj_t *parent, int x, int y, int w, int h,
                               uint32_t color, int radius)
{
    lv_obj_t *o = lv_obj_create(parent);
    lv_obj_remove_style_all(o);
    lv_obj_set_pos(o, x, y);
    lv_obj_set_size(o, w, h);
    lv_obj_set_style_bg_color(o, lv_color_hex(color), 0);
    lv_obj_set_style_bg_opa(o, LV_OPA_COVER, 0);
    lv_obj_set_style_radius(o, radius, 0);
    lv_obj_clear_flag(o, LV_OBJ_FLAG_SCROLLABLE);
    return o;
}

#define LAUNCHER_COUNT   7
#define LAUNCHER_COLS    3
#define LAUNCHER_ROWS    2
#define LAUNCHER_CELLS   (LAUNCHER_COLS * LAUNCHER_ROWS)   // 每页 6 格
#define LAUNCHER_PAGES   ((LAUNCHER_COUNT + LAUNCHER_CELLS - 1) / LAUNCHER_CELLS)
#define LAUNCHER_CELL_W  74
#define LAUNCHER_CELL_H  82
#define LAUNCHER_GRID_X  9
#define LAUNCHER_GRID_Y_MIN  52   // 最靠上的位置（240x240 屏即用此值）
#define LAUNCHER_GRID_H  (LAUNCHER_ROWS * LAUNCHER_CELL_H)   // 164
#define LAUNCHER_DOT_SIZE  6
#define LAUNCHER_DOT_STEP  16
#define LAUNCHER_DOTS_GAP  10     // 网格底到页码圆点的间距

/* 屏幕高度自适应：240x240 时等于原来的 52/210；240x320 时整块（网格+圆点）
   在竖向居中，不会把多出来的 80px 全堆在底部。 */
static int launcher_grid_y(void)
{
    int block = LAUNCHER_GRID_H + LAUNCHER_DOTS_GAP + LAUNCHER_DOT_SIZE;
    int y = (s_screen_height - block) / 2;
    return y < LAUNCHER_GRID_Y_MIN ? LAUNCHER_GRID_Y_MIN : y;
}
static int launcher_dots_y(void)
{
    return launcher_grid_y() + LAUNCHER_GRID_H + LAUNCHER_DOTS_GAP;
}

/* 菜单期间的刷新周期：33ms（30fps）只有 5~6 帧，滑动像跳格。菜单是静态界面、
   不叠加 TTS/表情动画，提到 16ms（60fps）不影响音频链路；退出菜单恢复默认值。 */
#define LAUNCHER_REFR_FAST_MS 16

/* 选中态的颜色渐变只建一次：每次切换都重新 set_style_transition 会让多张卡
   重新解析样式并各失效一次，白白多刷几块区域。 */
static lv_style_transition_dsc_t *launcher_transition(void)
{
    static lv_style_transition_dsc_t s_trans;
    static bool s_ready = false;
    static const lv_style_prop_t props[] = {
        LV_STYLE_BG_COLOR, LV_STYLE_BG_OPA, LV_STYLE_BORDER_COLOR,
        LV_STYLE_BORDER_WIDTH, 0,
    };
    if (!s_ready) {
        lv_style_transition_dsc_init(&s_trans, props, lv_anim_path_ease_out, 150, 0, NULL);
        s_ready = true;
    }
    return &s_trans;
}

static void launcher_set_refr_period(uint32_t ms)
{
    lv_timer_t *t = lv_display_get_refr_timer(NULL);
    if (t) lv_timer_set_period(t, ms);
}

static void launcher_build_cell(int idx, const char *title)
{
    int page = idx / LAUNCHER_CELLS;
    int inpage = idx % LAUNCHER_CELLS;
    int col = inpage % LAUNCHER_COLS;
    int row = inpage / LAUNCHER_COLS;
    lv_obj_t *cell = lv_obj_create(s_launcher_track);
    lv_obj_remove_style_all(cell);
    lv_obj_set_pos(cell, page * s_screen_width + LAUNCHER_GRID_X + col * LAUNCHER_CELL_W,
                   row * LAUNCHER_CELL_H);
    lv_obj_set_size(cell, LAUNCHER_CELL_W, LAUNCHER_CELL_H);
    lv_obj_set_style_transition(cell, launcher_transition(), 0);
    lv_obj_set_style_radius(cell, 16, 0);
    lv_obj_set_style_bg_opa(cell, LV_OPA_TRANSP, 0);
    lv_obj_set_style_border_width(cell, 0, 0);
    lv_obj_clear_flag(cell, LV_OBJ_FLAG_SCROLLABLE);
    s_launcher_cells[idx] = cell;

    // 图标统一用位图（阿里图标库 → LVGL RGB565A8，56x56）
    static const lv_img_dsc_t *const s_cell_icons[LAUNCHER_COUNT] = {
        &launcher_ai_icon,       // AI 聊天
        &launcher_games_icon,    // 游戏
        &launcher_store_icon,    // 应用商店
        &launcher_ebook_icon,    // 电子书
        &launcher_friend_icon,   // 好友
        &launcher_settings_icon, // 设置
        &launcher_weather_icon,  // 天气
    };
    lv_obj_t *icon = lv_image_create(cell);
    lv_image_set_src(icon, s_cell_icons[idx < LAUNCHER_COUNT ? idx : 0]);
    /* 位图内容在 56px 画布内垂直居中（上下各留 ~9px），画布顶到格顶才能让
       「图标 + 文字」整块在 76 高的格子里视觉居中，否则整体沉底 */
    lv_obj_set_pos(icon, (LAUNCHER_CELL_W - 56) / 2, 0);

    lv_obj_t *lbl = lv_label_create(cell);
    lv_obj_set_width(lbl, LAUNCHER_CELL_W);
    /* 文字基线放在 58：图标画布 56 高，原先 52 会让文字压住图标底边，
       看着"图标和名字挤在一起" */
    lv_obj_set_pos(lbl, 0, 58);
    lv_obj_set_style_text_align(lbl, LV_TEXT_ALIGN_CENTER, 0);
    lv_obj_set_style_text_font(lbl, &font_puhui_16_4, 0);
    lv_label_set_text(lbl, title);
    s_launcher_cell_lbl[idx] = lbl;
}

// 轨道横向滑动（翻页）
static void launcher_anim_x_cb(void *obj, int32_t v)
{
    lv_obj_set_x((lv_obj_t *)obj, (lv_coord_t)v);
}

static void launcher_anim_start(lv_obj_t *obj, lv_anim_exec_xcb_t cb,
                                int32_t from, int32_t to, uint32_t ms)
{
    if (obj == NULL || !lv_obj_is_valid(obj)) return;
    lv_anim_delete(obj, cb);
    lv_anim_t a;
    lv_anim_init(&a);
    lv_anim_set_var(&a, obj);
    lv_anim_set_exec_cb(&a, cb);
    lv_anim_set_values(&a, from, to);
    lv_anim_set_duration(&a, ms);
    lv_anim_set_path_cb(&a, lv_anim_path_ease_out);
    lv_anim_start(&a);
}

/* 应用选中态：手机桌面式高亮——选中格垫 card_sel 底色 + accent 描边，
   文字提亮；未选中格透明底、普通文字色。样式变化由 transition 自动渐变。
   prev < 0 表示首次绘制，全部格子落样式；否则只动进/出的两格。 */
static void launcher_apply_selection(int selected, int prev)
{
    const ui_palette_t *pal = ui_theme_palette();
    for (int i = 0; i < LAUNCHER_COUNT; i++) {
        if (prev >= 0 && i != selected && i != prev) continue;
        lv_obj_t *cell = s_launcher_cells[i];
        if (cell == NULL || !lv_obj_is_valid(cell)) continue;
        bool on = (i == selected);
        lv_obj_set_style_bg_color(cell, lv_color_hex(pal->card_sel), 0);
        lv_obj_set_style_bg_opa(cell, on ? LV_OPA_COVER : LV_OPA_TRANSP, 0);
        lv_obj_set_style_border_width(cell, on ? 2 : 0, 0);
        lv_obj_set_style_border_color(cell, lv_color_hex(pal->accent), 0);
        lv_obj_t *lbl = s_launcher_cell_lbl[i];
        if (lbl && lv_obj_is_valid(lbl)) {
            lv_obj_set_style_text_color(
                lbl, lv_color_hex(on ? pal->text_strong : pal->text), 0);
        }
    }
}

/* 翻页：轨道横移到目标页 + 页码圆点着色。animate=false 直接落位（首次绘制）。 */
static void launcher_show_page(int page, bool animate)
{
    if (page == s_launcher_page) return;
    s_launcher_page = page;
    if (s_launcher_track && lv_obj_is_valid(s_launcher_track)) {
        int target = -page * s_screen_width;
        if (animate) {
            launcher_anim_start(s_launcher_track, launcher_anim_x_cb,
                                lv_obj_get_x(s_launcher_track), target, 220);
        } else {
            lv_obj_set_x(s_launcher_track, target);
        }
    }
    const ui_palette_t *pal = ui_theme_palette();
    for (int i = 0; i < s_launcher_dots_n; i++) {
        lv_obj_t *d = s_launcher_dots[i];
        if (d && lv_obj_is_valid(d)) {
            lv_obj_set_style_bg_color(
                d, lv_color_hex(i == page ? pal->accent : pal->track), 0);
        }
    }
}

/* 画 WiFi 图标：底部圆点 + 三圈弧线（强度 0~3），颜色随主题。
   弧线用 lv_line 折线画，无画布底色，可直接叠在壁纸/任意底色上。 */
#define WIFI_CX   14
#define WIFI_CY   17
#define WIFI_ARC_POINTS  64   /* 单条弧最多 51 点（100°/2° + 1），留余量 */

static lv_point_precise_t s_wifi_pts[3][WIFI_ARC_POINTS];

static void launcher_build_wifi(lv_obj_t *parent, int ox, int oy)
{
    /* 半径 / 半张角（与原 canvas 版一致：60° / 90° / 100°） */
    static const struct { int radius; int half; } arcs[3] = {
        {6, 30}, {10, 45}, {14, 50},
    };
    const ui_palette_t *pal = ui_theme_palette();
    for (int i = 0; i < 3; i++) {
        int n = 0;
        for (int a = 270 - arcs[i].half; a <= 270 + arcs[i].half; a += 2) {
            float rad = a * 3.14159f / 180.0f;
            s_wifi_pts[i][n].x = ox + WIFI_CX + arcs[i].radius * cosf(rad);
            s_wifi_pts[i][n].y = oy + WIFI_CY + arcs[i].radius * sinf(rad);
            n++;
        }
        lv_obj_t *ln = lv_line_create(parent);
        lv_obj_remove_style_all(ln);
        lv_line_set_points(ln, s_wifi_pts[i], n);
        lv_obj_set_pos(ln, 0, 0);
        lv_obj_set_style_line_width(ln, 2, 0);
        lv_obj_set_style_line_rounded(ln, true, 0);
        lv_obj_set_style_line_color(ln, lv_color_hex(pal->dim), 0);
        lv_obj_remove_flag(ln, LV_OBJ_FLAG_CLICKABLE);
        s_launcher_wifi_arcs[i] = ln;
    }
    s_launcher_wifi_dot = launcher_rect(parent, ox + WIFI_CX - 2, oy + WIFI_CY - 2,
                                        4, 4, pal->dim, 2);
}

static void launcher_draw_wifi(int strength)
{
    const ui_palette_t *pal = ui_theme_palette();
    lv_color_t active = lv_color_hex(pal->accent);
    lv_color_t grey = lv_color_hex(pal->dim);

    if (s_launcher_wifi_dot && lv_obj_is_valid(s_launcher_wifi_dot)) {
        lv_obj_set_style_bg_color(s_launcher_wifi_dot,
                                  strength > 0 ? active : grey, 0);
    }
    for (int i = 0; i < 3; i++) {
        lv_obj_t *ln = s_launcher_wifi_arcs[i];
        if (ln == NULL || !lv_obj_is_valid(ln)) continue;
        /* 强度 1/2/3 点亮内/中/外圈。这里用 >=：原来写 > 导致满格时最外圈永远灰 */
        lv_obj_set_style_line_color(ln, strength >= i + 1 ? active : grey, 0);
    }
}

/* 顶部状态：WiFi 信号 + 电池电量（主界面常驻显示） */
static void launcher_update_status(void)
{
    bool online = wifi_is_connected();
    int rssi = wifi_get_rssi();
    int strength = 0;
    if (online) {
        if (rssi >= -60) strength = 3;
        else if (rssi >= -72) strength = 2;
        else strength = 1;
    }
    if (strength != s_launcher_wifi_strength) {
        launcher_draw_wifi(strength);
        s_launcher_wifi_strength = strength;
    }

    /* 离线标识：仅在"自动重连已停止"时出现，避免普通断网闪提示 */
    bool offline = websocket_is_offline();
    if (offline != s_launcher_offline_shown &&
        s_launcher_offline && lv_obj_is_valid(s_launcher_offline)) {
        if (offline) {
            lv_obj_remove_flag(s_launcher_offline, LV_OBJ_FLAG_HIDDEN);
        } else {
            lv_obj_add_flag(s_launcher_offline, LV_OBJ_FLAG_HIDDEN);
        }
        s_launcher_offline_shown = offline;
    }

    /* 服务连接状态灯：绿 = 后端已连接，红 = 未连接 */
    bool srv_on = websocket_is_connected();
    int srv_state = srv_on ? 1 : 0;
    const ui_palette_t *pal = ui_theme_palette();
    if (srv_state != s_launcher_srv_state &&
        s_launcher_srv_dot && lv_obj_is_valid(s_launcher_srv_dot)) {
        lv_obj_set_style_bg_color(s_launcher_srv_dot,
                                  lv_color_hex(srv_on ? pal->success : pal->danger), 0);
        s_launcher_srv_state = srv_state;
    }

    /* 只有电量或充电状态变化才更新：无条件 set_width/set_text 会让 LVGL 每 500ms
       多做一次局部重绘（菜单切换卡顿的来源之一） */
    static int s_bat_pct_last = -2;
    int pct = battery_get_percent();
    int chg = battery_is_charging() ? 1 : 0;
    if (s_bat_pct_last == pct && s_launcher_chg_state == chg) return;
    s_bat_pct_last = pct;
    s_launcher_chg_state = chg;
    if (s_launcher_bat_fill && lv_obj_is_valid(s_launcher_bat_fill) && pct >= 0) {
        int w = 18 * pct / 100;
        if (w < 1 && pct > 0) w = 1;
        lv_obj_set_width(s_launcher_bat_fill, w);
        // 充电中统一黄色（与 AI 界面一致），放电按电量红/主题强调色
        lv_obj_set_style_bg_color(s_launcher_bat_fill,
                                  lv_color_hex(chg ? pal->warn
                                                   : (pct <= 20 ? pal->danger
                                                                : pal->accent)), 0);
    }
    if (s_launcher_bat_body && lv_obj_is_valid(s_launcher_bat_body)) {
        lv_obj_set_style_border_color(s_launcher_bat_body,
                                      lv_color_hex(chg ? pal->warn : pal->dim), 0);
    }
    if (s_launcher_bat_label && lv_obj_is_valid(s_launcher_bat_label)) {
        lv_obj_set_style_text_color(s_launcher_bat_label,
                                    lv_color_hex(chg ? pal->warn : pal->text), 0);
        if (pct < 0) {
            lv_label_set_text(s_launcher_bat_label, "--");
        } else {
            char buf[12];
            snprintf(buf, sizeof(buf), "%d%%", pct);
            lv_label_set_text(s_launcher_bat_label, buf);
        }
    }
}

/* 未接来电弹窗置顶（假定调用方已持有 LVGL 锁；定义见文件后部） */
static void missed_panel_raise_unlocked(void);

extern "C" void eeui_port_show_launcher(int selected)
{
    if (!eeui_port_lvgl_lock(300)) return;
    const ui_palette_t *pal = ui_theme_palette();

    if (s_launcher == NULL || !lv_obj_is_valid(s_launcher)) {
        s_launcher = lv_obj_create(lv_scr_act());
        lv_obj_remove_style_all(s_launcher);
        lv_obj_set_pos(s_launcher, 0, 0);
        lv_obj_set_size(s_launcher, LV_PCT(100), LV_PCT(100));
        /* 菜单背景 = 当前壁纸（"跟随主题"时等于主题 bg） */
        ui_wallpaper_apply(s_launcher);
        lv_obj_set_style_radius(s_launcher, 0, 0);
        lv_obj_clear_flag(s_launcher, LV_OBJ_FLAG_SCROLLABLE);

        /* 图标网格轨道：每页 240 宽整页排开，翻页时整条轨道横移。
           高度只包住网格带（LAUNCHER_GRID_H），滑动时不连带状态区重绘。 */
        s_launcher_track = lv_obj_create(s_launcher);
        lv_obj_remove_style_all(s_launcher_track);
        lv_obj_set_pos(s_launcher_track, 0, launcher_grid_y());
        lv_obj_set_size(s_launcher_track, s_screen_width * LAUNCHER_PAGES, LAUNCHER_GRID_H);
        lv_obj_set_style_bg_opa(s_launcher_track, LV_OPA_TRANSP, 0);
        lv_obj_clear_flag(s_launcher_track, LV_OBJ_FLAG_SCROLLABLE);

        /* 条目必须与 LAUNCHER_COUNT / launcher.c 的 LAUNCHER_CHOICE_* 顺序一一对应，
           少一条就少一格（图标数组按下标取，漏加会出现空图标格） */
        launcher_build_cell(0, "AI 聊天");
        launcher_build_cell(1, "游戏");
        launcher_build_cell(2, "商店");
        launcher_build_cell(3, "电子书");
        launcher_build_cell(4, "好友");
        launcher_build_cell(5, "设置");
        launcher_build_cell(6, "天气");

        /* 页码圆点：居中挂在屏幕上（不随轨道横移）。
           只有一页时不画圆点（画一个点反而像装饰） */
        if (LAUNCHER_PAGES > 1) {
            int total_w = (LAUNCHER_PAGES - 1) * LAUNCHER_DOT_STEP + LAUNCHER_DOT_SIZE;
            int dot_x0 = s_screen_width / 2 - total_w / 2;
            for (int i = 0; i < LAUNCHER_PAGES && i < 8; i++) {
                s_launcher_dots[i] = launcher_rect(s_launcher,
                                                   dot_x0 + i * LAUNCHER_DOT_STEP,
                                                   launcher_dots_y(),
                                                   LAUNCHER_DOT_SIZE, LAUNCHER_DOT_SIZE,
                                                   pal->track, LAUNCHER_DOT_SIZE / 2);
            }
            s_launcher_dots_n = LAUNCHER_PAGES < 8 ? LAUNCHER_PAGES : 8;
        } else {
            s_launcher_dots_n = 0;
        }
        s_launcher_sel = -1;
        s_launcher_page = -1;

        /* 顶部状态：WiFi 信号图标（矢量弧线，透明底）+ 电池图标 + 百分比 */
        launcher_build_wifi(s_launcher, 142, 3);
        s_launcher_wifi_strength = -1;
        lv_obj_t *bat_body = lv_obj_create(s_launcher);
        lv_obj_remove_style_all(bat_body);
        lv_obj_set_pos(bat_body, 178, 9);
        lv_obj_set_size(bat_body, 22, 12);
        lv_obj_set_style_bg_opa(bat_body, LV_OPA_TRANSP, 0);
        lv_obj_set_style_border_width(bat_body, 1, 0);
        lv_obj_set_style_border_color(bat_body, lv_color_hex(pal->dim), 0);
        lv_obj_set_style_radius(bat_body, 3, 0);
        lv_obj_clear_flag(bat_body, LV_OBJ_FLAG_SCROLLABLE);
        s_launcher_bat_body = bat_body;
        launcher_rect(s_launcher, 200, 12, 2, 6, pal->dim, 1);  // 电池正极
        s_launcher_bat_fill = launcher_rect(bat_body, 2, 2, 18, 8, pal->accent, 1);
        s_launcher_bat_label = lv_label_create(s_launcher);
        lv_obj_set_pos(s_launcher_bat_label, 204, 5);
        lv_obj_set_style_text_font(s_launcher_bat_label, &font_puhui_16_4, 0);
        lv_obj_set_style_text_color(s_launcher_bat_label, lv_color_hex(pal->text), 0);
        lv_label_set_text(s_launcher_bat_label, "--");

        /* 服务连接状态灯：绿 = 后端已连接，红 = 未连接（WiFi 图标左侧） */
        s_launcher_srv_dot = lv_obj_create(s_launcher);
        lv_obj_remove_style_all(s_launcher_srv_dot);
        lv_obj_set_pos(s_launcher_srv_dot, 124, 12);
        lv_obj_set_size(s_launcher_srv_dot, 8, 8);
        lv_obj_set_style_radius(s_launcher_srv_dot, 4, 0);
        lv_obj_set_style_bg_opa(s_launcher_srv_dot, LV_OPA_COVER, 0);
        lv_obj_set_style_bg_color(s_launcher_srv_dot, lv_color_hex(pal->danger), 0);
        lv_obj_clear_flag(s_launcher_srv_dot, LV_OBJ_FLAG_SCROLLABLE);
        s_launcher_srv_state = -1;
        s_launcher_chg_state = -1;

        /* 离线标识：连续重连失败后停止自动重连时显示（用户唤醒可主动重连） */
        s_launcher_offline = lv_label_create(s_launcher);
        lv_obj_set_pos(s_launcher_offline, 6, 5);
        lv_obj_set_style_text_font(s_launcher_offline, &font_puhui_16_4, 0);
        lv_obj_set_style_text_color(s_launcher_offline, lv_color_hex(pal->danger), 0);
        lv_label_set_text(s_launcher_offline, "离线");
        lv_obj_add_flag(s_launcher_offline, LV_OBJ_FLAG_HIDDEN);
        s_launcher_offline_shown = false;
    }

    launcher_set_refr_period(LAUNCHER_REFR_FAST_MS);
    if (selected != s_launcher_sel) {
        launcher_show_page(selected / LAUNCHER_CELLS, s_launcher_page >= 0);
        launcher_apply_selection(selected, s_launcher_sel);
        s_launcher_sel = selected;
    }
    launcher_update_status();   /* 每 500ms 刷新 WiFi / 电量（内部已做变化检测） */
    /* 仅当菜单不在最前时才提升 z-order：无条件 move_foreground 会整屏失效，
       每 500ms 一次全屏重绘 + 按键切换时叠加动画重绘 = 卡顿的主要来源 */
    {
        lv_obj_t *scr = lv_scr_act();
        uint32_t n = lv_obj_get_child_count(scr);
        if (n > 0 && lv_obj_get_child(scr, n - 1) != s_launcher) {
            lv_obj_move_foreground(s_launcher);
            ESP_LOGI("eeui_port", "功能菜单被其它 UI 覆盖，已重新置顶");
        }
    }
    /* 菜单抢先置顶时不能压住未接来电弹窗：把弹窗再压回去 */
    if (eeui_port_missed_call_visible()) missed_panel_raise_unlocked();

    eeui_port_lvgl_unlock();
}

extern "C" void eeui_port_hide_launcher(void)
{
    if (!eeui_port_lvgl_lock(300)) return;
    /* 菜单期间的 60fps 只服务滑动动画；关掉菜单立刻恢复 30fps，
       避免 AI 会话里表情动画白白翻倍占用 CPU。 */
    launcher_set_refr_period(LV_DEF_REFR_PERIOD);
    if (s_launcher && lv_obj_is_valid(s_launcher)) {
        lv_obj_del(s_launcher);
    }
    s_launcher = NULL;
    s_launcher_track = NULL;
    for (int i = 0; i < LAUNCHER_COUNT; i++) {
        s_launcher_cells[i] = NULL;
        s_launcher_cell_lbl[i] = NULL;
    }
    for (int i = 0; i < 8; i++) s_launcher_dots[i] = NULL;
    s_launcher_dots_n = 0;
    s_launcher_sel = -1;
    s_launcher_page = -1;
    for (int i = 0; i < 3; i++) s_launcher_wifi_arcs[i] = NULL;
    s_launcher_wifi_dot = NULL;
    s_launcher_wifi_strength = -1;
    s_launcher_bat_fill = NULL;
    s_launcher_bat_label = NULL;
    s_launcher_offline = NULL;
    s_launcher_offline_shown = false;
    s_launcher_srv_dot = NULL;
    s_launcher_srv_state = -1;
    s_launcher_bat_body = NULL;
    s_launcher_chg_state = -1;
    eeui_port_lvgl_unlock();
}

// ==================== 对讲 UI（好友列表 / 来电 / 通话） ====================
static lv_obj_t *s_ic_root = NULL;
static lv_obj_t *s_ic_title = NULL;
static lv_obj_t *s_ic_sub = NULL;
static lv_obj_t *s_ic_rows[8] = {NULL};
/* 列表行内元素：圆形首字头像 + 名字 + 在线状态（与 s_ic_rows[i] 一一对应） */
static lv_obj_t *s_ic_row_av[8] = {NULL};
static lv_obj_t *s_ic_row_av_txt[8] = {NULL};
static lv_obj_t *s_ic_row_name[8] = {NULL};
static lv_obj_t *s_ic_row_state[8] = {NULL};
/* 空列表提示（没有好友时替代行显示） */
static lv_obj_t *s_ic_empty = NULL;
/* 电话风格页：头像圆 + 大名字 + 状态行（列表页时隐藏） */
static lv_obj_t *s_ic_avatar = NULL;
static lv_obj_t *s_ic_avatar_txt = NULL;
static lv_obj_t *s_ic_name = NULL;
static lv_obj_t *s_ic_status = NULL;
static lv_obj_t *s_ic_msg_text = NULL;   // 文字消息编辑页的口述文本区

// 微信风格聊天页对象（挂在对讲根容器 s_ic_root 下）
static lv_obj_t *s_chat_root = NULL;
static lv_obj_t *s_chat_list = NULL;
static lv_obj_t *s_chat_bar = NULL;        // 顶部标题栏
static lv_obj_t *s_chat_bar_title = NULL;  // 标题文字
static lv_obj_t *s_chat_input_box = NULL;  // 底部输入条（圆角胶囊）
static lv_obj_t *s_chat_input_label = NULL;

/* 对讲页取锁重试：锁失败静默丢帧会让"AI 层已隐藏 + 对讲页未创建"
   变成永久白屏（无任何补绘时机），所以失败要打日志并重试几次 */
static bool ic_lock_retry(uint32_t timeout_ms, const char *what)
{
    for (int retry = 0; retry < 3; retry++) {
        if (eeui_port_lvgl_lock(timeout_ms)) return true;
        ESP_LOGW(TAG, "%s LVGL 锁获取失败（第 %d 次，%lums 超时）",
                 what, retry + 1, (unsigned long)timeout_ms);
        vTaskDelay(pdMS_TO_TICKS(20));
    }
    return false;
}

/* 对讲页是否已创建（供 intercom 任务做首帧丢失自愈） */
extern "C" bool eeui_port_intercom_visible(void)
{
    return s_ic_root != NULL;
}

#define IC_ROW_MAX 8
#define IC_TITLE_Y 26
#define IC_SUB_Y   58
#define IC_ROW_Y0  76
#define IC_ROW_H   25
#define IC_ROW_STEP 27
#define IC_AV_SIZE 21

static void ic_ensure_locked(void)
{
    if (s_ic_root != NULL && lv_obj_is_valid(s_ic_root)) return;
    const ui_palette_t *pal = ui_theme_palette();

    s_ic_root = lv_obj_create(lv_scr_act());
    lv_obj_remove_style_all(s_ic_root);
    lv_obj_set_pos(s_ic_root, 0, 0);
    lv_obj_set_size(s_ic_root, LV_PCT(100), LV_PCT(100));
    lv_obj_set_style_bg_color(s_ic_root, lv_color_hex(pal->bg), 0);
    lv_obj_set_style_bg_opa(s_ic_root, LV_OPA_COVER, 0);
    lv_obj_clear_flag(s_ic_root, LV_OBJ_FLAG_SCROLLABLE);

    s_ic_title = lv_label_create(s_ic_root);
    lv_obj_set_width(s_ic_title, 236);
    lv_obj_set_pos(s_ic_title, 2, IC_TITLE_Y);
    lv_obj_set_style_text_align(s_ic_title, LV_TEXT_ALIGN_CENTER, 0);
    lv_obj_set_style_text_font(s_ic_title, &font_puhui_16_4, 0);
    lv_obj_set_style_text_color(s_ic_title, lv_color_hex(pal->accent), 0);

    s_ic_sub = lv_label_create(s_ic_root);
    lv_obj_set_width(s_ic_sub, 236);
    lv_obj_set_pos(s_ic_sub, 2, IC_SUB_Y);
    lv_obj_set_style_text_align(s_ic_sub, LV_TEXT_ALIGN_CENTER, 0);
    lv_obj_set_style_text_font(s_ic_sub, &font_puhui_16_4, 0);
    lv_obj_set_style_text_color(s_ic_sub, lv_color_hex(pal->text), 0);
    lv_obj_add_flag(s_ic_sub, LV_OBJ_FLAG_HIDDEN);

    for (int i = 0; i < IC_ROW_MAX; i++) {
        /* 行容器：承载头像 + 名字 + 在线状态，选中时描强调色焦点环 */
        lv_obj_t *row = lv_obj_create(s_ic_root);
        lv_obj_remove_style_all(row);
        lv_obj_set_pos(row, 10, IC_ROW_Y0 + i * IC_ROW_STEP);
        lv_obj_set_size(row, 220, IC_ROW_H);
        lv_obj_set_style_radius(row, 8, 0);
        lv_obj_set_style_bg_color(row, lv_color_hex(pal->card_sel), 0);
        lv_obj_set_style_bg_opa(row, LV_OPA_TRANSP, 0);
        lv_obj_set_style_border_width(row, 0, 0);
        lv_obj_set_style_border_color(row, lv_color_hex(pal->accent), 0);
        lv_obj_set_style_pad_all(row, 0, 0);
        lv_obj_clear_flag(row, LV_OBJ_FLAG_SCROLLABLE);
        lv_obj_add_flag(row, LV_OBJ_FLAG_HIDDEN);
        s_ic_rows[i] = row;

        /* 圆形首字头像：未选中用次要色底，字用白色 */
        lv_obj_t *av = lv_obj_create(row);
        lv_obj_remove_style_all(av);
        lv_obj_set_pos(av, 5, (IC_ROW_H - IC_AV_SIZE) / 2);
        lv_obj_set_size(av, IC_AV_SIZE, IC_AV_SIZE);
        lv_obj_set_style_radius(av, LV_RADIUS_CIRCLE, 0);
        lv_obj_set_style_bg_color(av, lv_color_hex(pal->dim), 0);
        lv_obj_set_style_bg_opa(av, LV_OPA_COVER, 0);
        lv_obj_clear_flag(av, LV_OBJ_FLAG_SCROLLABLE);
        s_ic_row_av[i] = av;

        lv_obj_t *avtxt = lv_label_create(av);
        lv_obj_align(avtxt, LV_ALIGN_CENTER, 0, 0);
        lv_obj_set_style_text_font(avtxt, &font_puhui_16_4, 0);
        lv_obj_set_style_text_color(avtxt, lv_color_hex(0xFFFFFF), 0);
        lv_label_set_text(avtxt, "");
        s_ic_row_av_txt[i] = avtxt;

        lv_obj_t *nm = lv_label_create(row);
        lv_obj_set_pos(nm, 33, (IC_ROW_H - 18) / 2);
        lv_obj_set_width(nm, 112);
        lv_obj_set_style_text_font(nm, &font_puhui_16_4, 0);
        lv_obj_set_style_text_color(nm, lv_color_hex(pal->text), 0);
        lv_label_set_long_mode(nm, LV_LABEL_LONG_DOT);
        lv_label_set_text(nm, "");
        s_ic_row_name[i] = nm;

        lv_obj_t *st = lv_label_create(row);
        lv_obj_set_pos(st, 152, (IC_ROW_H - 18) / 2);
        lv_obj_set_width(st, 63);
        lv_obj_set_style_text_align(st, LV_TEXT_ALIGN_RIGHT, 0);
        lv_obj_set_style_text_font(st, &font_puhui_16_4, 0);
        lv_obj_set_style_text_color(st, lv_color_hex(pal->dim), 0);
        lv_label_set_text(st, "");
        s_ic_row_state[i] = st;
    }

    s_ic_empty = lv_label_create(s_ic_root);
    lv_obj_set_width(s_ic_empty, 224);
    lv_obj_set_pos(s_ic_empty, 8, IC_ROW_Y0 + 4);
    lv_obj_set_style_text_font(s_ic_empty, &font_puhui_16_4, 0);
    lv_obj_set_style_text_color(s_ic_empty, lv_color_hex(pal->dim), 0);
    lv_obj_add_flag(s_ic_empty, LV_OBJ_FLAG_HIDDEN);

    /* ---- 电话风格页对象（通话/来电/呼叫时显示，列表页隐藏）---- */
    s_ic_avatar = lv_obj_create(s_ic_root);
    lv_obj_remove_style_all(s_ic_avatar);
    lv_obj_set_size(s_ic_avatar, 88, 88);
    lv_obj_align(s_ic_avatar, LV_ALIGN_TOP_MID, 0, 42);
    lv_obj_set_style_radius(s_ic_avatar, LV_RADIUS_CIRCLE, 0);
    lv_obj_set_style_bg_color(s_ic_avatar, lv_color_hex(pal->dim), 0);
    lv_obj_set_style_bg_opa(s_ic_avatar, LV_OPA_COVER, 0);
    lv_obj_set_style_border_width(s_ic_avatar, 3, 0);
    lv_obj_set_style_border_color(s_ic_avatar, lv_color_hex(pal->accent), 0);
    lv_obj_clear_flag(s_ic_avatar, LV_OBJ_FLAG_SCROLLABLE);
    lv_obj_add_flag(s_ic_avatar, LV_OBJ_FLAG_HIDDEN);

    s_ic_avatar_txt = lv_label_create(s_ic_avatar);
    lv_obj_align(s_ic_avatar_txt, LV_ALIGN_CENTER, 0, 0);
    lv_obj_set_style_text_font(s_ic_avatar_txt, &font_puhui_22_4, 0);
    lv_obj_set_style_text_color(s_ic_avatar_txt, lv_color_hex(0xFFFFFF), 0);
    lv_label_set_text(s_ic_avatar_txt, "");

    s_ic_name = lv_label_create(s_ic_root);
    lv_obj_set_width(s_ic_name, 236);
    lv_obj_align(s_ic_name, LV_ALIGN_TOP_MID, 0, 142);
    lv_obj_set_style_text_align(s_ic_name, LV_TEXT_ALIGN_CENTER, 0);
    lv_obj_set_style_text_font(s_ic_name, &font_puhui_22_4, 0);
    lv_obj_set_style_text_color(s_ic_name, lv_color_hex(pal->text_strong), 0);
    lv_obj_add_flag(s_ic_name, LV_OBJ_FLAG_HIDDEN);

    s_ic_status = lv_label_create(s_ic_root);
    lv_obj_set_width(s_ic_status, 236);
    lv_obj_align(s_ic_status, LV_ALIGN_TOP_MID, 0, 178);
    lv_obj_set_style_text_align(s_ic_status, LV_TEXT_ALIGN_CENTER, 0);
    lv_obj_set_style_text_font(s_ic_status, &font_puhui_16_4, 0);
    lv_obj_set_style_text_color(s_ic_status, lv_color_hex(pal->accent), 0);
    lv_obj_add_flag(s_ic_status, LV_OBJ_FLAG_HIDDEN);

    /* ---- 文字消息编辑页文本区（列表/通话页隐藏）---- */
    s_ic_msg_text = lv_label_create(s_ic_root);
    lv_obj_set_pos(s_ic_msg_text, 12, 62);
    lv_obj_set_size(s_ic_msg_text, 216, 124);
    lv_obj_set_style_text_font(s_ic_msg_text, &font_puhui_16_4, 0);
    lv_obj_set_style_text_color(s_ic_msg_text, lv_color_hex(pal->text), 0);
    lv_label_set_long_mode(s_ic_msg_text, LV_LABEL_LONG_DOT);
    lv_obj_add_flag(s_ic_msg_text, LV_OBJ_FLAG_HIDDEN);
}

/* 名字首字符（UTF-8 安全截取，用于头像圆） */
static void ic_avatar_first_char(const char *name, char *out, size_t out_sz)
{
    if (name == NULL || name[0] == '\0') {
        snprintf(out, out_sz, "?");
        return;
    }
    int cl = 1;
    unsigned char b = (unsigned char)name[0];
    if (b >= 0xF0) cl = 4;
    else if (b >= 0xE0) cl = 3;
    else if (b >= 0xC0) cl = 2;
    if ((size_t)cl >= out_sz) cl = (int)out_sz - 1;
    memcpy(out, name, cl);
    out[cl] = '\0';
}

/* 头像呼吸动画（来电时开启，其他页面关闭） */
static void ic_pulse_cb(void *var, int32_t v)
{
    lv_obj_t *obj = (lv_obj_t *)var;
    if (obj && lv_obj_is_valid(obj)) lv_obj_set_style_opa(obj, (lv_opa_t)v, 0);
}

static void ic_avatar_pulse(bool on)
{
    if (s_ic_avatar == NULL || !lv_obj_is_valid(s_ic_avatar)) return;
    lv_anim_del(s_ic_avatar, NULL);
    if (!on) {
        lv_obj_set_style_opa(s_ic_avatar, LV_OPA_COVER, 0);
        return;
    }
    lv_anim_t a;
    lv_anim_init(&a);
    lv_anim_set_var(&a, s_ic_avatar);
    lv_anim_set_exec_cb(&a, ic_pulse_cb);
    lv_anim_set_values(&a, LV_OPA_COVER, LV_OPA_50);
    lv_anim_set_time(&a, 700);
    lv_anim_set_path_cb(&a, lv_anim_path_ease_in_out);
    lv_anim_set_repeat_count(&a, LV_ANIM_REPEAT_INFINITE);
    lv_anim_start(&a);
}

/* 切换到列表/通知页时隐藏电话风格对象 */
static void ic_hide_call_style(void)
{
    if (s_ic_avatar && lv_obj_is_valid(s_ic_avatar)) {
        lv_anim_del(s_ic_avatar, NULL);
        lv_obj_set_style_opa(s_ic_avatar, LV_OPA_COVER, 0);
        lv_obj_add_flag(s_ic_avatar, LV_OBJ_FLAG_HIDDEN);
    }
    if (s_ic_name && lv_obj_is_valid(s_ic_name))
        lv_obj_add_flag(s_ic_name, LV_OBJ_FLAG_HIDDEN);
    if (s_ic_status && lv_obj_is_valid(s_ic_status))
        lv_obj_add_flag(s_ic_status, LV_OBJ_FLAG_HIDDEN);
    if (s_ic_msg_text && lv_obj_is_valid(s_ic_msg_text))
        lv_obj_add_flag(s_ic_msg_text, LV_OBJ_FLAG_HIDDEN);
}

extern "C" void eeui_port_show_intercom_list(const char *title, const char *const *names,
                                             const bool *online, int count, int selected)
{
    if (!ic_lock_retry(300, "对讲列表渲染")) return;
    ic_ensure_locked();
    if (s_ic_root == NULL) {
        eeui_port_lvgl_unlock();
        return;
    }

    lv_label_set_text(s_ic_title, title ? title : "好友");
    lv_obj_add_flag(s_ic_sub, LV_OBJ_FLAG_HIDDEN);
    ic_hide_call_style();

    if (count > IC_ROW_MAX) count = IC_ROW_MAX;
    if (count <= 0) {
        if (s_ic_empty && lv_obj_is_valid(s_ic_empty)) {
            lv_obj_clear_flag(s_ic_empty, LV_OBJ_FLAG_HIDDEN);
            lv_label_set_text(s_ic_empty, "还没有好友，请在网页后台添加");
        }
        for (int i = 0; i < IC_ROW_MAX; i++) {
            if (s_ic_rows[i] && lv_obj_is_valid(s_ic_rows[i]))
                lv_obj_add_flag(s_ic_rows[i], LV_OBJ_FLAG_HIDDEN);
        }
    } else {
        if (selected < 0) selected = 0;
        if (selected >= count) selected = count - 1;
        if (s_ic_empty && lv_obj_is_valid(s_ic_empty))
            lv_obj_add_flag(s_ic_empty, LV_OBJ_FLAG_HIDDEN);
        for (int i = 0; i < IC_ROW_MAX; i++) {
            lv_obj_t *row = s_ic_rows[i];
            if (row == NULL || !lv_obj_is_valid(row)) continue;
            if (i >= count) {
                lv_obj_add_flag(row, LV_OBJ_FLAG_HIDDEN);
                continue;
            }
            bool sel = (i == selected);
            bool on = online && online[i];

            /* 首字头像：拿不到名字时用 "?"，MAC 兜底由上层保证 */
            char first[5];
            ic_avatar_first_char(names && names[i] ? names[i] : "", first, sizeof(first));
            const ui_palette_t *pal = ui_theme_palette();
            if (s_ic_row_av_txt[i] && lv_obj_is_valid(s_ic_row_av_txt[i]))
                lv_label_set_text(s_ic_row_av_txt[i], first);

            if (s_ic_row_av[i] && lv_obj_is_valid(s_ic_row_av[i])) {
                lv_obj_set_style_bg_color(s_ic_row_av[i],
                                          lv_color_hex(sel ? pal->accent : pal->dim), 0);
            }
            if (s_ic_row_name[i] && lv_obj_is_valid(s_ic_row_name[i])) {
                lv_label_set_text(s_ic_row_name[i],
                                  names && names[i] ? names[i] : "设备");
                lv_obj_set_style_text_color(
                    s_ic_row_name[i],
                    lv_color_hex(sel ? pal->text_strong
                                     : (on ? pal->text : pal->dim)), 0);
            }
            if (s_ic_row_state[i] && lv_obj_is_valid(s_ic_row_state[i])) {
                lv_label_set_text(s_ic_row_state[i], on ? "在线" : "离线");
                lv_obj_set_style_text_color(
                    s_ic_row_state[i],
                    lv_color_hex(on ? pal->success : pal->dim), 0);
            }

            /* 焦点环与行底色跟随选中行，行高变化后依然对齐 */
            lv_obj_set_style_bg_opa(row, sel ? LV_OPA_COVER : LV_OPA_TRANSP, 0);
            lv_obj_set_style_border_width(row, sel ? 1 : 0, 0);
            lv_obj_clear_flag(row, LV_OBJ_FLAG_HIDDEN);
        }
    }

    lv_obj_move_foreground(s_ic_root);
    eeui_port_lvgl_unlock();
}

extern "C" void eeui_port_show_intercom_status(const char *title, const char *subtitle)
{
    if (!ic_lock_retry(300, "对讲状态页渲染")) return;
    ic_ensure_locked();
    if (s_ic_root == NULL) {
        eeui_port_lvgl_unlock();
        return;
    }

    lv_label_set_text(s_ic_title, title ? title : "");
    lv_label_set_text(s_ic_sub, subtitle ? subtitle : "");
    lv_obj_clear_flag(s_ic_sub, LV_OBJ_FLAG_HIDDEN);
    for (int i = 0; i < IC_ROW_MAX; i++) {
        if (s_ic_rows[i] && lv_obj_is_valid(s_ic_rows[i]))
            lv_obj_add_flag(s_ic_rows[i], LV_OBJ_FLAG_HIDDEN);
    }
    if (s_ic_empty && lv_obj_is_valid(s_ic_empty))
        lv_obj_add_flag(s_ic_empty, LV_OBJ_FLAG_HIDDEN);
    ic_hide_call_style();
    if (s_ic_msg_text && lv_obj_is_valid(s_ic_msg_text))
        lv_obj_add_flag(s_ic_msg_text, LV_OBJ_FLAG_HIDDEN);
    lv_obj_move_foreground(s_ic_root);
    eeui_port_lvgl_unlock();
}

extern "C" void eeui_port_show_intercom_menu(const char *const *items, int count, int selected)
{
    if (!ic_lock_retry(300, "对讲菜单渲染")) return;
    ic_ensure_locked();
    if (s_ic_root == NULL) {
        eeui_port_lvgl_unlock();
        return;
    }

    lv_label_set_text(s_ic_title, "选择操作");
    lv_obj_add_flag(s_ic_sub, LV_OBJ_FLAG_HIDDEN);
    ic_hide_call_style();
    if (s_ic_msg_text && lv_obj_is_valid(s_ic_msg_text))
        lv_obj_add_flag(s_ic_msg_text, LV_OBJ_FLAG_HIDDEN);

    if (count > IC_ROW_MAX) count = IC_ROW_MAX;
    if (selected < 0) selected = 0;
    if (selected >= count) selected = count - 1;
    for (int i = 0; i < IC_ROW_MAX; i++) {
        lv_obj_t *row = s_ic_rows[i];
        if (row == NULL || !lv_obj_is_valid(row)) continue;
        if (i >= count) {
            lv_obj_add_flag(row, LV_OBJ_FLAG_HIDDEN);
            continue;
        }
        bool sel = (i == selected);
        char first[5];
        ic_avatar_first_char(items && items[i] ? items[i] : "", first, sizeof(first));
        const ui_palette_t *pal = ui_theme_palette();
        if (s_ic_row_av_txt[i] && lv_obj_is_valid(s_ic_row_av_txt[i]))
            lv_label_set_text(s_ic_row_av_txt[i], first);
        if (s_ic_row_av[i] && lv_obj_is_valid(s_ic_row_av[i])) {
            lv_obj_set_style_bg_color(s_ic_row_av[i],
                                      lv_color_hex(sel ? pal->accent : pal->dim), 0);
        }
        if (s_ic_row_name[i] && lv_obj_is_valid(s_ic_row_name[i])) {
            lv_label_set_text(s_ic_row_name[i], items && items[i] ? items[i] : "");
            lv_obj_set_style_text_color(s_ic_row_name[i],
                                        lv_color_hex(sel ? pal->text_strong
                                                          : pal->text), 0);
        }
        /* 菜单项不显示在线状态列 */
        if (s_ic_row_state[i] && lv_obj_is_valid(s_ic_row_state[i]))
            lv_label_set_text(s_ic_row_state[i], "");
        lv_obj_set_style_bg_opa(row, sel ? LV_OPA_COVER : LV_OPA_TRANSP, 0);
        lv_obj_set_style_border_width(row, sel ? 1 : 0, 0);
        lv_obj_clear_flag(row, LV_OBJ_FLAG_HIDDEN);
    }
    lv_obj_move_foreground(s_ic_root);
    eeui_port_lvgl_unlock();
}

extern "C" void eeui_port_show_intercom_msg(const char *title, const char *text, const char *hint)
{
    if (!ic_lock_retry(300, "消息页渲染")) return;
    ic_ensure_locked();
    if (s_ic_root == NULL) {
        eeui_port_lvgl_unlock();
        return;
    }

    lv_label_set_text(s_ic_title, title ? title : "发消息");
    lv_obj_add_flag(s_ic_sub, LV_OBJ_FLAG_HIDDEN);
    ic_hide_call_style();
    for (int i = 0; i < IC_ROW_MAX; i++) {
        if (s_ic_rows[i] && lv_obj_is_valid(s_ic_rows[i]))
            lv_obj_add_flag(s_ic_rows[i], LV_OBJ_FLAG_HIDDEN);
    }
    if (s_ic_empty && lv_obj_is_valid(s_ic_empty))
        lv_obj_add_flag(s_ic_empty, LV_OBJ_FLAG_HIDDEN);

    if (s_ic_msg_text && lv_obj_is_valid(s_ic_msg_text)) {
        lv_label_set_text(s_ic_msg_text,
                          (text && text[0]) ? text : "（还没说话）");
        lv_obj_clear_flag(s_ic_msg_text, LV_OBJ_FLAG_HIDDEN);
    }
    lv_obj_move_foreground(s_ic_root);
    eeui_port_lvgl_unlock();
}

extern "C" void eeui_port_show_intercom_call(const char *status, const char *name,
                                             const char *hint, bool pulse)
{
    if (!ic_lock_retry(300, "对讲电话页渲染")) return;
    ic_ensure_locked();
    if (s_ic_root == NULL || s_ic_avatar == NULL || !lv_obj_is_valid(s_ic_avatar)) {
        eeui_port_lvgl_unlock();
        return;
    }

    /* 列表/通知对象全部隐藏 */
    lv_obj_add_flag(s_ic_title, LV_OBJ_FLAG_HIDDEN);
    lv_obj_add_flag(s_ic_sub, LV_OBJ_FLAG_HIDDEN);
    for (int i = 0; i < IC_ROW_MAX; i++) {
        if (s_ic_rows[i] && lv_obj_is_valid(s_ic_rows[i]))
            lv_obj_add_flag(s_ic_rows[i], LV_OBJ_FLAG_HIDDEN);
    }
    if (s_ic_empty && lv_obj_is_valid(s_ic_empty))
        lv_obj_add_flag(s_ic_empty, LV_OBJ_FLAG_HIDDEN);

    /* 头像圆 + 名字首字 */
    char first[5];
    ic_avatar_first_char(name, first, sizeof(first));
    lv_label_set_text(s_ic_avatar_txt, first);
    lv_obj_clear_flag(s_ic_avatar, LV_OBJ_FLAG_HIDDEN);
    ic_avatar_pulse(pulse);

    /* 大名字 */
    lv_label_set_text(s_ic_name, (name && name[0]) ? name : "好友");
    lv_obj_clear_flag(s_ic_name, LV_OBJ_FLAG_HIDDEN);

    /* 状态行（来电=成功色，其余强调色） */
    lv_label_set_text(s_ic_status, status ? status : "");
    lv_obj_set_style_text_color(s_ic_status,
                                lv_color_hex(pulse ? ui_theme_palette()->success
                                                    : ui_theme_palette()->accent), 0);
    lv_obj_clear_flag(s_ic_status, LV_OBJ_FLAG_HIDDEN);

    lv_obj_move_foreground(s_ic_root);
    eeui_port_lvgl_unlock();
}

/* 对讲页周期性置顶：来电/通话期间后台表情、状态文字会把对象提到前台，
   弹窗会被盖住。这里只做最轻量的 z-order 修正。 */
extern "C" void eeui_port_raise_intercom(void)
{
    if (s_ic_root == NULL) return;
    if (!ic_lock_retry(100, "对讲页置顶")) return;
    if (s_ic_root && lv_obj_is_valid(s_ic_root)) {
        lv_obj_t *scr = lv_scr_act();
        uint32_t n = lv_obj_get_child_count(scr);
        if (n > 0 && lv_obj_get_child(scr, n - 1) != s_ic_root) {
            lv_obj_move_foreground(s_ic_root);
            ESP_LOGI("eeui_port", "对讲页被其它 UI 覆盖，已重新置顶");
        }
    }
    eeui_port_lvgl_unlock();
}

extern "C" void eeui_port_hide_intercom(void){
    if (!ic_lock_retry(300, "对讲页隐藏")) return;
    if (s_ic_root && lv_obj_is_valid(s_ic_root)) {
        lv_obj_del(s_ic_root);
    }
    s_ic_root = NULL;
    s_ic_title = NULL;
    s_ic_sub = NULL;
    for (int i = 0; i < IC_ROW_MAX; i++) s_ic_rows[i] = NULL;
    for (int i = 0; i < IC_ROW_MAX; i++) {
        s_ic_row_av[i] = NULL;
        s_ic_row_av_txt[i] = NULL;
        s_ic_row_name[i] = NULL;
        s_ic_row_state[i] = NULL;
    }
    s_ic_empty = NULL;
    s_ic_avatar = NULL;
    s_ic_avatar_txt = NULL;
    s_ic_name = NULL;
    s_ic_status = NULL;
    s_ic_msg_text = NULL;
    /* 聊天页是 s_ic_root 的子对象，随父对象一起删掉了，指针必须同步清空 */
    s_chat_root = NULL;
    s_chat_list = NULL;
    s_chat_bar = NULL;
    s_chat_bar_title = NULL;
    s_chat_input_box = NULL;
    s_chat_input_label = NULL;
    eeui_port_lvgl_unlock();
}

// ==================== 未接来电全局弹窗 ====================
// 覆盖在当前界面之上（AI 聊天 / 菜单 / 游戏 / 电子书 / 设置都适用），
// 关闭时只销毁自己，不改变底层界面。视觉沿用对讲的深色 + 薄荷色语言，
// 但主体用红色感叹号强调“未接”。
static lv_obj_t *s_missed_root = NULL;
static lv_obj_t *s_missed_title = NULL;
static lv_obj_t *s_missed_name = NULL;
static volatile bool s_missed_visible = false;

extern "C" bool eeui_port_missed_call_visible(void)
{
    return s_missed_visible;
}

static void missed_panel_raise_unlocked(void)
{
    if (s_missed_root && lv_obj_is_valid(s_missed_root)) {
        lv_obj_move_foreground(s_missed_root);
    }
}

extern "C" void eeui_port_show_missed_call(const char *name, int count)
{
    /* OTA 升级页优先级最高：升级期间不叠未接弹窗，避免两个全屏层抢屏 */
    if (s_ota_visible) return;
    s_missed_hide_pending = false;   /* 重新显示：取消尚未执行的补删 */
    if (!ic_lock_retry(300, "未接来电弹窗渲染")) return;

    /* 已存在则只更新内容（同一个人重复未接合并成一条，不叠窗口） */
    if (s_missed_root != NULL && lv_obj_is_valid(s_missed_root)) {
        if (s_missed_title && lv_obj_is_valid(s_missed_title)) {
            char t[32];
            if (count > 1) snprintf(t, sizeof(t), "未接电话 ×%d", count);
            else snprintf(t, sizeof(t), "未接电话");
            lv_label_set_text(s_missed_title, t);
        }
        if (s_missed_name && lv_obj_is_valid(s_missed_name)) {
            lv_label_set_text(s_missed_name, (name && name[0]) ? name : "未知来电");
        }
        lv_obj_move_foreground(s_missed_root);
    } else {
        s_missed_root = lv_obj_create(lv_scr_act());
        lv_obj_remove_style_all(s_missed_root);
        lv_obj_set_pos(s_missed_root, 0, 0);
        lv_obj_set_size(s_missed_root, LV_PCT(100), LV_PCT(100));
        lv_obj_set_style_bg_color(s_missed_root, lv_color_hex(0x0B1118), 0);
        lv_obj_set_style_bg_opa(s_missed_root, LV_OPA_70, 0);
        lv_obj_clear_flag(s_missed_root, LV_OBJ_FLAG_SCROLLABLE);

        /* 卡片：与设置页/对讲页同一套深色卡片风格 */
        lv_obj_t *card = lv_obj_create(s_missed_root);
        lv_obj_remove_style_all(card);
        lv_obj_set_pos(card, 18, 46);
        lv_obj_set_size(card, 204, 148);
        lv_obj_set_style_radius(card, 14, 0);
        lv_obj_set_style_bg_color(card, lv_color_hex(0x1B242C), 0);
        lv_obj_set_style_bg_opa(card, LV_OPA_COVER, 0);
        lv_obj_set_style_border_width(card, 2, 0);
        lv_obj_set_style_border_color(card, lv_color_hex(0xE5484D), 0);
        lv_obj_clear_flag(card, LV_OBJ_FLAG_SCROLLABLE);

        /* 红色感叹号圆 */
        lv_obj_t *badge = lv_obj_create(card);
        lv_obj_remove_style_all(badge);
        lv_obj_set_pos(badge, 74, 12);
        lv_obj_set_size(badge, 56, 56);
        lv_obj_set_style_radius(badge, LV_RADIUS_CIRCLE, 0);
        lv_obj_set_style_bg_color(badge, lv_color_hex(0xE5484D), 0);
        lv_obj_set_style_bg_opa(badge, LV_OPA_COVER, 0);
        lv_obj_clear_flag(badge, LV_OBJ_FLAG_SCROLLABLE);

        lv_obj_t *mark = lv_label_create(badge);
        lv_obj_align(mark, LV_ALIGN_CENTER, 0, 1);
        lv_label_set_text(mark, "!");
        lv_obj_set_style_text_font(mark, &font_puhui_22_4, 0);
        lv_obj_set_style_text_color(mark, lv_color_hex(0xFFFFFF), 0);

        s_missed_title = lv_label_create(card);
        lv_obj_set_width(s_missed_title, 180);
        lv_obj_set_pos(s_missed_title, 12, 76);
        lv_obj_set_style_text_align(s_missed_title, LV_TEXT_ALIGN_CENTER, 0);
        lv_obj_set_style_text_font(s_missed_title, &font_puhui_16_4, 0);
        lv_obj_set_style_text_color(s_missed_title, lv_color_hex(0xFF7B7D), 0);

        s_missed_name = lv_label_create(card);
        lv_obj_set_width(s_missed_name, 180);
        lv_obj_set_pos(s_missed_name, 12, 100);
        lv_obj_set_style_text_align(s_missed_name, LV_TEXT_ALIGN_CENTER, 0);
        lv_obj_set_style_text_font(s_missed_name, &font_puhui_22_4, 0);
        lv_obj_set_style_text_color(s_missed_name, lv_color_hex(0xFFFFFF), 0);

        char t[32];
        if (count > 1) snprintf(t, sizeof(t), "未接电话 ×%d", count);
        else snprintf(t, sizeof(t), "未接电话");
        lv_label_set_text(s_missed_title, t);
        lv_label_set_text(s_missed_name, (name && name[0]) ? name : "未知来电");

        /* 入场淡入，与来电弹窗的呼吸感保持同一节奏 */
        lv_obj_set_style_opa(s_missed_root, LV_OPA_TRANSP, 0);
        lv_anim_t a;
        lv_anim_init(&a);
        lv_anim_set_var(&a, s_missed_root);
        lv_anim_set_exec_cb(&a, [](void *var, int32_t v) {
            if (var && lv_obj_is_valid((lv_obj_t *)var))
                lv_obj_set_style_opa((lv_obj_t *)var, (lv_opa_t)v, 0);
        });
        lv_anim_set_values(&a, LV_OPA_TRANSP, LV_OPA_COVER);
        lv_anim_set_time(&a, 160);
        lv_anim_start(&a);

        lv_obj_move_foreground(s_missed_root);
    }
    s_missed_visible = true;
    eeui_port_lvgl_unlock();
}

/* 调用方必须已持有 LVGL 锁 */
static void missed_hide_unlocked(void)
{
    if (s_missed_root && lv_obj_is_valid(s_missed_root)) {
        lv_anim_del(s_missed_root, NULL);
        lv_obj_del(s_missed_root);
    }
    s_missed_root = NULL;
    s_missed_title = NULL;
    s_missed_name = NULL;
    s_missed_visible = false;
    s_missed_hide_pending = false;
}

extern "C" void eeui_port_hide_missed_call(void)
{
    /* 先清可见标志：该标志参与 keys_boot_owned_by_ui()，若取锁失败还留着
       true，BOOT 会被永久判给 UI 而完全没有反应（只能重启）。 */
    s_missed_visible = false;
    if (s_missed_root == NULL) {
        s_missed_hide_pending = false;
        return;
    }
    if (!ic_lock_retry(300, "未接来电弹窗隐藏")) {
        s_missed_hide_pending = true;   // 由 LVGL 任务持锁时补删对象
        return;
    }
    missed_hide_unlocked();
    eeui_port_lvgl_unlock();
}

extern "C" void eeui_port_raise_missed_call(void)
{
    if (s_ota_visible) return;   /* 升级页在时不让未接弹窗压上来 */
    if (s_missed_root == NULL || !s_missed_visible) return;
    if (!ic_lock_retry(100, "未接来电弹窗置顶")) return;
    if (s_missed_root && lv_obj_is_valid(s_missed_root)) {
        lv_obj_t *scr = lv_scr_act();
        uint32_t n = lv_obj_get_child_count(scr);
        if (n > 0 && lv_obj_get_child(scr, n - 1) != s_missed_root) {
            lv_obj_move_foreground(s_missed_root);
        }
    }
    eeui_port_lvgl_unlock();
}

// ==================== 好友文字消息全局弹窗 ====================
// 与未接弹窗同一套机制：覆盖当前界面、任意键关闭、超时自动消失、
// 同一人短时间重复消息合并（只更新内容不叠窗口）。视觉用薄荷色"消息"主题。
static lv_obj_t *s_msgpopup_root = NULL;
static lv_obj_t *s_msgpopup_name = NULL;
static lv_obj_t *s_msgpopup_text = NULL;
static volatile bool s_msgpopup_visible = false;

extern "C" bool eeui_port_msg_popup_visible(void)
{
    return s_msgpopup_visible;
}

extern "C" void eeui_port_raise_msg_popup(void)
{
    if (s_ota_visible) return;
    if (s_msgpopup_root == NULL || !s_msgpopup_visible) return;
    if (!ic_lock_retry(100, "消息弹窗置顶")) return;
    if (s_msgpopup_root && lv_obj_is_valid(s_msgpopup_root)) {
        lv_obj_t *scr = lv_scr_act();
        uint32_t n = lv_obj_get_child_count(scr);
        if (n > 0 && lv_obj_get_child(scr, n - 1) != s_msgpopup_root) {
            lv_obj_move_foreground(s_msgpopup_root);
        }
    }
    eeui_port_lvgl_unlock();
}

extern "C" void eeui_port_show_msg_popup(const char *name, const char *text)
{
    /* OTA 升级页优先级最高；未接弹窗在场时先撤掉，避免两个全屏层叠置 */
    if (s_ota_visible) return;
    s_msgpopup_hide_pending = false;  /* 重新显示：取消尚未执行的补删 */
    if (s_missed_visible) eeui_port_hide_missed_call();
    if (!ic_lock_retry(300, "消息弹窗渲染")) return;

    if (s_msgpopup_root != NULL && lv_obj_is_valid(s_msgpopup_root)) {
        lv_obj_move_foreground(s_msgpopup_root);
    } else {
        s_msgpopup_root = lv_obj_create(lv_scr_act());
        lv_obj_remove_style_all(s_msgpopup_root);
        lv_obj_set_pos(s_msgpopup_root, 0, 0);
        lv_obj_set_size(s_msgpopup_root, LV_PCT(100), LV_PCT(100));
        lv_obj_set_style_bg_color(s_msgpopup_root, lv_color_hex(0x0B1118), 0);
        lv_obj_set_style_bg_opa(s_msgpopup_root, LV_OPA_70, 0);
        lv_obj_clear_flag(s_msgpopup_root, LV_OBJ_FLAG_SCROLLABLE);

        lv_obj_t *card = lv_obj_create(s_msgpopup_root);
        lv_obj_remove_style_all(card);
        lv_obj_set_pos(card, 18, 40);
        lv_obj_set_size(card, 204, 160);
        lv_obj_set_style_radius(card, 14, 0);
        lv_obj_set_style_bg_color(card, lv_color_hex(0x1B242C), 0);
        lv_obj_set_style_bg_opa(card, LV_OPA_COVER, 0);
        lv_obj_set_style_border_width(card, 2, 0);
        lv_obj_set_style_border_color(card, lv_color_hex(0x4ECDC4), 0);
        lv_obj_clear_flag(card, LV_OBJ_FLAG_SCROLLABLE);

        /* 标题 = 发送者名字（不显示「收到消息」这类消息类型占位） */
        s_msgpopup_name = lv_label_create(card);
        lv_obj_set_width(s_msgpopup_name, 180);
        lv_obj_set_pos(s_msgpopup_name, 12, 16);
        lv_obj_set_style_text_align(s_msgpopup_name, LV_TEXT_ALIGN_CENTER, 0);
        lv_obj_set_style_text_font(s_msgpopup_name, &font_puhui_22_4, 0);
        lv_obj_set_style_text_color(s_msgpopup_name, lv_color_hex(0xFFFFFF), 0);

        /* 正文 = 消息内容 */
        s_msgpopup_text = lv_label_create(card);
        lv_obj_set_pos(s_msgpopup_text, 12, 50);
        lv_obj_set_size(s_msgpopup_text, 180, 72);
        lv_obj_set_style_text_font(s_msgpopup_text, &font_puhui_16_4, 0);
        lv_obj_set_style_text_color(s_msgpopup_text, lv_color_hex(0xC9D8DE), 0);
        lv_label_set_long_mode(s_msgpopup_text, LV_LABEL_LONG_DOT);
    }
    /* 文本统一在这里写入：首次创建时两个 label 若未赋值会显示 LVGL 默认的 "Text" */
    if (s_msgpopup_name && lv_obj_is_valid(s_msgpopup_name))
        lv_label_set_text(s_msgpopup_name, (name && name[0]) ? name : "好友");
    if (s_msgpopup_text && lv_obj_is_valid(s_msgpopup_text))
        lv_label_set_text(s_msgpopup_text, (text && text[0]) ? text : "");
    lv_obj_move_foreground(s_msgpopup_root);
    s_msgpopup_visible = true;
    eeui_port_lvgl_unlock();
}

/* 调用方必须已持有 LVGL 锁 */
static void msgpopup_hide_unlocked(void)
{
    if (s_msgpopup_root && lv_obj_is_valid(s_msgpopup_root)) {
        lv_obj_del(s_msgpopup_root);
    }
    s_msgpopup_root = NULL;
    s_msgpopup_name = NULL;
    s_msgpopup_text = NULL;
    s_msgpopup_visible = false;
    s_msgpopup_hide_pending = false;
}

extern "C" void eeui_port_hide_msg_popup(void)
{
    /* 同未接弹窗：先清标志，避免取锁失败导致 keys_boot_owned_by_ui() 永久为真 */
    s_msgpopup_visible = false;
    if (s_msgpopup_root == NULL) {
        s_msgpopup_hide_pending = false;
        return;
    }
    if (!ic_lock_retry(300, "消息弹窗隐藏")) {
        s_msgpopup_hide_pending = true;
        return;
    }
    msgpopup_hide_unlocked();
    eeui_port_lvgl_unlock();
}

/* LVGL 任务持锁时补执行"取锁失败被搁置的删除动作" */
static void ui_pending_poll_locked(void)
{
    if (s_missed_hide_pending) missed_hide_unlocked();
    if (s_msgpopup_hide_pending) msgpopup_hide_unlocked();
}

// ==================== 微信风格聊天页 ====================
// 浅灰底 (#EDEDED) + 自己右侧绿气泡 (#95EC69) + 好友左侧白气泡 + 小头像，
// 与微信观感一致；气泡区是 LVGL flex 纵向滚动容器，自动定位到最新一条。
// 对象指针提前声明：聊天页挂在 s_ic_root 下，eeui_port_hide_intercom() 删父对象后要同步清空。

/* 头像（24px 圆）：微信布局——好友头像在气泡左，自己头像在气泡右。
   头像颜色随主题：自己 = 强调色，好友 = 次要色；气泡配色固定微信绿/白。 */
static void chat_build_avatar(lv_obj_t *row, bool mine)
{
    const ui_palette_t *pal = ui_theme_palette();
    lv_obj_t *av = lv_obj_create(row);
    lv_obj_remove_style_all(av);
    lv_obj_set_size(av, 24, 24);
    lv_obj_set_style_radius(av, LV_RADIUS_CIRCLE, 0);
    lv_obj_set_style_bg_color(av, lv_color_hex(mine ? pal->accent : pal->dim), 0);
    lv_obj_set_style_bg_opa(av, LV_OPA_COVER, 0);
    lv_obj_clear_flag(av, LV_OBJ_FLAG_SCROLLABLE);
}

static void chat_build_bubble(lv_obj_t *parent, const eeui_chat_bubble_t *item)
{
    /* 行：头像 + 气泡；自己的行右对齐（微信布局） */
    lv_obj_t *row = lv_obj_create(parent);
    lv_obj_remove_style_all(row);
    lv_obj_set_size(row, 228, LV_SIZE_CONTENT);
    lv_obj_set_flex_flow(row, LV_FLEX_FLOW_ROW);
    lv_obj_set_flex_align(row,
                          item->mine ? LV_FLEX_ALIGN_END : LV_FLEX_ALIGN_START,
                          LV_FLEX_ALIGN_CENTER, LV_FLEX_ALIGN_CENTER);
    lv_obj_set_style_pad_column(row, 6, 0);

    /* 好友消息：头像在左，先建头像 */
    if (!item->mine) {
        chat_build_avatar(row, false);
    }

    /* 气泡：宽度贴内容、最长 150px 换行；固定 content 尺寸防止被默认样式撑大。
       气泡配色固定微信绿/白，不随主题；白气泡在白底页面上靠浅灰描边分界 */
    lv_obj_t *bubble = lv_obj_create(row);
    lv_obj_remove_style_all(bubble);
    lv_obj_set_size(bubble, LV_SIZE_CONTENT, LV_SIZE_CONTENT);
    lv_obj_set_style_radius(bubble, 8, 0);
    lv_obj_set_style_bg_color(bubble, lv_color_hex(item->mine ? 0x95EC69 : 0xFFFFFF), 0);
    lv_obj_set_style_bg_opa(bubble, LV_OPA_COVER, 0);
    if (!item->mine) {
        lv_obj_set_style_border_width(bubble, 1, 0);
        lv_obj_set_style_border_color(bubble, lv_color_hex(0xD9D9D9), 0);
    }
    lv_obj_set_style_pad_all(bubble, 6, 0);
    lv_obj_clear_flag(bubble, LV_OBJ_FLAG_SCROLLABLE);

    lv_obj_t *lab = lv_label_create(bubble);
    lv_label_set_long_mode(lab, LV_LABEL_LONG_WRAP);
    lv_obj_set_width(lab, LV_SIZE_CONTENT);
    lv_obj_set_style_max_width(lab, 150, 0);
    lv_obj_set_style_text_font(lab, &font_puhui_16_4, 0);
    lv_obj_set_style_text_color(lab, lv_color_hex(item->failed ? 0xB03A2E : 0x1A1A1A), 0);
    if (item->failed) {
        /* 未送达：正文后追加红色标记，气泡保留不丢 */
        static char failed_buf[384];
        snprintf(failed_buf, sizeof(failed_buf), "%s\n（未送达）", item->text ? item->text : "");
        lv_label_set_text(lab, failed_buf);
    } else {
        lv_label_set_text(lab, item->text ? item->text : "");
    }

    /* 自己的消息：头像在右，后建头像 */
    if (item->mine) {
        chat_build_avatar(row, true);
    }
}

extern "C" void eeui_port_show_intercom_chat(const char *title,
                                             const eeui_chat_bubble_t *items,
                                             int count, const char *input_text,
                                             const char *hint, int state)
{
    if (!ic_lock_retry(300, "聊天页渲染")) {
        return;
    }
    if (s_chat_root == NULL || !lv_obj_is_valid(s_chat_root)) {
        /* 关键：聊天页必须挂在对讲根容器内部。
           对讲任务每 500ms 会把 s_ic_root 提到屏幕最前（防表情/状态文字覆盖），
           若聊天页是屏幕级兄弟对象，会被这次置顶永久盖住 → 表现为"白闪后卡死"。 */
        ic_ensure_locked();
        if (s_ic_root == NULL) {
            eeui_port_lvgl_unlock();
            return;
        }
        s_chat_root = lv_obj_create(s_ic_root);
        lv_obj_remove_style_all(s_chat_root);
        lv_obj_set_pos(s_chat_root, 0, 0);
        lv_obj_set_size(s_chat_root, LV_PCT(100), LV_PCT(100));
        /* 页面底色用微信浅灰（#EDEDED）：白顶栏、白气泡、白输入条都靠它拉开层次，
           纯白底会让顶栏和输入条糊在背景里（原来就是这样，几乎看不出边界） */
        lv_obj_set_style_bg_color(s_chat_root, lv_color_hex(0xEDEDED), 0);
        lv_obj_set_style_bg_opa(s_chat_root, LV_OPA_COVER, 0);
        lv_obj_clear_flag(s_chat_root, LV_OBJ_FLAG_SCROLLABLE);

        /* 顶部标题栏：白底 + 加粗深色文字 + 底部投影，压在浅灰页上形成明确的分层 */
        lv_obj_t *bar = lv_obj_create(s_chat_root);
        lv_obj_remove_style_all(bar);
        lv_obj_set_pos(bar, 0, 0);
        lv_obj_set_size(bar, s_screen_width, 30);
        lv_obj_set_style_bg_color(bar, lv_color_hex(0xFFFFFF), 0);
        lv_obj_set_style_bg_opa(bar, LV_OPA_COVER, 0);
        lv_obj_set_style_border_width(bar, 1, 0);
        lv_obj_set_style_border_color(bar, lv_color_hex(0xE2E2E6), 0);
        lv_obj_set_style_border_side(bar, LV_BORDER_SIDE_BOTTOM, 0);
        /* 淡淡一层投影，让顶栏"浮"在页面上，扫一眼就能看到当前在和谁聊 */
        lv_obj_set_style_shadow_width(bar, 8, 0);
        lv_obj_set_style_shadow_opa(bar, LV_OPA_20, 0);
        lv_obj_set_style_shadow_color(bar, lv_color_hex(0x000000), 0);
        lv_obj_set_style_shadow_ofs_y(bar, 2, 0);
        lv_obj_clear_flag(bar, LV_OBJ_FLAG_SCROLLABLE);
        s_chat_bar = bar;
        lv_obj_t *t = lv_label_create(bar);
        lv_obj_set_width(t, s_screen_width);
        lv_obj_set_style_text_align(t, LV_TEXT_ALIGN_CENTER, 0);
        lv_obj_set_style_text_font(t, &font_puhui_16_4, 0);
        lv_obj_set_style_text_color(t, lv_color_hex(0x111111), 0);
        lv_label_set_text(t, title ? title : "聊天");
        lv_obj_align(t, LV_ALIGN_TOP_MID, 0, 7);
        s_chat_bar_title = t;

        /* 气泡滚动区 */
        s_chat_list = lv_obj_create(s_chat_root);
        lv_obj_remove_style_all(s_chat_list);
        lv_obj_set_pos(s_chat_list, 0, 32);
        /* 气泡区吃掉顶栏与输入条之间的全部高度：240x240 时 = 158，240x320 时 = 238 */
        lv_obj_set_size(s_chat_list, s_screen_width, s_screen_height - 32 - 46);
        lv_obj_set_flex_flow(s_chat_list, LV_FLEX_FLOW_COLUMN);
        lv_obj_set_flex_align(s_chat_list, LV_FLEX_ALIGN_START,
                              LV_FLEX_ALIGN_START, LV_FLEX_ALIGN_START);
        lv_obj_set_style_pad_all(s_chat_list, 6, 0);
        lv_obj_set_style_pad_row(s_chat_list, 8, 0);
        lv_obj_add_flag(s_chat_list, LV_OBJ_FLAG_SCROLLABLE);
        lv_obj_set_scroll_dir(s_chat_list, LV_DIR_VER);
        lv_obj_set_scrollbar_mode(s_chat_list, LV_SCROLLBAR_MODE_OFF);

        /* 底部输入条：独立白色胶囊 + 细描边 + 投影，和浅灰页底明确分开。
           状态色（聆听绿 / 发送中灰 / 失败红）在 render 尾部按 state 刷新 */
        lv_obj_t *input = lv_obj_create(s_chat_root);
        lv_obj_remove_style_all(input);
        lv_obj_set_pos(input, 8, s_screen_height - 46);
        lv_obj_set_size(input, s_screen_width - 16, 36);
        lv_obj_set_style_radius(input, 18, 0);
        lv_obj_set_style_bg_color(input, lv_color_hex(0xFFFFFF), 0);
        lv_obj_set_style_bg_opa(input, LV_OPA_COVER, 0);
        lv_obj_set_style_border_width(input, 1, 0);
        lv_obj_set_style_border_color(input, lv_color_hex(0xC9CBD2), 0);
        lv_obj_set_style_shadow_width(input, 10, 0);
        lv_obj_set_style_shadow_opa(input, LV_OPA_20, 0);
        lv_obj_set_style_shadow_color(input, lv_color_hex(0x000000), 0);
        lv_obj_set_style_shadow_ofs_y(input, 2, 0);
        lv_obj_clear_flag(input, LV_OBJ_FLAG_SCROLLABLE);
        s_chat_input_box = input;
        s_chat_input_label = lv_label_create(input);
        lv_obj_set_width(s_chat_input_label, 196);
        lv_label_set_long_mode(s_chat_input_label, LV_LABEL_LONG_DOT);
        lv_obj_set_style_text_font(s_chat_input_label, &font_puhui_16_4, 0);
        lv_obj_set_style_text_color(s_chat_input_label, lv_color_hex(0x9AA0A6), 0);
        lv_obj_align(s_chat_input_label, LV_ALIGN_LEFT_MID, 14, 0);
    }

    /* 重建气泡列表 */
    lv_obj_clean(s_chat_list);
    if (count <= 0) {
        lv_obj_t *empty = lv_label_create(s_chat_list);
        lv_label_set_text(empty, "暂无聊天记录");
        lv_obj_set_style_text_font(empty, &font_puhui_16_4, 0);
        lv_obj_set_style_text_color(
            empty, lv_color_hex(ui_theme_palette()->dim), 0);
    } else {
        int n = count;
        for (int i = 0; i < n; i++) {
            chat_build_bubble(s_chat_list, &items[i]);
        }
    }
    /* 定位到最新一条（底部） */
    lv_obj_update_layout(s_chat_list);
    lv_obj_scroll_to_y(s_chat_list, LV_COORD_MAX, LV_ANIM_OFF);

    /* 标题随在线状态变化（服务端推好友名单后会重渲染），每次刷新 */
    if (s_chat_bar_title && lv_obj_is_valid(s_chat_bar_title)) {
        lv_label_set_text(s_chat_bar_title, title ? title : "聊天");
    }

    /* 输入条：文案 + 状态配色。
       空闲且没有文本时给占位提示——这是唯一能告诉用户"按 BOOT 就能说话"的地方 */
    if (s_chat_input_label && lv_obj_is_valid(s_chat_input_label)) {
        const char *shown = (input_text && input_text[0]) ? input_text : NULL;
        bool placeholder = false;
        uint32_t bg = 0xFFFFFF, border = 0xC9CBD2, fg = 0x1A1A1A;

        switch (state) {
        case EEUI_CHAT_LISTENING:
            bg = 0xF0FBF3; border = 0x07C160; fg = 0x07A552;
            if (!shown) { shown = "聆听中…"; placeholder = true; }
            break;
        case EEUI_CHAT_READY:
            bg = 0xFFFFFF; border = 0x07C160; fg = 0x1A1A1A;
            if (!shown) { shown = "按 BOOT 说话…"; placeholder = true; }
            break;
        case EEUI_CHAT_SENDING:
            bg = 0xF4F5F7; border = 0xE2E3E8; fg = 0x9AA0A6;
            if (!shown) { shown = "发送中…"; placeholder = true; }
            break;
        case EEUI_CHAT_FAILED:
            bg = 0xFFF6F5; border = 0xE74C3C; fg = 0xC0392B;
            if (!shown) { shown = "发送失败，按BOOT重试"; placeholder = true; }
            break;
        default: /* EEUI_CHAT_IDLE */
            if (!shown) { shown = "按 BOOT 说话…"; placeholder = true; }
            break;
        }
        /* 占位提示统一用弱化灰，避免被误认为已输入的内容 */
        if (placeholder) fg = (state == EEUI_CHAT_FAILED) ? 0xC0392B
                                 : (state == EEUI_CHAT_LISTENING) ? 0x07A552
                                                                  : 0x9AA0A6;
        lv_label_set_text(s_chat_input_label, shown);
        lv_obj_set_style_text_color(s_chat_input_label, lv_color_hex(fg), 0);

        if (s_chat_input_box && lv_obj_is_valid(s_chat_input_box)) {
            lv_obj_set_style_bg_color(s_chat_input_box, lv_color_hex(bg), 0);
            lv_obj_set_style_border_color(s_chat_input_box, lv_color_hex(border), 0);
            lv_obj_set_style_border_width(s_chat_input_box, 1, 0);
        }
    }
    (void)hint;   /* 操作说明不再常驻显示：占位提示已承担引导作用 */
    lv_obj_move_foreground(s_chat_root);
    eeui_port_lvgl_unlock();
}

extern "C" void eeui_port_hide_intercom_chat(void)
{
    if (!ic_lock_retry(300, "聊天页关闭")) return;
    if (s_chat_root && lv_obj_is_valid(s_chat_root)) {
        lv_obj_del(s_chat_root);
    }
    s_chat_root = NULL;
    s_chat_list = NULL;
    s_chat_bar = NULL;
    s_chat_bar_title = NULL;
    s_chat_input_box = NULL;
    s_chat_input_label = NULL;
    eeui_port_lvgl_unlock();
}

extern "C" void eeui_port_chat_scroll(int dir)
{
    if (!s_chat_root || !lv_obj_is_valid(s_chat_root) ||
        !s_chat_list || !lv_obj_is_valid(s_chat_list)) return;
    if (!ic_lock_retry(100, "聊天页滚动")) return;
    if (s_chat_list && lv_obj_is_valid(s_chat_list)) {
        lv_obj_scroll_by(s_chat_list, 0, dir > 0 ? 110 : -110, LV_ANIM_OFF);
    }
    eeui_port_lvgl_unlock();
}
