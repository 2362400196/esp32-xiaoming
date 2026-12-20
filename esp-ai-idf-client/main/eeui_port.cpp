/**
 * eeui_port.cpp - EEUI 表情显示（LVGL 9 直接驱动，完全对齐 LVGL 8 Lite 版本）
 */
#include "eeui_port.h"
#include "config.h"
#include "battery.h"
#include "board_compat.h"
#include "gif_downloader.h"
#include "launcher.h"
#include "launcher_apps.h"
#include <stdio.h>
#include <string.h>
#include "boards/board_interface.h"
#include "commands/command_registry.h"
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
#include "esp_http_client.h"
#include "esp_crt_bundle.h"
#include "esp_jpeg_dec.h"

#include "lvgl.h"
#include "libs/gif/lv_gif.h"
#include "draw/sw/lv_draw_sw.h"
#include "core/lv_refr.h"
#include "nvs_flash.h"
#include "nvs.h"
#include "ui_theme.h"
#include "ui_wallpaper.h"
#include <math.h>
#include <time.h>  /* time_t / localtime_r（时间显示） */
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
extern const lv_img_dsc_t launcher_calendar_icon;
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

// ==================== show_card 卡片生命周期 ====================
// 卡片铺在桌面之上，一旦没有清除路径，屏幕就会一直黑着（实测只有重新上电才恢复）。
// 因此卡片必须有到期时间：默认 CARD_DEFAULT_TTL_MS 后自动清除，
// 参数 ttl(ms) 可覆盖，ttl:0 表示常驻（由 clear_screen / 唤醒边界清除）。
#define CARD_DEFAULT_TTL_MS 20000
static int64_t s_card_hide_at_us = 0;   // 0 = 不自动清除
static int s_card_ttl_ms = 0;           // 仅用于日志

/* 到点自动清卡片（由 LVGL 任务在持锁时调用，见 lvgl_task） */
static void card_ttl_poll_locked(void)
{
    if (s_card_hide_at_us == 0) return;
    if (esp_timer_get_time() < s_card_hide_at_us) return;
    s_card_hide_at_us = 0;
    card_clear_objects();
    ESP_LOGI(TAG, "show_card 到期（%d ms）自动清除，恢复桌面", s_card_ttl_ms);
}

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

// ==================== 视频旋屏（竖屏面板横向铺满） ====================
/* 2.8 寸 240x320 板型播放视频时把画面转 90°，按 320x240 横向铺满屏幕；
 * LVGL UI / 语音交互界面仍是竖屏。
 *
 * 【为什么不是改面板 MADCTL】
 * 最初想切 ST7789 的 MADCTL(MV+MX) 让面板自己转置，零 CPU 开销。实机验证
 * 整屏雪花：esp_lcd_panel_st7789 的 draw_bitmap 只是把 x/y 原样写进
 * CASET/RASET（驱动不做坐标转置），MV 下按 320 宽开窗越过了这块面板的
 * 列地址范围，写入绕回 GRAM，画面就全乱了。
 * 所以改成**内容侧旋转**：面板永远是竖屏 240x320（和 LVGL 平时画法一模一样），
 * 把解码出来的 320x240 横图在内存里转置成 240x320 再整帧推屏。
 *
 * 转置用 16x16 分块：块内 32 字节的读写都落在同一两条 cache line 上，
 * 实测整帧约 3~5ms，15fps 的帧预算（66ms）里占比很小。
 *
 * 方向映射（顺时针 90°，设备横过来、屏幕顶部朝左）：
 *   竖屏 fb(u,v) = 横图 src(x=v, y=(sh-1)-u)
 * 即横图的左上角落到竖屏右上角，横图右边缘落到竖屏底边——顺时针转 90°。 */
static uint8_t s_panel_madctl = 0x00;   // 面板当前 MADCTL（竖屏 = 0x00）

// 写 MADCTL(0x36) 并记录镜像值（视频不再改它，硬件旋转指令仍走这里）
static esp_err_t panel_write_madctl(uint8_t madctl)
{
    if (!s_panel_io) return ESP_ERR_INVALID_STATE;
    esp_err_t ret = esp_lcd_panel_io_tx_param(s_panel_io, 0x36, (uint8_t[]){ madctl }, 1);
    if (ret != ESP_OK) {
        ESP_LOGW(TAG, "MADCTL(0x%02X) 命令发送失败: %s",
                 (unsigned)madctl, esp_err_to_name(ret));
        return ret;
    }
    s_panel_madctl = madctl;
    return ESP_OK;
}

// 供 display_commands.c 的硬件旋转指令复用，保证镜像值始终是面板真实状态
extern "C" esp_err_t eeui_port_panel_set_madctl(uint8_t madctl)
{
    return panel_write_madctl(madctl);
}

// 板型配置的显示旋转角度（归一化到 0/90/270）。
// 只有「逻辑方向与面板物理方向差 90°」的板型才真的转置：即板型把
// display_width/display_height 写成横屏（320x240）且 display_rotate = 90/270。
static int display_rotate_angle(void)
{
    const board_config_t *cfg = board_get_config();
    int deg = cfg->display_rotate % 360;
    if (deg < 0) deg += 360;                          // 允许写 -90 表示逆时针
    if (deg % 180 != 90) return 0;                    // 0/180 不转（180 等于倒着看）
    if (cfg->display_width <= cfg->display_height) return 0;  // 逻辑不是横屏就不转
    return deg;
}

static inline bool display_sw_rotated(void) { return display_rotate_angle() != 0; }

// 视频/UI 画布尺寸 = 逻辑分辨率。横屏板型就是 320x240，片源同比例正好铺满。
static void video_canvas_dims(int *cw, int *ch)
{
    *cw = s_screen_width;
    *ch = s_screen_height;
}

extern "C" void eeui_port_video_canvas_size(int *w, int *h)
{
    int cw = 0, ch = 0;
    video_canvas_dims(&cw, &ch);
    if (w) *w = cw;
    if (h) *h = ch;
}

extern "C" bool eeui_port_display_sw_rotated(void)
{
    return display_sw_rotated();
}

/* 把一块横图（W x H）转置成竖图（H x W）写进 dst，即 90° 旋转。
 *
 * src_stride 单独给：解码器输出按 16 像素对齐，行距可能大于图像宽度。
 * 16x16 分块：每块读入 tbuf 后按转置顺序整段写出，读写都落在整条 cache line。
 * 整帧 320x240（76800 px）实测 3~5ms；LVGL 的 320x20 条带只有 0.2ms 量级。
 *
 * cw=true  顺时针：dst 行 v = x，列 u = (H-1)-y
 * cw=false 逆时针：dst 行 v = (W-1)-x，列 u = y
 */
static void rotate_block(const uint16_t *src, int src_stride, uint16_t *dst,
                         int W, int H, bool cw)
{
    const int T = 16;
    uint16_t tbuf[T * T];
    for (int ty = 0; ty < H; ty += T) {
        const int th = (H - ty < T) ? (H - ty) : T;
        for (int tx = 0; tx < W; tx += T) {
            const int tw = (W - tx < T) ? (W - tx) : T;
            for (int r = 0; r < th; r++) {
                memcpy(tbuf + r * T, src + (size_t)(ty + r) * src_stride + tx,
                       (size_t)tw * sizeof(uint16_t));
            }
            /* dst 的行宽固定为 H（面板竖屏宽度 240）。两种方向都是
               「一行连续写 th 个像素」，只是一个正序一个倒序。 */
            if (cw) {
                const int u0 = H - th - ty;
                for (int c = 0; c < tw; c++) {
                    uint16_t *d = dst + (size_t)(tx + c) * H + u0;
                    for (int r = 0; r < th; r++) d[th - 1 - r] = tbuf[r * T + c];
                }
            } else {
                for (int c = 0; c < tw; c++) {
                    uint16_t *d = dst + (size_t)(W - 1 - tx - c) * H + ty;
                    for (int r = 0; r < th; r++) d[r] = tbuf[r * T + c];
                }
            }
        }
    }
}

// ==================== 视频直推帧状态（供 DMA 完成回调判断语义） ====================
// s_video_direct 为真时，DMA 完成回调不再调用 lv_disp_flush_ready（此时 LVGL
// 重绘已暂停，喷 flush_ready 会把它的 flush 状态机搅乱），而是给直推路径的
// 计数信号量放行——视频任务靠它知道"第 N 帧的 SPI 传输真的发出去了"。
static volatile bool s_video_direct = false;
static SemaphoreHandle_t s_vd_done_sem = NULL;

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

static lv_timer_t *s_bolt_timer = NULL;

// 显示缓冲区指针（根据实际屏幕尺寸动态分配）
static uint8_t *s_buf1 = NULL;
static uint8_t *s_buf2 = NULL;
/* 横屏板型（逻辑 320x240 / 面板竖屏 240x320）：flush 前要把条带转置。
   每块 LVGL 显示缓冲配一块等大的暂存块——双缓冲时「DMA 还在发 A、LVGL 已经在
   往 B 里渲染并转置」会同时用到两块，共用一块会撕裂画面。 */
static uint8_t *s_rot1 = NULL;
static uint8_t *s_rot2 = NULL;

// ==================== flush 回调 ====================
static void IRAM_ATTR disp_flush_cb(lv_display_t *disp, const lv_area_t *area, uint8_t *px_map)
{
    if (!s_lcd_panel) return;

    const int w = area->x2 - area->x1 + 1;
    const int h = area->y2 - area->y1 + 1;
    lv_draw_sw_rgb565_swap(px_map, (uint32_t)w * (uint32_t)h);

    if (!display_sw_rotated()) {
        esp_lcd_panel_draw_bitmap(s_lcd_panel,
                                   area->x1, area->y1,
                                   area->x2 + 1, area->y2 + 1,
                                   px_map);
        return;
    }

    /* 横屏板型：面板物理是竖屏 240x320，把这条逻辑条带（320x20）转置成
       20x320 的竖条再写屏。面板 MADCTL 不动，窗口坐标始终在 240x320 内。
       逻辑 (x,y) → 物理 (p,q)：顺时针 p = PH-1-y、q = x；
       逆时针 p = y、q = PW-1-x。 */
    uint8_t *scratch = (px_map == s_buf2 && s_rot2) ? s_rot2 : s_rot1;
    if (!scratch) return;
    const bool cw = (display_rotate_angle() == 90);
    rotate_block((const uint16_t *)px_map, w, (uint16_t *)scratch, w, h, cw);

    int px0, py0;
    if (cw) {
        px0 = s_screen_height - (area->y2 + 1);
        py0 = area->x1;
    } else {
        px0 = area->y1;
        py0 = s_screen_width - (area->x2 + 1);
    }
    esp_lcd_panel_draw_bitmap(s_lcd_panel, px0, py0, px0 + h, py0 + w, scratch);
}

// DMA 传输完成回调（ISR 上下文），通知 LVGL buffer 可重用
static bool IRAM_ATTR on_color_trans_done_cb(esp_lcd_panel_io_handle_t panel_io,
                                              esp_lcd_panel_io_event_data_t *edata,
                                              void *user_ctx)
{
    if (s_video_direct) {
        if (s_vd_done_sem) {
            BaseType_t hp = pdFALSE;
            xSemaphoreGiveFromISR(s_vd_done_sem, &hp);
            if (hp == pdTRUE) portYIELD_FROM_ISR();
        }
        return false;
    }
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
/* ==================== 切页期间暂停重绘 ====================
 * 切页 = 删旧页面 + 建新页面，这两步在**不同任务**里完成，中间必然会给 LVGL
 * 任务让出 CPU，于是插进一次"只有背景"的刷新；再加上一屏 240x240 走条带
 * 刷新，眼睛看到的就是"先白闪，再从上到下刷一遍"。
 *
 * 做法：切页开始时把屏幕刷新定时器暂停。ST7789 自带 GRAM，暂停期间面板继续
 * 显示上一帧，屏幕上什么都不会跳；等新页面建好再恢复，一次只画最终状态。
 * 用时间戳做兜底：任何异常路径最多冻结 ms 毫秒，lvgl_task 每圈都会检查并自动恢复，
 * 不存在"永久冻屏"的风险。 */
static int64_t s_paint_hold_until = 0;

static void paint_hold_apply_locked(bool hold)
{
    lv_timer_t *rt = lv_display_get_refr_timer(NULL);
    if (!rt) return;
    if (hold) {
        lv_timer_pause(rt);
    } else {
        lv_timer_resume(rt);
    }
}

extern "C" void eeui_port_paint_hold(uint32_t ms)
{
    if (!s_lvgl_ready || !s_display) return;
    if (!eeui_port_lvgl_lock(80)) return;
    s_paint_hold_until = esp_timer_get_time() + (int64_t)(ms ? ms : 250) * 1000;
    paint_hold_apply_locked(true);
    eeui_port_lvgl_unlock();
}

extern "C" void eeui_port_paint_release(void)
{
    if (!s_lvgl_ready || !s_display) return;
    if (!eeui_port_lvgl_lock(80)) return;
    if (s_paint_hold_until != 0) {
        s_paint_hold_until = 0;
        paint_hold_apply_locked(false);
    }
    eeui_port_lvgl_unlock();
}

/* 到点自动恢复（在 LVGL 任务持锁时调用） */
static void paint_hold_poll_locked(void)
{
    if (s_paint_hold_until == 0) return;
    if (esp_timer_get_time() < s_paint_hold_until) return;
    s_paint_hold_until = 0;
    paint_hold_apply_locked(false);
}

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
            paint_hold_poll_locked();
            card_ttl_poll_locked();
            /* 整屏重绘耗时观测：切页卡不卡就看这个数。只打慢帧，1 秒最多一条，
               正常交互不会刷屏；刷机后看日志即可判断优化是否生效。 */
            int64_t _t0 = esp_timer_get_time();
            lv_timer_handler();
            {
                static int64_t s_last_slow_log = 0;
                int64_t dt = (esp_timer_get_time() - _t0) / 1000;
                int64_t now = esp_timer_get_time();
                if (dt >= 40 && now - s_last_slow_log > 1000000) {
                    s_last_slow_log = now;
                    ESP_LOGI(TAG, "[刷新] 单帧 %d ms", (int)dt);
                }
            }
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
    /* 视频直推帧把 PSRAM 里的整帧 RGB565（115200B）直接交给 SPI DMA。
       不开这个标志时 esp_lcd 会为每笔传输 malloc 一块同等大小的内部堆缓冲
       再 memcpy 一次（spicommon_dma_setup_priv_buffer），115KB 内部堆根本分
       不出来，帧率会掉到个位数。开了以后 DMA 直接读 PSRAM，零拷贝。
       LVGL 自己的刷新缓冲在内部 RAM，走不到这条分支，行为不变。 */
    io_config.flags.psram_dma_direct = 1;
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

    // 恢复之前保存的旋转状态。横屏板型（display_rotate=90）方向由软件转置决定，
    // 面板 MADCTL 必须保持 0x00，不能再叠加用户保存的硬件旋转。
    if (!display_sw_rotated()) {
        display_restore_rotation();
    } else {
        ESP_LOGI(TAG, "横屏板型：跳过 MADCTL 旋转恢复（面板保持竖屏）");
    }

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
    /* 候选行数：从大到小试。行数越大条带越少（每带一次 CASET/RASET/RAMWR +
       CS 翻转），240x240 一屏从 24 带降到 15 带，命令开销直接砍掉四成。
       每一档都尽量拿到**两块**：双缓冲让 LVGL 渲染下一块和 DMA 发上一块并行，
       切页那种整屏重绘能再快 30% 左右（原来只有 320 高屏才有双缓冲，
       而切换卡顿恰恰主要发生在 240x240 的 VOX3 上）。
       一律内部 RAM：esp_lcd 走的 GPSPI DMA 对 PSRAM 缓冲会退化成每次 malloc+memcpy，
       既慢又容易把内部堆打碎。分不到就逐级退，最后退回原来的 10 行单缓冲。 */
    static const int s_rows_cand[] = {20, 16, 12, 10};
    const size_t rows_cnt = sizeof(s_rows_cand) / sizeof(s_rows_cand[0]);
    size_t buf_size = 0;
    int buf_rows = 0;
    /* 单块显示缓冲的字节上限 9600（= 竖屏 240x20x2）。横屏板型一行 320 px，
       20 行就是 12.8KB×2，内部 RAM 少 6.4KB 后 wakenet 的 fbank 会在启动
       3~7s 内 Store access fault 崩溃循环（实机验证：竖屏 200s 稳定、横屏每
       5s 崩一次）。这里按字节折算行数，让横屏的内部占用与竖屏完全持平。 */
    const size_t kBufBytesCap = 9600;
    for (size_t i = 0; i < rows_cnt && s_buf1 == NULL; i++) {
        int rows = s_rows_cand[i];
        if (rows > s_screen_height) continue;
        while (rows > 4 && (size_t)s_screen_width * (size_t)rows * 2 > kBufBytesCap) rows--;
        size_t bs = (size_t)s_screen_width * (size_t)rows * 2;
        uint8_t *b1 = (uint8_t *)heap_caps_malloc(bs, MALLOC_CAP_INTERNAL | MALLOC_CAP_DMA);
        if (!b1) continue;
        uint8_t *b2 = (uint8_t *)heap_caps_malloc(bs, MALLOC_CAP_INTERNAL | MALLOC_CAP_DMA);
        s_buf1 = b1;
        s_buf2 = b2;          /* 可能是 NULL：那就单缓冲 */
        buf_size = bs;
        buf_rows = rows;
        if (!b2) ESP_LOGW(TAG, "双缓冲分配失败，%d 行改单缓冲", rows);
    }
    if (!s_buf1) {
        ESP_LOGE(TAG, "显示缓冲区分配失败");
        xSemaphoreGiveRecursive(s_lvgl_mutex);
        vSemaphoreDelete(s_lvgl_mutex); s_lvgl_mutex = NULL;
        return ESP_FAIL;
    }
    /* 横屏板型还要两块等大的转置暂存。放 PSRAM：io_config 开了
       psram_dma_direct，esp_lcd 会直接 DMA 读 PSRAM（视频直推整帧就是这么走的），
       不占内部 RAM——这块板型内部堆已经很紧（AFE+WS+SR 常驻），
       25KB 内部 RAM 会让 TLS 握手都分不到内存、WS 反复重连。 */
    if (display_sw_rotated()) {
        s_rot1 = (uint8_t *)heap_caps_aligned_alloc(64, buf_size,
                                                    MALLOC_CAP_SPIRAM | MALLOC_CAP_8BIT);
        s_rot2 = (uint8_t *)heap_caps_aligned_alloc(64, buf_size,
                                                    MALLOC_CAP_SPIRAM | MALLOC_CAP_8BIT);
        if (!s_rot1) {
            ESP_LOGE(TAG, "转置暂存分配失败（%u B）", (unsigned)buf_size);
            xSemaphoreGiveRecursive(s_lvgl_mutex);
            vSemaphoreDelete(s_lvgl_mutex); s_lvgl_mutex = NULL;
            return ESP_ERR_NO_MEM;
        }
        if (!s_rot2 && s_buf2) {
            ESP_LOGW(TAG, "转置暂存只分到 1 块，显示缓冲退回单缓冲");
            free(s_buf2); s_buf2 = NULL;
        }
        ESP_LOGI(TAG, "横屏转置: %d° 软件旋转，PSRAM 暂存 %u B x %d",
                 display_rotate_angle(), (unsigned)buf_size, s_rot2 ? 2 : 1);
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
    /* clip_corner 已移除：radius=0 时圆角遮罩是纯开销（每个脏区走 masked-draw
       路径），没有视觉收益——壁纸模式下切换应用掉帧的帮凶之一。 */
    lv_obj_set_style_border_width(s_container, 0, 0);
    lv_obj_set_style_pad_all(s_container, 0, 0);
    lv_obj_set_style_radius(s_container, 0, 0);
    /* AI 主界面：保持原版纯白底不变 */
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
        // 实时向 wifi.c 取 RSSI（内部会刷新驱动当前值）；不要缓存旧值，
        // 否则重连后 s_wifi_rssi 一直是 -127，图标永远 0 格
        int rssi = wifi_get_rssi();
        // RSSI 读取和强度计算不需要 LVGL 锁，放在外面避免因锁超时跳过更新
        int strength = 0;
        if (rssi >= -60) strength = 3;
        else if (rssi >= -75) strength = 2;
        else if (rssi >= -90) strength = 1;
        else strength = 0;
        // render_signal 内部自己加锁，不要在外部重复加锁
        eeui_port_render_signal(strength);
    };
    sig_args.name = "sig_poll";
    ESP_ERROR_CHECK(esp_timer_create(&sig_args, &s_signal_timer));
    ESP_ERROR_CHECK(esp_timer_start_periodic(s_signal_timer, 1000000));

    // LVGL 任务（绑 CORE_0，不与音频抢核）
    // memfix30：16384 → 8192。GIF 渲染/解码循环均为迭代实现无深递归，
    // 实测栈水位远低于 8KB；内部 RAM 枯竭治理最大单项收益（省 8KB）。
    //
    // 【为什么从 CORE_1 迁到 CORE_0】旧配置下 LVGL(优先级 3) 与 spk_task(8)、
    // network_audio_task(5) 全挤在 CORE_1。音频两者都不是「占满 CPU」型任务：
    // i2s_channel_write / esp_http_client_read 遇到缓冲满或 socket 无数据就让出
    // CPU，恰好是 LVGL 的抢占窗口。实测 Lua 音乐播放时「[刷新] 单帧」从 55ms
    // 涨到 132ms，同时 I2S 写入间隔出现 8891ms / 9649ms（DMA 饿死）——刷屏
    // 抢走了本该喂音频的时间片。CORE_0 上现在只有 wakenet(优先级 7，常驻且
    // 运行态固定在关键路径) 和 lua_exec(3)，LVGL(3) 优先级不高于它们，
    // 唤醒词检测不受影响；触屏/动画在 CORE_0 渲染，音频在 CORE_1 独立跑。
    // 注意单核板（BOARD_TASK_CORE_1 被定义为 0）两核同号，行为不变。
    BaseType_t ret = xTaskCreatePinnedToCore(lvgl_task, "LVGL", 8192, NULL, 3, NULL, BOARD_TASK_CORE_0);
    if (ret != pdPASS) {
        ESP_LOGE(TAG, "创建 LVGL 任务失败");
        // 清理已创建的资源：timers、display buffers、LCD panel、mutex
        if (s_tick_timer) { esp_timer_stop(s_tick_timer); esp_timer_delete(s_tick_timer); s_tick_timer = NULL; }
        if (s_signal_timer) { esp_timer_stop(s_signal_timer); esp_timer_delete(s_signal_timer); s_signal_timer = NULL; }
        if (s_buf1) { free(s_buf1); s_buf1 = NULL; }
        if (s_buf2) { free(s_buf2); s_buf2 = NULL; }
        if (s_rot1) { free(s_rot1); s_rot1 = NULL; }
        if (s_rot2) { free(s_rot2); s_rot2 = NULL; }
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

    /* 卡片 216×208，按运行时逻辑分辨率居中（240×240 与 320×240 横屏都居中）：
         标题      卡内 y=8   高 28（22px）→ 8..36
         版本行    y=40  高 22（16px）→ 40..62
         大小行    y=64  高 22（16px）→ 64..86
         内容说明  y=88  高 44（16px×2 行，超出截断）→ 88..132
         选项行    y=140 高 34（含高亮框）→ 140..174
         操作说明  y=180 高 22（16px）→ 180..202（卡片内底 208） */
    lv_obj_t *card = lv_obj_create(s_ota_prompt);
    lv_obj_remove_style_all(card);
    lv_obj_set_size(card, 216, 208);
    lv_obj_center(card);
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

    /* 卡片 216×160，按运行时逻辑分辨率居中：标题 y=10、绑定码 y=48、选项行 y=104 */
    lv_obj_t *card = lv_obj_create(s_bind_prompt);
    lv_obj_remove_style_all(card);
    lv_obj_set_size(card, 216, 160);
    lv_obj_center(card);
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

extern "C" int eeui_port_get_screen_width(void)
{
    return s_screen_width;
}

extern "C" int eeui_port_get_screen_height(void)
{
    return s_screen_height;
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
// 横向胶囊电池，和桌面顶栏同一套画法：22x12 外框 + 右侧正极 + 内嵌电量条 + 数字。
// 旧版是 12x16 竖电池 + 竖闪电，和桌面图标是两个体系；统一成横胶囊后两处观感一致。
#define BAT_W 24
#define BAT_H 13
#define BAT_TERM_W 2
#define BAT_TERM_H 7

/* 整组（胶囊 + 正极 + 数字）右对齐：给数字留 30px，三位数也顶不出去 */
static int bat_group_x(void)
{
    return s_screen_width - 58;
}

/* 电量 → 颜色：≤10% 红、≤30% 黄、其余绿（桌面顶栏 / AI 界面 / 充电动画共用）。
   充电**不**参与配色：以前 charging 一票否决成黄色，插着电充满也一直是黄的，
   看起来像"永远充不满"。充电状态交给脉冲动画表达，颜色只反映剩余电量。 */
static uint32_t bat_level_color(int percent, const ui_palette_t *pal)
{
    if (percent < 0) return pal->success;   /* 读数未知：按正常色，别报红吓人 */
    if (percent <= 10) return pal->danger;
    if (percent <= 30) return pal->warn;
    return pal->success;
}

// 充电动画（400ms 一帧）：电量条按“当前电量 ↔ 55%”律动。
// 12px 高的胶囊里画不下能被认出来的闪电，用横向伸缩表达“正在充”更清楚。
static void battery_bolt_timer_cb(lv_timer_t *timer)
{
    static bool phase = false;
    phase = !phase;
    if (!s_bat_ui.fill || !lv_obj_is_valid(s_bat_ui.fill)) return;
    int max_w = BAT_W - 4;
    int target = max_w * s_bat_ui.percent / 100;
    if (target < 2) target = 2;
    int w = phase ? target : target * 55 / 100;
    if (w < 2) w = 2;
    lv_obj_set_size(s_bat_ui.fill, w, BAT_H - 4);
    /* 颜色仍按剩余电量走：充满时脉冲是绿的，不该因为插着电就变黄 */
    lv_obj_set_style_bg_color(s_bat_ui.fill,
        lv_color_hex(bat_level_color(s_bat_ui.percent, ui_theme_palette())), 0);
    lv_obj_set_style_bg_opa(s_bat_ui.fill, LV_OPA_COVER, 0);
}

// 恢复放电态电量条（充电动画期间尺寸/颜色被改写，结束时要还原）
static void battery_fill_restore(void)
{
    if (!s_bat_ui.fill || !lv_obj_is_valid(s_bat_ui.fill)) return;
    int w = (BAT_W - 4) * s_bat_ui.percent / 100;
    if (w < 2) w = 2;
    lv_obj_set_size(s_bat_ui.fill, w, BAT_H - 4);
    lv_obj_set_pos(s_bat_ui.fill, s_bat_ui.x + 2, s_bat_ui.y + 2);
    const ui_palette_t *pal = ui_theme_palette();
    lv_obj_set_style_bg_color(s_bat_ui.fill,
        lv_color_hex(bat_level_color(s_bat_ui.percent, pal)), 0);
    lv_obj_set_style_bg_opa(s_bat_ui.fill, LV_OPA_COVER, 0);
}

void eeui_port_set_charging(bool charging)
{
    s_bat_ui.charging = charging;
    if (!s_lvgl_ready) return;
    // LVGL 可能正在解码 GIF 等长任务，锁超时放宽；拿不到锁时下次轮询会自动重试
    if (!lvgl_lock(500)) return;

    if (charging) {
        /* 不再把电量条染黄：颜色只表达剩余电量（≤10 红 / ≤30 黄 / 其余绿），
           "正在充电"由上面的脉冲动画表达。插着电充满时应该是绿的。 */
        battery_fill_restore();
        if (!s_bolt_timer) {
            s_bolt_timer = lv_timer_create(battery_bolt_timer_cb, 400, NULL);
        }
    } else {
        // 注意：不能用 bolt 是否存在作为条件。hide_battery() 等路径可能已经删掉它，
        // 若以此跳过清理，定时器会继续运行导致拔电后电量条一直脉冲闪烁。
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
        /* 和桌面顶栏同一基线：胶囊 y=4、高 12，中心 10，和 16px 数字的视觉中线齐平 */
        int x = bat_group_x();
        int y = 4;
        int fill_w = (BAT_W - 4) * percent / 100;
        if (fill_w < 2) fill_w = 2;

        if (s_bat_ui.body == NULL) {
            // 胶囊外框
            s_bat_ui.body = lv_obj_create(s_container);
            lv_obj_set_size(s_bat_ui.body, BAT_W, BAT_H);
            lv_obj_set_style_radius(s_bat_ui.body, 4, 0);
            lv_obj_set_style_border_width(s_bat_ui.body, 1, 0);
            lv_obj_set_style_border_color(s_bat_ui.body, lv_color_make(80, 80, 80), 0);
            lv_obj_set_style_bg_color(s_bat_ui.body, lv_color_white(), 0);
            lv_obj_set_style_bg_opa(s_bat_ui.body, LV_OPA_TRANSP, 0);
            lv_obj_set_style_pad_all(s_bat_ui.body, 0, 0);
            lv_obj_remove_flag(s_bat_ui.body, LV_OBJ_FLAG_SCROLLABLE);

            // 正极（右侧小方块）
            s_bat_ui.top = lv_obj_create(s_container);
            lv_obj_set_size(s_bat_ui.top, BAT_TERM_W, BAT_TERM_H);
            lv_obj_set_style_radius(s_bat_ui.top, 1, 0);
            lv_obj_set_style_border_width(s_bat_ui.top, 0, 0);
            lv_obj_set_style_bg_color(s_bat_ui.top, lv_color_make(80, 80, 80), 0);
            lv_obj_set_style_bg_opa(s_bat_ui.top, LV_OPA_COVER, 0);
            lv_obj_remove_flag(s_bat_ui.top, LV_OBJ_FLAG_SCROLLABLE);

            // 内部电量条（后建，压在框内）
            s_bat_ui.fill = lv_obj_create(s_container);
            lv_obj_set_style_radius(s_bat_ui.fill, 3, 0);
            lv_obj_set_style_border_width(s_bat_ui.fill, 0, 0);
            lv_obj_remove_flag(s_bat_ui.fill, LV_OBJ_FLAG_SCROLLABLE);

            // 数字：只显示数值，不带百分号（% 在 16px 下又宽又碎）
            s_bat_ui.label = lv_label_create(s_container);
            lv_obj_set_style_text_font(s_bat_ui.label, &font_puhui_16_4, 0);
            lv_obj_set_style_text_color(s_bat_ui.label, lv_color_make(80, 80, 80), 0);
        }

        lv_obj_set_pos(s_bat_ui.body, x, y);
        lv_obj_set_pos(s_bat_ui.top, x + BAT_W, y + (BAT_H - BAT_TERM_H) / 2);
        lv_obj_set_pos(s_bat_ui.fill, x + 2, y + 2);
        lv_obj_set_size(s_bat_ui.fill, fill_w, BAT_H - 4);

        char buf[8];
        snprintf(buf, sizeof(buf), "%d", percent);
        lv_label_set_text(s_bat_ui.label, buf);
        lv_obj_set_pos(s_bat_ui.label, x + BAT_W + 6, y - 4);

        // 和桌面顶栏同一套配色：≤10% 红 / ≤30% 黄 / 其余绿（充电不再染黄）
        const ui_palette_t *pal = ui_theme_palette();
        lv_color_t fill_color = lv_color_hex(bat_level_color(percent, pal));
        lv_obj_set_style_bg_color(s_bat_ui.fill, fill_color, 0);
        lv_obj_set_style_bg_opa(s_bat_ui.fill, LV_OPA_COVER, 0);

        s_bat_ui.x = x;
        s_bat_ui.y = y;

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

    // 0. 先清掉上一张卡片（同一张卡不再叠加对象，避免超过 MAX_CARD_OBJS 后泄漏）
    card_clear_objects();

    cJSON *card = cJSON_GetObjectItem(root, "card");
    cJSON *items = cJSON_GetObjectItem(root, "items");

    // 0.1 兼容简化协议：{"type":"text","title":"Hi"}，或外层再包一层 card。
    //     固件协议 v1 要 card+items，但控制台/插件历史上发的是简化写法；
    //     旧版不认识时只会铺一张全屏黑底 → 屏幕全黑且没有恢复路径（只能重新上电）。
    bool simple = (!card && !items);
    if (card && cJSON_IsObject(card)) {
        bool has_layout = cJSON_GetObjectItem(card, "w") || cJSON_GetObjectItem(card, "h") ||
                          cJSON_GetObjectItem(card, "items");
        if (!has_layout && (cJSON_GetObjectItem(card, "type") ||
                            cJSON_GetObjectItem(card, "title") ||
                            cJSON_GetObjectItem(card, "text"))) {
            simple = true;
        }
    }

    // 1. 全屏背景：只在显式给了 bg 时才铺。
    //    默认【不再】铺不透明全屏黑底 —— 它会盖住整个桌面，一旦漏清就是"黑屏"。
    const char *bg_hex = cJSON_GetStringValue(cJSON_GetObjectItem(root, "bg"));
    if (bg_hex) {
        lv_obj_t *bg = lv_obj_create(lv_scr_act());
        lv_obj_remove_flag(bg, LV_OBJ_FLAG_SCROLLABLE);
        lv_obj_set_size(bg, s_screen_width, s_screen_height);
        lv_obj_set_pos(bg, 0, 0);
        lv_obj_set_style_bg_color(bg, card_color(bg_hex), 0);
        lv_obj_set_style_bg_opa(bg, LV_OPA_COVER, 0);
        lv_obj_set_style_border_width(bg, 0, 0);
        lv_obj_set_style_pad_all(bg, 0, 0);
        lv_obj_set_style_radius(bg, 0, 0);
        lv_obj_move_foreground(bg);
        card_track_obj(bg);
    }

    // 2. 卡片容器
    lv_obj_t *container = NULL;
    if (simple) {
        // 简化卡片：居中一块圆角卡片 + 一行文字（不铺全屏、不留黑底）
        const char *title = cJSON_GetStringValue(cJSON_GetObjectItem(card ? card : root, "title"));
        const char *text  = cJSON_GetStringValue(cJSON_GetObjectItem(card ? card : root, "text"));
        if (!title) title = text;
        container = lv_obj_create(lv_scr_act());
        lv_obj_remove_flag(container, LV_OBJ_FLAG_SCROLLABLE);
        lv_obj_set_size(container, s_screen_width * 78 / 100, LV_SIZE_CONTENT);
        lv_obj_set_style_bg_color(container, lv_color_make(0x1E, 0x1E, 0x1E), 0);
        lv_obj_set_style_bg_opa(container, LV_OPA_COVER, 0);
        lv_obj_set_style_radius(container, 12, 0);
        lv_obj_set_style_border_width(container, 1, 0);
        lv_obj_set_style_border_color(container, lv_color_make(0x44, 0x44, 0x44), 0);
        lv_obj_set_style_pad_all(container, 16, 0);
        lv_obj_center(container);
        card_track_obj(container);

        lv_obj_t *lbl = lv_label_create(container);
        lv_obj_set_style_text_font(lbl, &font_puhui_16_4, 0);
        lv_obj_set_style_text_color(lbl, lv_color_white(), 0);
        lv_label_set_text(lbl, (title && title[0]) ? title : "");
        lv_obj_center(lbl);
        card_track_obj(lbl);
        ESP_LOGI(TAG, "show_card 简化协议: text='%s'", title ? title : "(空)");
    } else if (card && cJSON_IsObject(card)) {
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

    // 3. items（简化协议不解析 items）
    if (!simple && items && cJSON_IsArray(items)) {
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

    // 4. 生命周期：默认 20s 后自动清除，避免卡片永久盖住桌面
    if (s_card_object_count == 0) {
        ESP_LOGW(TAG, "show_card: 协议里没有可渲染内容（无 bg/card/items），已忽略");
        s_card_hide_at_us = 0;
    } else {
        int ttl_ms = (int)card_num(root, "ttl", CARD_DEFAULT_TTL_MS);
        if (ttl_ms < 0) ttl_ms = 0;
        s_card_ttl_ms = ttl_ms;
        s_card_hide_at_us = ttl_ms > 0
            ? esp_timer_get_time() + (int64_t)ttl_ms * 1000
            : 0;
        ESP_LOGI(TAG, "show_card 显示 %d 个对象，%s", s_card_object_count,
                 ttl_ms > 0 ? "到期自动清除" : "常驻（等 clear_screen/唤醒清除）");
    }

    cJSON_Delete(root);
    lvgl_unlock();
    ESP_LOGI(TAG, "show_card 渲染完成");
}

// ==================== 图片显示（show_image 指令）====================
// 服务端下发 JSON: {"url":"http://... 或 data:image/jpeg;base64,...","w":宽,"h":高}
// 流程：解析 url → 下载 JPEG 到 PSRAM → esp_new_jpeg 解码为 RGB565_LE →
//       LVGL lv_image 全屏渲染。图片对象挂到 s_card_objects，随 show_card
//       卡片一同在会话边界（eeui_port_clear_cards）清除。
// 像素缓冲随 LV_EVENT_DELETE 释放（与 launcher_icon_from_pixels 一致）。

typedef struct {
    lv_image_dsc_t dsc;
    uint8_t *pixels;
} show_image_data_t;

static void show_image_delete_cb(lv_event_t *e)
{
    show_image_data_t *d = (show_image_data_t *)lv_event_get_user_data(e);
    if (d) {
        if (d->pixels) free(d->pixels);
        free(d);
    }
}

// 从 HTTP(S) URL 下载到内存（PSRAM）
static uint8_t *http_download_to_psram(const char *url, size_t *out_len)
{
    esp_http_client_config_t cfg = {};
    cfg.url = url;
    cfg.timeout_ms = 15000;
    cfg.buffer_size = 4096;
    cfg.max_redirection_count = 3;
    /* HTTPS 必须配置证书校验方式：缺省 crt_bundle_attach 时 esp-tls 的 mbedtls
       会在 ssl_setup 阶段报 ESP_ERR_MBEDTLS_SSL_SETUP_FAILED（0x8017），HTTPS
       下载直接失败（绘本图片全部下载不成 → 设备只剩朗读声、看不到插画）。
       gif_downloader/ota_update/sd_commands 都用内置证书包，这里保持一致。 */
    cfg.crt_bundle_attach = esp_crt_bundle_attach;
    esp_http_client_handle_t client = esp_http_client_init(&cfg);
    if (!client) return NULL;

    esp_err_t err = esp_http_client_open(client, 0);
    if (err != ESP_OK) {
        esp_http_client_cleanup(client);
        ESP_LOGW(TAG, "show_image: HTTP open 失败: %s", esp_err_to_name(err));
        return NULL;
    }
    int content_length = esp_http_client_fetch_headers(client);
    if (content_length <= 0) {
        // 部分服务器不返回 Content-Length，尝试读一次判断
        content_length = 0;
    }
    size_t total = 0;
    // 先分配 64KB，不够再动态扩
    size_t cap = 64 * 1024;
    uint8_t *buf = (uint8_t *)heap_caps_malloc(cap, MALLOC_CAP_SPIRAM | MALLOC_CAP_8BIT);
    if (!buf) {
        esp_http_client_close(client);
        esp_http_client_cleanup(client);
        return NULL;
    }
    while (1) {
        if (content_length > 0 && total >= (size_t)content_length) break;
        if (total >= cap) {
            // 扩容：翻倍
            size_t new_cap = cap * 2;
            uint8_t *nbuf = (uint8_t *)heap_caps_realloc(buf, new_cap, MALLOC_CAP_SPIRAM | MALLOC_CAP_8BIT);
            if (!nbuf) {
                ESP_LOGW(TAG, "show_image: PSRAM 不足，无法扩容到 %zu bytes", new_cap);
                free(buf);
                esp_http_client_close(client);
                esp_http_client_cleanup(client);
                return NULL;
            }
            buf = nbuf;
            cap = new_cap;
        }
        int read_len = esp_http_client_read(client, (char *)buf + total, cap - total);
        if (read_len <= 0) break;
        total += (size_t)read_len;
    }
    esp_http_client_close(client);
    esp_http_client_cleanup(client);
    *out_len = total;
    return buf;
}

// 解码 JPEG 为 RGB565_LE 像素（PSRAM），返回宽高
static uint8_t *jpeg_decode_to_rgb565(const uint8_t *jpeg_data, size_t jpeg_len,
                                       int *out_w, int *out_h)
{
    jpeg_dec_config_t cfg = DEFAULT_JPEG_DEC_CONFIG();
    cfg.output_type = JPEG_PIXEL_FORMAT_RGB565_LE;

    jpeg_dec_handle_t dec = NULL;
    if (jpeg_dec_open(&cfg, &dec) != JPEG_ERR_OK) {
        ESP_LOGW(TAG, "show_image: jpeg_dec_open 失败");
        return NULL;
    }

    jpeg_dec_io_t io = {};
    io.inbuf = (uint8_t *)jpeg_data;
    io.inbuf_len = (int)jpeg_len;

    jpeg_dec_header_info_t info = {};
    if (jpeg_dec_parse_header(dec, &io, &info) != JPEG_ERR_OK) {
        ESP_LOGW(TAG, "show_image: JPEG 头解析失败");
        jpeg_dec_close(dec);
        return NULL;
    }
    *out_w = info.width;
    *out_h = info.height;

    int outbuf_len = 0;
    if (jpeg_dec_get_outbuf_len(dec, &outbuf_len) != JPEG_ERR_OK) {
        ESP_LOGW(TAG, "show_image: get_outbuf_len 失败");
        jpeg_dec_close(dec);
        return NULL;
    }
    // 16 字节对齐分配（JPEG 解码器要求）。优先 PSRAM，避免占满内部 RAM。
    uint8_t *pixels = (uint8_t *)heap_caps_aligned_calloc(
        16, 1, (size_t)outbuf_len, MALLOC_CAP_SPIRAM | MALLOC_CAP_8BIT);
    if (!pixels) {
        ESP_LOGW(TAG, "show_image: 输出缓冲分配失败 (%d bytes)", outbuf_len);
        jpeg_dec_close(dec);
        return NULL;
    }
    io.outbuf = pixels;
    io.out_size = outbuf_len;
    if (jpeg_dec_process(dec, &io) != JPEG_ERR_OK) {
        ESP_LOGW(TAG, "show_image: JPEG 解码失败");
        free(pixels);
        jpeg_dec_close(dec);
        return NULL;
    }
    jpeg_dec_close(dec);
    return pixels;
}

// 简易 base64 解码（标准字母表，忽略空白）。返回解码字节数，-1 表示失败。
static int b64_decode(const char *src, uint8_t *dst, size_t dst_cap)
{
    static signed char table[256];
    static bool inited = false;
    if (!inited) {
        for (int i = 0; i < 256; i++) table[i] = -1;
        const char *m = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/";
        for (int i = 0; i < 64; i++) table[(unsigned char)m[i]] = (signed char)i;
        inited = true;
    }
    size_t out = 0;
    int val = 0, bits = 0;
    for (const char *p = src; *p; p++) {
        unsigned char c = (unsigned char)*p;
        if (c == '=') break;
        int v = table[c];
        if (v < 0) {
            if (c == ' ' || c == '\n' || c == '\r' || c == '\t') continue;
            return -1;
        }
        val = (val << 6) | v;
        bits += 6;
        if (bits >= 8) {
            bits -= 8;
            if (out >= dst_cap) return -1;
            dst[out++] = (uint8_t)((val >> bits) & 0xFF);
        }
    }
    return (int)out;
}

void eeui_port_show_image(const char *json_str)
{
    if (!s_lvgl_mutex || s_display == NULL) return;  // 无屏/未初始化
    if (!json_str) return;

    ESP_LOGI(TAG, "show_image 收到: %.120s", json_str);

    // 解析 JSON：{"url": "...", "text": "...", "bg": "0C0E12"}
    // url 可为空（纯文字页：绘本无插画页/文字卡片）
    cJSON *root = cJSON_Parse(json_str);
    if (!root) {
        ESP_LOGW(TAG, "show_image: JSON 解析失败");
        return;
    }
    cJSON *url_item = cJSON_GetObjectItem(root, "url");
    const char *url = cJSON_GetStringValue(url_item);
    cJSON *text_item = cJSON_GetObjectItem(root, "text");
    const char *text = cJSON_GetStringValue(text_item);
    cJSON *bg_item = cJSON_GetObjectItem(root, "bg");
    const char *bg_hex = cJSON_GetStringValue(bg_item);
    if ((!url || !url[0]) && (!text || !text[0])) {
        ESP_LOGW(TAG, "show_image: url/text 都为空，忽略");
        cJSON_Delete(root);
        return;
    }

    uint8_t *pixels = NULL;
    int w = 0, h = 0;
    if (url && url[0]) {
        // 相对路径（如 /picture_book_images/x.jpg）用设备配置的服务器基址补全
        char full_url[512];
        if (url[0] == '/' && url[1] != '\0') {
            const char *base = websocket_get_http_base();
            if (base && base[0] != '\0') {
                snprintf(full_url, sizeof(full_url), "%s%s", base, url);
                url = full_url;
            }
        }

        // 1. 下载 JPEG（base64 data URL 或 HTTP URL）
        uint8_t *jpeg_buf = NULL;
        size_t jpeg_len = 0;
        if (strncmp(url, "data:", 5) == 0) {
            // base64 data URL: data:image/jpeg;base64,xxx
            const char *b64 = strchr(url, ',');
            if (b64) {
                b64++;
                size_t b64_len = strlen(b64);
                size_t est = (b64_len / 4) * 3 + 4;
                jpeg_buf = (uint8_t *)heap_caps_malloc(est, MALLOC_CAP_SPIRAM | MALLOC_CAP_8BIT);
                if (jpeg_buf) {
                    int out_len = b64_decode(b64, jpeg_buf, est);
                    if (out_len > 0) {
                        jpeg_len = (size_t)out_len;
                    } else {
                        free(jpeg_buf);
                        jpeg_buf = NULL;
                    }
                }
            }
        } else {
            jpeg_buf = http_download_to_psram(url, &jpeg_len);
        }
        if (!jpeg_buf || jpeg_len == 0) {
            ESP_LOGW(TAG, "show_image: 图片下载失败（有文字则降级为文字页）");
        } else {
            ESP_LOGI(TAG, "show_image: 图片下载完成 (%zu bytes)", jpeg_len);
            // 2. 解码为 RGB565_LE
            pixels = jpeg_decode_to_rgb565(jpeg_buf, jpeg_len, &w, &h);
            free(jpeg_buf);
            if (!pixels || w <= 0 || h <= 0) {
                ESP_LOGW(TAG, "show_image: 图片解码失败");
                pixels = NULL;
            } else {
                ESP_LOGI(TAG, "show_image: 解码完成 %dx%d", w, h);
            }
        }
    }

    // 3. LVGL 渲染
    if (!lvgl_lock(300)) {
        ESP_LOGW(TAG, "show_image: LVGL 锁获取失败");
        if (pixels) free(pixels);
        cJSON_Delete(root);
        return;
    }

    // 先清除旧卡片/图片
    card_clear_objects();

    int scr_w = lv_display_get_horizontal_resolution(s_display);
    int scr_h = lv_display_get_vertical_resolution(s_display);

    if (pixels && w > 0 && h > 0) {
        show_image_data_t *d = (show_image_data_t *)malloc(sizeof(*d));
        if (d) {
            memset(d, 0, sizeof(*d));
            d->pixels = pixels;
            d->dsc.header.magic = LV_IMAGE_HEADER_MAGIC;
            d->dsc.header.cf = LV_COLOR_FORMAT_RGB565;
            d->dsc.header.w = (uint32_t)w;
            d->dsc.header.h = (uint32_t)h;
            d->dsc.header.stride = (uint32_t)(w * 2);
            d->dsc.data_size = (uint32_t)(w * h * 2);
            d->dsc.data = pixels;

            lv_obj_t *img = lv_image_create(lv_scr_act());
            lv_image_set_src(img, &d->dsc);
            // 等比缩放到屏幕内（zoom 256 = 100%）
            uint32_t zx = (uint32_t)(256 * scr_w / (w > 0 ? w : 1));
            uint32_t zy = (uint32_t)(256 * scr_h / (h > 0 ? h : 1));
            uint32_t z = zx < zy ? zx : zy;
            if (z < 256) {
                // 仅当图片超出屏幕时缩放；小图保持原始大小居中
                lv_image_set_scale_x(img, z);
                lv_image_set_scale_y(img, z);
            }
            lv_obj_center(img);
            lv_obj_add_event_cb(img, show_image_delete_cb, LV_EVENT_DELETE, d);
            card_track_obj(img);
            ESP_LOGI(TAG, "show_image 渲染图片完成: %dx%d", w, h);
        } else {
            free(pixels);
        }
    } else {
        // 无图（或图下载失败）：铺一层深色背景，作为纯文字页
        lv_obj_t *bg = lv_obj_create(lv_scr_act());
        lv_obj_remove_flag(bg, LV_OBJ_FLAG_SCROLLABLE);
        lv_obj_set_size(bg, scr_w, scr_h);
        lv_obj_set_pos(bg, 0, 0);
        lv_obj_set_style_bg_color(bg, card_color(bg_hex ? bg_hex : "0C0E12"), 0);
        lv_obj_set_style_bg_opa(bg, LV_OPA_COVER, 0);
        lv_obj_set_style_border_width(bg, 0, 0);
        lv_obj_set_style_radius(bg, 0, 0);
        lv_obj_set_style_pad_all(bg, 0, 0);
        card_track_obj(bg);
    }

    // 4. 文字栏：底部半透明黑条 + 中文 label（绘本每页的文字，自动换行）
    // 注意：不能用 LV_SIZE_CONTENT 高度 + flex + lv_obj_align 的组合——实测在
    // LVGL 9 上这种「自动高度的底部栏」会让布局/绘制每帧写坏内存，几秒后
    // wakenet 任务在 PSRAM 上 load access fault 崩溃重启（屏幕变空白）。
    // 改为固定高度、固定坐标（与已验证稳定的 show_card 简单卡片同源写法）。
    if (text && text[0]) {
        const int bar_h = 76;   // 3 行 16px 文字 + 上下 padding 8*2
        lv_obj_t *bar = lv_obj_create(lv_scr_act());
        lv_obj_remove_flag(bar, LV_OBJ_FLAG_SCROLLABLE);
        lv_obj_set_size(bar, scr_w, bar_h);
        lv_obj_set_pos(bar, 0, scr_h - bar_h);
        lv_obj_set_style_bg_color(bar, lv_color_make(0, 0, 0), 0);
        lv_obj_set_style_bg_opa(bar, 190, 0);
        lv_obj_set_style_border_width(bar, 0, 0);
        lv_obj_set_style_radius(bar, 0, 0);
        lv_obj_set_style_pad_all(bar, 8, 0);
        card_track_obj(bar);

        lv_obj_t *lbl = lv_label_create(bar);
        lv_obj_set_pos(lbl, 0, 0);
        lv_obj_set_width(lbl, scr_w - 16);
        lv_label_set_long_mode(lbl, LV_LABEL_LONG_WRAP);
        lv_obj_set_style_text_font(lbl, &font_puhui_16_4, 0);
        lv_obj_set_style_text_color(lbl, lv_color_white(), 0);
        lv_label_set_text(lbl, text);
        card_track_obj(lbl);
        ESP_LOGI(TAG, "show_image 文字栏渲染完成: '%s'", text);
    }

    cJSON_Delete(root);
    lvgl_unlock();
}

// ==================== 本地视频播放（firmware video_play） ====================
// 不下载、不每帧重建对象：JPEG 直接解码到轮换的 PSRAM 像素缓冲，
// 再刷新同一个 lv_image。三缓冲是为了让 LVGL 异步刷新上一帧时，
// 解码器不会覆盖它正在读的像素。
// 面板分辨率随板型走（1.54 寸 240x240 / 2.8 寸 240x320）。帧缓冲按最大一档
// （240x320 = 153600B）分配，两种板型都能整帧解码；实际显示尺寸用
// s_screen_width/height，片源比屏幕大时下面的等比缩放会缩到屏幕内。
#define VIDEO_MAX_PIXELS  (240 * 320)
#define VIDEO_BUF_BYTES   (VIDEO_MAX_PIXELS * 2)
#define VIDEO_BUF_COUNT 3

static lv_obj_t *s_video_img = NULL;
static lv_image_dsc_t s_video_dsc;
static uint8_t *s_video_bufs[VIDEO_BUF_COUNT] = {NULL, NULL, NULL};
static int s_video_buf_idx = 0;
static bool s_video_active = false;
static int s_video_last_w = 0;
static int s_video_last_h = 0;

// 把 JPEG 解码到调用方给的 RGB565 缓冲；比 jpeg_decode_to_rgb565 少一次
// 分配/拷贝，视频逐帧路径用这个。
// be=true 输出 RGB565_BE（屏幕字节序，直推用），false 输出 RGB565_LE（LVGL 用）。
static bool hw_jpeg_decode_rgb565(const uint8_t *in, size_t in_len, uint8_t *out,
                                  size_t out_cap, int *out_w, int *out_h, bool be);

static bool jpeg_decode_into_rgb565_ex(const uint8_t *jpeg_data, size_t jpeg_len,
                                       uint8_t *out, size_t out_cap,
                                       int *out_w, int *out_h, bool be)
{
    if (hw_jpeg_decode_rgb565(jpeg_data, jpeg_len, out, out_cap, out_w, out_h, be)) {
        return true;
    }
    jpeg_dec_config_t cfg = DEFAULT_JPEG_DEC_CONFIG();
    cfg.output_type = be ? JPEG_PIXEL_FORMAT_RGB565_BE : JPEG_PIXEL_FORMAT_RGB565_LE;

    jpeg_dec_handle_t dec = NULL;
    if (jpeg_dec_open(&cfg, &dec) != JPEG_ERR_OK) {
        return false;
    }
    jpeg_dec_io_t io = {};
    io.inbuf = (uint8_t *)jpeg_data;
    io.inbuf_len = (int)jpeg_len;

    jpeg_dec_header_info_t info = {};
    if (jpeg_dec_parse_header(dec, &io, &info) != JPEG_ERR_OK) {
        jpeg_dec_close(dec);
        return false;
    }
    int outbuf_len = 0;
    if (jpeg_dec_get_outbuf_len(dec, &outbuf_len) != JPEG_ERR_OK ||
        outbuf_len <= 0 || (size_t)outbuf_len > out_cap) {
        jpeg_dec_close(dec);
        return false;
    }
    io.outbuf = out;
    io.out_size = outbuf_len;
    bool ok = (jpeg_dec_process(dec, &io) == JPEG_ERR_OK);
    jpeg_dec_close(dec);
    if (ok) {
        *out_w = info.width;
        *out_h = info.height;
    }
    return ok;
}

static bool jpeg_decode_into_rgb565(const uint8_t *jpeg_data, size_t jpeg_len,
                                    uint8_t *out, size_t out_cap,
                                    int *out_w, int *out_h)
{
    return jpeg_decode_into_rgb565_ex(jpeg_data, jpeg_len, out, out_cap, out_w, out_h, false);
}

#if defined(SOC_JPEG_DECODE_SUPPORTED) && SOC_JPEG_DECODE_SUPPORTED
#include "driver/jpeg_decode.h"

/* 硬件 JPEG 解码（ESP32-S31 自带 JPEG 解码单元，SOC_JPEG_DECODE_SUPPORTED=1）。
   esp_new_jpeg 是纯软件实现（无 SIMD/汇编加速），实测 240x240 一帧 20~23ms；
   硬件解析一帧只要几毫秒，是网络/SD 两条播放路径共同的提速点。
   硬件引擎拿不到或单帧失败时返回 false，调用方自动退回软解，不影响任何现有功能。 */
static jpeg_decoder_handle_t s_hw_jdec = NULL;
/* 网络路径硬解会花屏，勿开（软解是用户确认能看的基线）。
   代码保留，留给以后单独评估（例如只给 SD 路径开、或换尺寸/换 stride 处理再试）。 */
static bool s_hw_jdec_dead = true;
static int8_t s_hw_verified = 0;   /* 0=未校验 1=通过 -1=判定不可用 */

/* 首帧自检：硬解出来的 RGB565 和软解逐像素比一遍。字节序/通道顺序搞错时
   两者差异会非常大，这里能自动发现并永久退回软解，不会把偏色/花屏带上屏。
   必须按各自的行距取像素：硬件输出按 16 像素对齐补边（200 宽 → 行距 208），
   软解输出是紧凑行距（=width）。原来当成两段等宽连续内存逐字节比，
   200x200 这种非 16 倍数宽度的帧第一行之后就全部错位，被误判成"硬解不一致"
   而永久退回软解（实测日志：硬件 JPEG 首帧自检: 不一致，退回软解）。 */
static bool hw_output_sane(const uint8_t *hw, size_t hw_stride_px,
                           const uint8_t *sw, size_t sw_stride_px,
                           int w, int h)
{
    if (w <= 0 || h <= 0) return false;
    size_t total = (size_t)w * h;
    size_t step = total / 512;
    if (step == 0) step = 1;
    size_t bad = 0, checked = 0;
    for (size_t i = 0; i < total; i += step) {
        const uint8_t *a = hw + ((i / (size_t)w) * hw_stride_px + (i % (size_t)w)) * 2;
        const uint8_t *b = sw + ((i / (size_t)w) * sw_stride_px + (i % (size_t)w)) * 2;
        int dr = abs(((a[0] >> 3) & 0x1F) - ((b[0] >> 3) & 0x1F));
        int dg = abs((((a[0] & 0x07) << 3) | (a[1] >> 5)) -
                     (((b[0] & 0x07) << 3) | (b[1] >> 5)));
        int db = abs((a[1] & 0x1F) - (b[1] & 0x1F));
        checked++;
        if (dr > 8 || dg > 12 || db > 8) bad++;
    }
    return checked > 0 && (bad * 100 / checked) < 5;   /* 允许 5% 误差像素 */
}

static int s_hw_stride_px = 0;   // 最近一次解码输出的行距（像素），0=按紧凑处理
/* 每次直推开始时重置：硬解失败原因最多打 3 条，避免每帧刷屏；
   解码路径计数（硬解/软解各多少帧）在直推结束时汇总打印，用来确认
   "16 对齐尺寸是否真的被硬件接手"。 */
static int s_hw_diag_left = 0;
static int s_vd_hw_cnt = 0;
static int s_vd_sw_cnt = 0;

#define HW_DIAG(...) do { if (s_hw_diag_left > 0) { s_hw_diag_left--; ESP_LOGW("eeui", __VA_ARGS__); } } while (0)

static bool hw_jpeg_decode_rgb565(const uint8_t *in, size_t in_len,
                                  uint8_t *out, size_t out_cap,
                                  int *out_w, int *out_h, bool be)
{
    s_hw_stride_px = 0;   // 默认按紧凑行距；成功时改成实际对齐行距
    if (s_hw_jdec_dead) return false;
    if (s_hw_jdec == NULL) {
        jpeg_decode_engine_cfg_t eng = {};
        eng.intr_priority = 0;
        eng.timeout_ms = 200;          /* 单帧上限，远大于实际耗时 */
        if (jpeg_new_decoder_engine(&eng, &s_hw_jdec) != ESP_OK || s_hw_jdec == NULL) {
            s_hw_jdec = NULL;
            s_hw_jdec_dead = true;
            ESP_LOGW("eeui", "硬件 JPEG 解码引擎不可用，退回软解");
            return false;
        }
        ESP_LOGI("eeui", "硬件 JPEG 解码引擎已启用");
    }
    jpeg_decode_picture_info_t pic = {};
    esp_err_t ierr = jpeg_decoder_get_info(in, (uint32_t)in_len, &pic);
    if (ierr != ESP_OK) {
        HW_DIAG("硬解失败@get_info: err=%d jpeg=%uB", (int)ierr, (unsigned)in_len);
        return false;
    }
    /* YUV420/422 的输出按 16 像素对齐补边，缓冲要按对齐后的尺寸算 */
    uint32_t bw = (pic.width + 15u) & ~15u;
    uint32_t bh = (pic.height + 15u) & ~15u;
    uint32_t need = bw * bh * 2u;
    if ((size_t)need > out_cap) {
        HW_DIAG("硬解失败@容量: 帧 %ux%u 对齐 %ux%u 需 %uB > 缓冲 %dB",
                (unsigned)pic.width, (unsigned)pic.height,
                (unsigned)bw, (unsigned)bh, (unsigned)need, (int)out_cap);
        return false;
    }
    /* 输出缓冲真实行距 = 对齐后的 bw（不是 width）。取帧的代码必须按这个
       行距取行首，否则 160x90 这类宽不是 16 倍数的帧会逐行错位（斜纹/剪切）。 */
    s_hw_stride_px = (int)bw;

    jpeg_decode_cfg_t dcfg = {};
    dcfg.output_format = JPEG_DECODE_OUT_FORMAT_RGB565;
    dcfg.rgb_order = JPEG_DEC_RGB_ELEMENT_ORDER_BGR;
    dcfg.conv_std = JPEG_YUV_RGB_CONV_STD_BT601;
    uint32_t out_size = 0;
    esp_err_t perr = jpeg_decoder_process(s_hw_jdec, &dcfg, in, (uint32_t)in_len, out, need,
                                          &out_size);
    if (perr != ESP_OK || out_size == 0) {
        HW_DIAG("硬解失败@process: err=%d out=%uB 帧 %ux%u 对齐 %ux%u 需 %uB",
                (int)perr, (unsigned)out_size, (unsigned)pic.width, (unsigned)pic.height,
                (unsigned)bw, (unsigned)bh, (unsigned)need);
        return false;
    }
    /* 面板要 RGB565_BE：硬件出来是 16 位小端，这里按 32 位整体交换高低字节 */
    if (be) {
        uint32_t *p = (uint32_t *)out;
        size_t n = out_size / 4;
        for (size_t i = 0; i < n; i++) {
            uint32_t v = p[i];
            p[i] = ((v & 0x00FF00FFu) << 8) | ((v & 0xFF00FF00u) >> 8);
        }
        size_t tail = out_size / 2 - n * 2;   /* 剩余 1 个像素（奇数像素） */
        if (tail) {
            uint8_t *b = out + out_size - 2;
            uint8_t t = b[0]; b[0] = b[1]; b[1] = t;
        }
    }
    if (out_w) *out_w = (int)pic.width;
    if (out_h) *out_h = (int)pic.height;

    /* 第一次成功解码后做一次软解比对，确认颜色/字节序没搞反 */
    if (s_hw_verified == 0) {
        size_t bytes = (size_t)out_size;
        uint8_t *ref = (uint8_t *)heap_caps_malloc(bytes, MALLOC_CAP_SPIRAM | MALLOC_CAP_8BIT);
        if (ref) {
            jpeg_dec_config_t scfg = DEFAULT_JPEG_DEC_CONFIG();
            scfg.output_type = be ? JPEG_PIXEL_FORMAT_RGB565_BE : JPEG_PIXEL_FORMAT_RGB565_LE;
            jpeg_dec_handle_t sdec = NULL;
            bool ok = false;
            if (jpeg_dec_open(&scfg, &sdec) == JPEG_ERR_OK) {
                jpeg_dec_io_t io = {};
                io.inbuf = (uint8_t *)in;
                io.inbuf_len = (int)in_len;
                jpeg_dec_header_info_t si = {};
                if (jpeg_dec_parse_header(sdec, &io, &si) == JPEG_ERR_OK) {
                    int olen = 0;
                    if (jpeg_dec_get_outbuf_len(sdec, &olen) == JPEG_ERR_OK &&
                        olen > 0 && (size_t)olen <= bytes) {
                        io.outbuf = ref;
                        io.out_size = olen;
                        ok = (jpeg_dec_process(sdec, &io) == JPEG_ERR_OK);
                    }
                }
                jpeg_dec_close(sdec);
            }
            if (ok) {
                s_hw_verified = hw_output_sane(out, (size_t)bw, ref, (size_t)pic.width,
                                               (int)pic.width, (int)pic.height) ? 1 : -1;
                ESP_LOGW("eeui", "硬件 JPEG 首帧自检: %s（帧 %ux%u，硬解行距 %u）",
                         s_hw_verified > 0 ? "通过" : "不一致，退回软解",
                         (unsigned)pic.width, (unsigned)pic.height, (unsigned)bw);
            }
            free(ref);
        } else {
            s_hw_verified = 1;   /* 分配不到比对缓冲：信硬解，别每帧都试 */
        }
        if (s_hw_verified < 0) {
            s_hw_jdec_dead = true;
            return false;
        }
    }
    s_vd_hw_cnt++;
    return true;
}
#else
static bool hw_jpeg_decode_rgb565(const uint8_t *, size_t, uint8_t *, size_t,
                                  int *, int *, bool) { return false; }
#endif

/* 复用解码器句柄：jpeg_dec_open 每帧都要分配/初始化一份解码器状态（内部堆），
   视频逐帧路径上这笔开销不小。这里把句柄留着，失败时才重建一次。 */
static bool jpeg_decode_reuse(jpeg_dec_handle_t *handle, const uint8_t *jpeg_data, size_t jpeg_len,
                              uint8_t *out, size_t out_cap, int *out_w, int *out_h, bool be)
{
    if (hw_jpeg_decode_rgb565(jpeg_data, jpeg_len, out, out_cap, out_w, out_h, be)) {
        return true;
    }
    s_hw_stride_px = 0;   // 软解输出是紧凑行距（行距=width）
    s_vd_sw_cnt++;
    static int s_hw_fail_logged = 0;
    if (s_hw_fail_logged < 3) {
        s_hw_fail_logged++;
        ESP_LOGW(TAG, "硬解未接手，走软解（jpeg=%uB，输出缓冲 %dB）",
                 (unsigned)jpeg_len, (int)out_cap);
    }
    for (int attempt = 0; attempt < 2; attempt++) {
        if (*handle == NULL) {
            jpeg_dec_config_t cfg = DEFAULT_JPEG_DEC_CONFIG();
            cfg.output_type = be ? JPEG_PIXEL_FORMAT_RGB565_BE : JPEG_PIXEL_FORMAT_RGB565_LE;
            if (jpeg_dec_open(&cfg, handle) != JPEG_ERR_OK) {
                *handle = NULL;
                return false;
            }
        }
        jpeg_dec_io_t io = {};
        io.inbuf = (uint8_t *)jpeg_data;
        io.inbuf_len = (int)jpeg_len;
        jpeg_dec_header_info_t info = {};
        int perr = jpeg_dec_parse_header(*handle, &io, &info);
        int gerr = -1, xerr = -1, outbuf_len = 0;
        if (perr == JPEG_ERR_OK) {
            gerr = jpeg_dec_get_outbuf_len(*handle, &outbuf_len);
            if (gerr == JPEG_ERR_OK && outbuf_len > 0 && (size_t)outbuf_len <= out_cap) {
                io.outbuf = out;
                io.out_size = outbuf_len;
                xerr = jpeg_dec_process(*handle, &io);
                if (xerr == JPEG_ERR_OK) {
                    *out_w = info.width;
                    *out_h = info.height;
                    return true;
                }
            }
        }
        static int s_fail_logged = 0;
        if (s_fail_logged < 6) {
            s_fail_logged++;
            ESP_LOGW(TAG, "软解失败: parse=%d getbuf=%d process=%d | %dx%d need=%d cap=%d jpeg=%uB",
                     perr, gerr, xerr, (int)info.width, (int)info.height,
                     outbuf_len, (int)out_cap, (unsigned)jpeg_len);
        }
        /* 句柄卡在坏状态（或帧本身坏了）：丢掉重建，第二次还失败就认输 */
        jpeg_dec_close(*handle);
        *handle = NULL;
    }
    return false;
}

extern "C" esp_err_t eeui_port_video_begin(void)
{
    if (!s_lvgl_mutex || s_display == NULL) return ESP_ERR_INVALID_STATE;  // 无屏板型
    if (s_video_img) eeui_port_video_end();

    for (int i = 0; i < VIDEO_BUF_COUNT; i++) {
        s_video_bufs[i] = (uint8_t *)heap_caps_aligned_calloc(
            16, 1, VIDEO_BUF_BYTES, MALLOC_CAP_SPIRAM | MALLOC_CAP_8BIT);
        if (!s_video_bufs[i]) {
            ESP_LOGE(TAG, "video: 像素缓冲分配失败 (%d bytes)", VIDEO_BUF_BYTES);
            for (int j = 0; j < i; j++) {
                free(s_video_bufs[j]);
                s_video_bufs[j] = NULL;
            }
            return ESP_ERR_NO_MEM;
        }
    }

    // 先把后台 UI 整体隐藏，再创建视频图层，避免表情/字幕/菜单透出来
    eeui_port_set_ui_suspended(true);
    if (!lvgl_lock(500)) {
        for (int i = 0; i < VIDEO_BUF_COUNT; i++) {
            free(s_video_bufs[i]);
            s_video_bufs[i] = NULL;
        }
        eeui_port_set_ui_suspended(false);
        return ESP_ERR_TIMEOUT;
    }

    card_clear_objects();
    memset(&s_video_dsc, 0, sizeof(s_video_dsc));
    s_video_dsc.header.magic = LV_IMAGE_HEADER_MAGIC;
    s_video_dsc.header.cf = LV_COLOR_FORMAT_RGB565;
    s_video_dsc.header.w = (uint32_t)s_screen_width;
    s_video_dsc.header.h = (uint32_t)s_screen_height;
    s_video_dsc.header.stride = (uint32_t)(s_screen_width * 2);
    s_video_dsc.data_size = VIDEO_BUF_BYTES;
    s_video_dsc.data = s_video_bufs[0];

    s_video_img = lv_image_create(lv_scr_act());
    lv_obj_remove_flag(s_video_img, LV_OBJ_FLAG_SCROLLABLE);
    lv_image_set_src(s_video_img, &s_video_dsc);
    lv_obj_center(s_video_img);
    lv_obj_invalidate(s_video_img);
    lvgl_unlock();

    s_video_buf_idx = 0;
    s_video_last_w = s_screen_width;
    s_video_last_h = s_screen_height;
    s_video_active = true;
    ESP_LOGI(TAG, "video: 渲染层就绪，%d 个 %d 字节 PSRAM 缓冲", VIDEO_BUF_COUNT, VIDEO_BUF_BYTES);
    return ESP_OK;
}

extern "C" esp_err_t eeui_port_video_frame(const uint8_t *jpeg_data, size_t jpeg_len)
{
    if (!s_video_active || !s_video_img || !jpeg_data || jpeg_len == 0) {
        return ESP_ERR_INVALID_STATE;
    }

    int idx = (s_video_buf_idx + 1) % VIDEO_BUF_COUNT;
    int w = 0, h = 0;
    if (!jpeg_decode_into_rgb565(jpeg_data, jpeg_len, s_video_bufs[idx],
                                 VIDEO_BUF_BYTES, &w, &h)) {
        ESP_LOGW(TAG, "video: 帧解码失败 (%u bytes)", (unsigned)jpeg_len);
        return ESP_FAIL;
    }

    if (!lvgl_lock(200)) {
        return ESP_ERR_TIMEOUT;
    }
    s_video_dsc.header.w = (uint32_t)w;
    s_video_dsc.header.h = (uint32_t)h;
    s_video_dsc.header.stride = (uint32_t)(w * 2);
    s_video_dsc.data_size = (uint32_t)(w * h * 2);
    s_video_dsc.data = s_video_bufs[idx];
    lv_image_set_src(s_video_img, &s_video_dsc);
    if (w != s_video_last_w || h != s_video_last_h) {
        lv_obj_center(s_video_img);
        s_video_last_w = w;
        s_video_last_h = h;
    }
    lv_obj_invalidate(s_video_img);
    lvgl_unlock();

    s_video_buf_idx = idx;
    return ESP_OK;
}

extern "C" void eeui_port_video_end(void)
{
    if (s_video_direct) {          // 直推模式复用同一套生命周期
        eeui_port_video_direct_end();
        return;
    }
    if (s_video_img && s_lvgl_mutex) {
        for (int retry = 0; retry < 3; retry++) {
            if (lvgl_lock(300)) {
                lv_obj_delete(s_video_img);
                s_video_img = NULL;
                lvgl_unlock();
                break;
            }
            vTaskDelay(pdMS_TO_TICKS(20));
        }
    }
    for (int i = 0; i < VIDEO_BUF_COUNT; i++) {
        if (s_video_bufs[i]) {
            free(s_video_bufs[i]);
            s_video_bufs[i] = NULL;
        }
    }
    s_video_buf_idx = 0;
    s_video_last_w = 0;
    s_video_last_h = 0;
    s_video_active = false;
    // 视频图层删掉后再恢复后台 UI；顺序反了会把恢复出来的对象盖在视频上
    eeui_port_set_ui_suspended(false);
}

extern "C" bool eeui_port_video_active(void)
{
    return s_video_active;
}

// ==================== 视频直推帧（绕开 LVGL，直接 draw_bitmap） ====================
/* 为什么能更快：
 *   老路径每帧要经过 lv_image → 脏区合并 → 12 个条带（20 行）逐带重绘 →
 *   每带 lv_draw_sw_rgb565_swap + draw_bitmap，LVGL 任务实测单帧 41~51ms，
 *   而 SPI 理论只要 115200B*8/80MHz = 11.5ms。也就是说时间全花在合成/分块上。
 *   直推路径把整帧当成一笔 DMA 传输，合成开销为 0，只剩下
 *   max(JPEG 解码, SPI 传输)，SPI 带宽（11.5ms/帧 ≈ 86fps）就是硬件天花板。
 *
 * 三缓冲的必要性：DMA 读 PSRAM 是异步的，解码下一帧时上一帧可能仍在发送。
 * 轮换三块并限制最多 2 帧在途，保证"要写的那块"上一次传输一定已经结束。 */
#define VIDEO_DIRECT_BUF_COUNT 3
static uint8_t *s_vd_bufs[VIDEO_DIRECT_BUF_COUNT] = {NULL, NULL, NULL};
static int s_vd_idx = 0;       // 最近一次提交的缓冲下标
static uint16_t *s_vd_scale[VIDEO_DIRECT_BUF_COUNT] = {NULL, NULL, NULL};   // 每槽一块放大缓冲，跟帧轮转一起受 DMA 保护
static uint16_t *s_vd_rot[VIDEO_DIRECT_BUF_COUNT] = {NULL, NULL, NULL};     // 每槽一块转置缓冲（竖屏 240x320，仅旋屏板型用）
static int s_vd_pending = 0;   // 在途 DMA 帧数（仅视频任务读写）
static jpeg_dec_handle_t s_vd_dec = NULL;   // 复用的 JPEG 解码器（RGB565_BE）
/* 一次性证据（每场前 2 帧）：把「收到的 JPEG → 解码出的 RGB565 → 转置结果」各
   dump 一点到串口，用来把"满屏雪花"定位在"源数据就是垃圾"还是"送显环节坏了"。
   判据：邻像素差均值 —— 自然画面每个通道只有几级（几十~几百的 16bit 差值），
   纯噪声会顶到上千；SD 卡 AVI 走同一个函数，播一次 SD 片源就能拿到正常值对照。 */
static int s_vd_dump_left = 0;
/* 一次性汇总日志：本场第一帧的「帧尺寸 / 画布 / 缩放结果」，
   帧与画布一致（320x240 片源塞 320x240 屏）时也要打出来，否则没法从日志判断
   到底是"没缩放"还是"缩放算错了"。 */
static bool s_vd_scale_logged = false;

static void vd_dump_evidence(const uint8_t *jpeg, size_t jlen,
                             const uint16_t *pix, int stride, int w, int h)
{
    if (!pix || w <= 0 || h <= 0) return;
    uint64_t sum = 0, dsum = 0;
    uint32_t n = 0, dn = 0;
    uint16_t vmin = 0xFFFF, vmax = 0;
    for (int y = 0; y < h; y += 8) {
        const uint16_t *row = pix + (size_t)y * (size_t)stride;
        for (int x = 0; x < w; x += 4) {
            uint16_t v = row[x];
            uint16_t u = (x + 4 < w) ? row[x + 4] : v;
            sum += (uint64_t)(v >> 11) + ((v >> 5) & 0x3F) + (v & 0x1F);
            n += 3;
            if (v < vmin) vmin = v;
            if (v > vmax) vmax = v;
            int dr = abs((int)((v >> 11) & 0x1F) - (int)((u >> 11) & 0x1F));
            int dg = abs((int)((v >> 5) & 0x3F) - (int)((u >> 5) & 0x3F));
            int db = abs((int)(v & 0x1F) - (int)(u & 0x1F));
            dsum += (uint64_t)(dr + dg + db);
            dn += 3;
        }
    }
    ESP_LOGW(TAG, "dump(直推): jpeg %uB 首4=%02x%02x%02x%02x 尾2=%02x%02x | "
                  "解码 %dx%d stride %d 通道均值=%u/63 邻差均值=%u/63 最小=%04X 最大=%04X",
             (unsigned)jlen,
             jpeg ? jpeg[0] : 0, jpeg ? jpeg[1] : 0, jpeg ? jpeg[2] : 0, jpeg ? jpeg[3] : 0,
             (jlen > 2) ? jpeg[jlen - 2] : 0, (jlen > 1) ? jpeg[jlen - 1] : 0,
             w, h, stride,
             (unsigned)(n ? sum / n : 0),
             (unsigned)(dn ? dsum / dn : 0),
             (unsigned)vmin, (unsigned)vmax);
}

/* ==================== 画面 OSD：右上角实时帧率 ====================
   直推路径每帧都是一块全新的 RGB565 缓冲，所以 OSD 必须"每帧贴一次、每秒重排一次"：
     - 文本（14.8fps 跳1 丢0）每秒按最近 1 秒实际上屏帧数重排一次，结果放在
       s_osd_sprite（PSRAM，OSD_W x OSD_H），重排只发生在这一秒的第一帧；
     - 每帧只把这块 sprite 贴进帧缓冲右上角（顺手备份被盖住的原始像素，
       暂停时用 s_osd_backup 原样推回去，屏幕上不留数字残影）。
   不碰解码/缩放/转置/推屏：贴图发生在所有变换之后、draw_bitmap 之前，坐标就是
   最终屏坐标（横屏板型此时已转置成 240x320，取右上角即为屏右上角）。 */
#ifndef VIDEO_FPS_OSD
#define VIDEO_FPS_OSD 1
#endif

#if VIDEO_FPS_OSD
#define OSD_W 176           /* 整块 OSD 宽：14.8fps(7x12) + 跳xx + 丢xx，留边 */
#define OSD_H 20            /* 16 行点阵 + 上下各 2 像素边 */
#define OSD_PAD_X 2
#define OSD_PAD_Y 2
#define OSD_CHAR_W 12       /* 数字/字母点阵宽（高 16） */
#define OSD_CJK_W 16
#define OSD_SPACE_W 4
#define OSD_MARGIN_X 4      /* 距内容区右边 4 像素 */
#define OSD_MARGIN_Y 6      /* 距内容区顶边 6 像素（避开片源自带的上黑边观感） */
#define OSD_C_BG 0x0000     /* 已改为透明叠加，这里只给描边当底色 */
#define OSD_C_FPS 0xFFFF    /* 帧率：白 */
#define OSD_C_CNT 0xFFE0    /* 跳/丢：黄，和帧率区分开 */
#define OSD_C_EDGE 0x0000   /* 字形描边：黑，保证亮画面/白底上可读 */
#define OSD_A_TEXT 192      /* 字混合权重 75% */
#define OSD_A_EDGE 102      /* 描边混合权重 40%（原来 69%，太厚像自带底板） */
/* sprite 是逐像素标记（0=透明 1=描边 2=白字 3=黄字），不是颜色，见 osd_blit() */
#define OSD_TAG_EDGE 1
#define OSD_TAG_FPS  2
#define OSD_TAG_CNT  3

/* 12x16 ASCII（Consolas Bold 18px 渲染后居中裁到 12x16 再阈值化）：
   顺序 = '0'..'9' '.' 'f' 'p' 's'。bit (11-x) 为 1 表示该像素点亮。 */
static const uint16_t k_osd_font12[][16] = {
    { 0x0000, 0x0000, 0x00F0, 0x01F8, 0x038C, 0x031C, 0x033C, 0x036C, 0x03CC, 0x030C, 0x031C, 0x01F8, 0x00F0, 0x0000, 0x0000, 0x0000 },   /* 0 */
    { 0x0000, 0x0000, 0x00E0, 0x03E0, 0x0160, 0x0060, 0x0060, 0x0060, 0x0060, 0x0060, 0x0060, 0x03FC, 0x03FC, 0x0000, 0x0000, 0x0000 },   /* 1 */
    { 0x0000, 0x0000, 0x00F0, 0x03F8, 0x0118, 0x0018, 0x0018, 0x0038, 0x0070, 0x00E0, 0x01C0, 0x03FC, 0x03FC, 0x0000, 0x0000, 0x0000 },   /* 2 */
    { 0x0000, 0x0000, 0x01F0, 0x01F8, 0x0018, 0x0018, 0x00F0, 0x00F8, 0x001C, 0x000C, 0x001C, 0x03F8, 0x03E0, 0x0000, 0x0000, 0x0000 },   /* 3 */
    { 0x0000, 0x0000, 0x0038, 0x0078, 0x00F8, 0x00D8, 0x0198, 0x0318, 0x0318, 0x07FC, 0x07FC, 0x0018, 0x0018, 0x0000, 0x0000, 0x0000 },   /* 4 */
    { 0x0000, 0x0000, 0x01F8, 0x01F8, 0x0100, 0x0100, 0x01F0, 0x01F8, 0x001C, 0x000C, 0x0018, 0x01F8, 0x01E0, 0x0000, 0x0000, 0x0000 },   /* 5 */
    { 0x0000, 0x0000, 0x0078, 0x00F8, 0x0180, 0x0300, 0x0370, 0x03FC, 0x038C, 0x030C, 0x038C, 0x01F8, 0x00F0, 0x0000, 0x0000, 0x0000 },   /* 6 */
    { 0x0000, 0x0000, 0x03FC, 0x03FC, 0x0018, 0x0018, 0x0030, 0x0030, 0x0060, 0x0060, 0x00C0, 0x00C0, 0x0180, 0x0000, 0x0000, 0x0000 },   /* 7 */
    { 0x0000, 0x0000, 0x00F0, 0x01F8, 0x030C, 0x0318, 0x01F8, 0x00F0, 0x0198, 0x030C, 0x030C, 0x03F8, 0x00F0, 0x0000, 0x0000, 0x0000 },   /* 8 */
    { 0x0000, 0x0000, 0x00F0, 0x01F8, 0x0318, 0x030C, 0x030C, 0x03FC, 0x00EC, 0x000C, 0x0018, 0x03F0, 0x03C0, 0x0000, 0x0000, 0x0000 },   /* 9 */
    { 0x0000, 0x0000, 0x0000, 0x0000, 0x0000, 0x0000, 0x0060, 0x00E0, 0x0060, 0x0000, 0x0000, 0x0000, 0x0000, 0x0000, 0x0000, 0x0000 },   /* . */
    { 0x0000, 0x003C, 0x007C, 0x0060, 0x00C0, 0x00C0, 0x03FC, 0x03FC, 0x00C0, 0x00C0, 0x00C0, 0x00C0, 0x00C0, 0x00C0, 0x0000, 0x0000 },   /* f */
    { 0x0000, 0x0370, 0x03F8, 0x038C, 0x030C, 0x030C, 0x030C, 0x031C, 0x03F8, 0x03F0, 0x0300, 0x0300, 0x0300, 0x0300, 0x0000, 0x0000 },   /* p */
    { 0x0000, 0x0000, 0x0000, 0x00F0, 0x01F8, 0x0188, 0x01C0, 0x00F0, 0x0038, 0x0018, 0x01F8, 0x00F0, 0x0000, 0x0000, 0x0000, 0x0000 },   /* s */
};

/* 16x16 中文（SimSun 8 倍超采样降采样后阈值化）：顺序 = 跳, 丢 */
static const uint16_t k_osd_font16[][16] = {
    { 0x0000, 0x64D0, 0x64D0, 0x64D4, 0x6754, 0x7DD8, 0x11D0, 0x10D0, 0x5DDC, 0x53D6, 0x50D0, 0x5890, 0x7992, 0x631E, 0x020C, 0x0000 },   /* 跳 */
    { 0x0000, 0x0078, 0x1FC0, 0x0180, 0x0188, 0x1DB8, 0x0180, 0x0180, 0x7FFE, 0x0180, 0x0300, 0x0600, 0x0C18, 0x1BFC, 0x1F04, 0x0000 },   /* 丢 */
};

static uint8_t *s_osd_sprite = NULL;    /* PSRAM：当前这张标记图（每秒重排） */
static uint16_t *s_osd_backup = NULL;   /* PSRAM：被 OSD 盖住的原始像素（暂停还原用） */
static uint16_t *s_osd_scratch = NULL;  /* PSRAM：还原时把 backup 转成面板方向 */
static bool s_osd_on = true;            /* 运行期开关（默认开） */
static int s_osd_fed_fps_x10 = -1;      /* 调用方喂的帧率（-1=没喂，用内部计数） */
static uint32_t s_osd_frames = 0;       /* 本秒实际上屏帧数 */
static uint32_t s_osd_skip = 0;         /* 本秒跳帧（调用方喂） */
static uint32_t s_osd_drop = 0;         /* 本秒丢帧（调用方喂） */
static int64_t s_osd_t0 = 0;            /* 本秒起点（µs），0=还没开始计 */
static int s_osd_last_sx = -1;          /* 最近一次贴图位置（画面坐标，转置前） */
static int s_osd_last_sy = -1;
static int s_osd_render_us = 0;         /* 文本重排耗时 */
static int s_osd_blit_us = 0;           /* 每帧贴图耗时 */
static int s_osd_check_n = 0;           /* 自检节拍（每 2 帧比对一次） */
static bool s_osd_first_log = false;    /* 本场是否已打印"首帧已显示" */
static int s_osd_cur_fps_x10 = 0;       /* 当前 sprite 上的帧率（用于首帧日志） */
/* 混合查表：s_osd_lut[标签][0..31]=R 结果, [32..95]=G, [96..127]=B。
   字色和权重是固定的，按"原像素通道值"查表比每像素做乘法快一倍多。 */
static uint8_t s_osd_lut[4][128];

static const uint16_t *osd_glyph12(char c)
{
    if (c >= '0' && c <= '9') return k_osd_font12[c - '0'];
    switch (c) {
        case '.': return k_osd_font12[10];
        case 'f': return k_osd_font12[11];
        case 'p': return k_osd_font12[12];
        case 's': return k_osd_font12[13];
        default:  return NULL;
    }
}

/* OSD 是一张"透明贴片"：sprite 里存的是逐像素标记，不是颜色——
   0=透明（原像素不动），1=描边，2=白字，3=黄字。每帧只对非 0 的像素做混合，
   所以画面上不会出现黑底板/黑带。 */
static void osd_put_glyph(uint8_t *dst, int stride, int x, int y,
                          const uint16_t *rows, int w, uint8_t tag)
{
    if (x < 0 || y < 0 || x + w > OSD_W || y + 16 > OSD_H) return;
    for (int r = 0; r < 16; r++) {
        uint16_t bits = rows[r];
        if (!bits) continue;
        uint8_t *d = dst + (size_t)(y + r) * stride + x;
        for (int c = 0; c < w; c++) {
            if (bits & (uint16_t)(1u << (w - 1 - c))) d[c] = tag;
        }
    }
}

static int osd_put_text(uint8_t *dst, int stride, int x, int y, const char *s, uint8_t tag)
{
    for (; *s; s++) {
        const uint16_t *g = osd_glyph12(*s);
        if (g) {
            osd_put_glyph(dst, stride, x, y, g, OSD_CHAR_W, tag);
            x += OSD_CHAR_W;
        } else {
            x += OSD_SPACE_W;
        }
    }
    return x;
}

/* 每秒一次：按 fps/跳/丢 重排这张"标记图"，并给字形扩 1px 描边
   （白底/亮画面上靠描边保证可读；描边只在秒边界算一次，不进每帧开销） */
static void osd_render(int fps_x10, uint32_t skip, uint32_t drop)
{
    if (!s_osd_sprite) return;
    int64_t t0 = esp_timer_get_time();
    /* 先刷混合查表（每个标签一张 5/6/5 通道表） */
    for (int t = 1; t <= 3; t++) {
        uint16_t c = (t == OSD_TAG_EDGE) ? OSD_C_EDGE
                   : (t == OSD_TAG_CNT) ? OSD_C_CNT : OSD_C_FPS;
        int a = (t == OSD_TAG_EDGE) ? OSD_A_EDGE : OSD_A_TEXT;
        for (int i = 0; i < 32; i++) {
            s_osd_lut[t][i] = (uint8_t)((i * (256 - a) + (int)((c >> 11) & 0x1F) * a) >> 8);
            s_osd_lut[t][96 + i] = (uint8_t)((i * (256 - a) + (int)(c & 0x1F) * a) >> 8);
        }
        for (int i = 0; i < 64; i++) {
            s_osd_lut[t][32 + i] = (uint8_t)((i * (256 - a) + (int)((c >> 5) & 0x3F) * a) >> 8);
        }
    }
    memset(s_osd_sprite, 0, (size_t)OSD_W * OSD_H);
    char buf[16];
    if (fps_x10 < 0) fps_x10 = 0;
    if (fps_x10 > 999) fps_x10 = 999;
    s_osd_cur_fps_x10 = fps_x10;
    snprintf(buf, sizeof(buf), "%d.%dfps", fps_x10 / 10, fps_x10 % 10);
    int x = OSD_PAD_X;
    x = osd_put_text(s_osd_sprite, OSD_W, x, OSD_PAD_Y, buf, OSD_TAG_FPS);
    x += OSD_SPACE_W;
    osd_put_glyph(s_osd_sprite, OSD_W, x, OSD_PAD_Y, k_osd_font16[0], OSD_CJK_W, OSD_TAG_CNT);
    x += OSD_CJK_W;
    snprintf(buf, sizeof(buf), "%u", (unsigned)(skip > 99 ? 99 : skip));
    x = osd_put_text(s_osd_sprite, OSD_W, x, OSD_PAD_Y, buf, OSD_TAG_CNT);
    x += OSD_SPACE_W;
    osd_put_glyph(s_osd_sprite, OSD_W, x, OSD_PAD_Y, k_osd_font16[1], OSD_CJK_W, OSD_TAG_CNT);
    x += OSD_CJK_W;
    snprintf(buf, sizeof(buf), "%u", (unsigned)(drop > 99 ? 99 : drop));
    osd_put_text(s_osd_sprite, OSD_W, x, OSD_PAD_Y, buf, OSD_TAG_CNT);

    /* 描边：只给笔画像素的上/下/左/右补 1（4 邻域）。用 8 邻域时粗笔画之间
       的缝会被描边填满，整块 176x20 变成一条暗底——这正是"文字自带底板"的来源。 */
    static const int8_t ddx[4] = { 1, -1, 0, 0 };
    static const int8_t ddy[4] = { 0, 0, 1, -1 };
    /* 只从"字"像素扩描边：判断条件必须是 2/3，不能是"非 0"——描边本身也是非 0，
       按非 0 判断会让描边把自己当地的再描一圈，整块 OSD 被涂满（就是暗底带）。 */
    for (int y = 0; y < OSD_H; y++) {
        for (int xx = 0; xx < OSD_W; xx++) {
            uint8_t t = s_osd_sprite[(size_t)y * OSD_W + xx];
            if (t != OSD_TAG_FPS && t != OSD_TAG_CNT) continue;
            for (int k = 0; k < 4; k++) {
                int yy = y + ddy[k];
                int x2 = xx + ddx[k];
                if (yy < 0 || yy >= OSD_H || x2 < 0 || x2 >= OSD_W) continue;
                uint8_t *p = s_osd_sprite + (size_t)yy * OSD_W + x2;
                if (*p == 0) *p = OSD_TAG_EDGE;
            }
        }
    }
    s_osd_render_us = (int)(esp_timer_get_time() - t0);
}

/* 自检：叠加前（s_osd_backup）与叠加后（帧缓冲）逐像素比对。
   "差异像素数"必须等于"墨迹像素数（字+描边）"；差异 bbox 就是实际画上去的
   范围——若它比文字墨迹外框大，说明还有底色或越界绘制。每 2 帧打一条。 */
static void osd_selfcheck(uint16_t *pix, int stride_px, int ox, int oy)
{
    int ink = 0, diff = 0, stray = 0;
    int minx = 1 << 20, miny = 1 << 20, maxx = -1, maxy = -1;
    int ink_minx = 1 << 20, ink_miny = 1 << 20, ink_maxx = -1, ink_maxy = -1;
    for (int y = 0; y < OSD_H; y++) {
        const uint16_t *d = pix + (size_t)(oy + y) * stride_px + ox;
        const uint16_t *bk = s_osd_backup + (size_t)y * OSD_W;
        const uint8_t *tag = s_osd_sprite + (size_t)y * OSD_W;
        for (int x = 0; x < OSD_W; x++) {
            if (tag[x]) {
                ink++;
                if (x < ink_minx) ink_minx = x;
                if (x > ink_maxx) ink_maxx = x;
                if (y < ink_miny) ink_miny = y;
                if (y > ink_maxy) ink_maxy = y;
            }
            if (d[x] != bk[x]) {
                diff++;
                if (!tag[x]) stray++;   /* 透明像素被改 = 有底色/越界绘制，必须为 0 */
                if (x < minx) minx = x;
                if (x > maxx) maxx = x;
                if (y < miny) miny = y;
                if (y > maxy) maxy = y;
            }
        }
    }
    ESP_LOGI(TAG, "OSD 自检: 差异 %d / 墨迹 %d（未变 %d：描边落在近黑像素上，同值）"
                  " | 非墨迹差异 %d（必须 0）"
                  " | 差异 bbox (%d,%d)-(%d,%d) 画面坐标 (%d,%d) | 墨迹 bbox (%d,%d)-(%d,%d)",
             diff, ink, ink - diff, stray, minx, miny, maxx, maxy, ox, oy,
             ink_minx, ink_miny, ink_maxx, ink_maxy);
}

/* ===== 片源自带黑边检测（只收不放，最多 25%，每秒复核） =====
   很多源是 16:9 被补成 320x240（上下各 ~30px 黑边）或竖屏补成横屏（左右黑边），
   这些黑边在"解码出来的像素里"，不在画布坐标里，必须扫像素才能发现。
   判据：一行/一列取样后 —— 最大值够黑，且极差很小（均匀），并且连续 >=3 行/列。
   收边后内容区太小（高 <120 或宽装不下 OSD）就整组作废，宁可贴黑边也不压画面中间。 */
#define OSD_TRIM_MAX_PCT 25
#define OSD_TRIM_MIN_LINES 3
#define OSD_TRIM_MIN_H 120
#define OSD_TRIM_DARK 0x1084      /* 565 数值上限（约等于亮度 32/255 以下） */
#define OSD_TRIM_SPREAD 0x0841    /* 行内极差上限，保证"均匀"不是"平均暗" */

static int s_osd_trim_l = 0, s_osd_trim_t = 0, s_osd_trim_r = 0, s_osd_trim_b = 0;
static int s_osd_trim_sig = -1;          /* 上次打印时的收边组合，变化才打日志 */
static int64_t s_osd_trim_t0 = 0;

static bool osd_line_dark(const uint16_t *p, int step, int count)
{
    uint16_t mn = 0xFFFF, mx = 0;
    for (int i = 0; i < count; i++, p += step) {
        uint16_t v = *p;
        if (v < mn) mn = v;
        if (v > mx) mx = v;
    }
    return mx < OSD_TRIM_DARK && (uint16_t)(mx - mn) < OSD_TRIM_SPREAD;
}

static void osd_trim_bars(uint16_t *pix, int stride, int cx, int cy, int cw, int ch)
{
    const int maxv = ch * OSD_TRIM_MAX_PCT / 100;
    const int maxh = cw * OSD_TRIM_MAX_PCT / 100;
    const int xs = 2, ys = 2;                  /* 取样步长：够判稳，成本只有 1/4 */
    int t = 0, b = 0, l = 0, r = 0;

    while (t < maxv && osd_line_dark(pix + (size_t)(cy + t) * stride + cx, xs, cw / xs)) t++;
    if (t < OSD_TRIM_MIN_LINES) t = 0;
    while (b < maxv && osd_line_dark(pix + (size_t)(cy + ch - 1 - b) * stride + cx, xs, cw / xs)) b++;
    if (b < OSD_TRIM_MIN_LINES) b = 0;
    while (l < maxh && osd_line_dark(pix + (size_t)cy * stride + cx + l, stride * ys, ch / ys)) l++;
    if (l < OSD_TRIM_MIN_LINES) l = 0;
    while (r < maxh && osd_line_dark(pix + (size_t)cy * stride + cx + cw - 1 - r,
                                     stride * ys, ch / ys)) r++;
    if (r < OSD_TRIM_MIN_LINES) r = 0;

    /* 收得太多就整组退回画布坐标 */
    int w2 = cw - l - r, h2 = ch - t - b;
    if (h2 < OSD_TRIM_MIN_H || w2 < OSD_W + OSD_MARGIN_X * 2 ||
        h2 < OSD_H + OSD_MARGIN_Y * 2) {
        t = b = l = r = 0;
    }
    /* 只收不放 + 逐场取最大值：防止编码噪声让收边值每秒抖 1~2px（OSD 会轻微跳） */
    if (t > s_osd_trim_t) s_osd_trim_t = t;
    if (b > s_osd_trim_b) s_osd_trim_b = b;
    if (l > s_osd_trim_l) s_osd_trim_l = l;
    if (r > s_osd_trim_r) s_osd_trim_r = r;
    int sig = s_osd_trim_t * 1000000 + s_osd_trim_b * 10000 + s_osd_trim_l * 100 + s_osd_trim_r;
    if (sig != s_osd_trim_sig) {
        s_osd_trim_sig = sig;
        ESP_LOGI(TAG, "OSD 收边: 本次 上%d 下%d 左%d 右%d px | 累计 上%d 下%d 左%d 右%d"
                      " → 内容 bbox (%d,%d) %dx%d",
                 t, b, l, r, s_osd_trim_t, s_osd_trim_b, s_osd_trim_l, s_osd_trim_r,
                 cx + s_osd_trim_l, cy + s_osd_trim_t,
                 cw - s_osd_trim_l - s_osd_trim_r, ch - s_osd_trim_t - s_osd_trim_b);
    }
}

/* 每帧：把这张"标记图"混合到内容区右上角（同时备份被覆盖的原始像素，
   暂停/结束时原样推回去）。必须在"内容侧转置"之前调用：横屏板型的面板是
   竖屏，转置后的缓冲里文字会跟着转 90°，只有画在 320x240 图内才在屏上是正的。
   cx/cy/cw/ch 是内容区 bbox（有 letterbox/pillarbox 时取实际画面，不是画布）。 */
static void osd_blit(uint16_t *pix, int stride_px, int cx, int cy, int cw, int ch)
{
    if (!s_osd_on || !s_osd_sprite || !s_osd_backup) return;
    if (cw < OSD_W + OSD_MARGIN_X * 2 || ch < OSD_H + OSD_MARGIN_Y * 2) return;
    int ox = cx + cw - OSD_W - OSD_MARGIN_X;      /* 距内容区右边 4px */
    int oy = cy + OSD_MARGIN_Y;                    /* 距内容区顶边 6px */
    if (ox < cx + OSD_MARGIN_X) ox = cx + OSD_MARGIN_X;
    int64_t t0 = esp_timer_get_time();
    for (int y = 0; y < OSD_H; y++) {
        uint16_t *d = pix + (size_t)(oy + y) * stride_px + ox;
        uint16_t *bk = s_osd_backup + (size_t)y * OSD_W;
        const uint8_t *tag = s_osd_sprite + (size_t)y * OSD_W;
        /* 备份这一行（暂停/结束时原样推回），再只对非透明像素做混合。
           混合用渲染时算好的 5/6/5 通道查表，避免每像素 6 次乘法。 */
        memcpy(bk, d, OSD_W * sizeof(uint16_t));
        for (int x = 0; x < OSD_W; x++) {
            uint8_t t = tag[x];
            if (t == 0) continue;              /* 透明：原像素一个都不碰 */
            const uint8_t *lut = s_osd_lut[t];
            uint16_t dv = d[x];
            d[x] = (uint16_t)((lut[(dv >> 11) & 0x1F] << 11) |
                              (lut[32 + ((dv >> 5) & 0x3F)] << 5) |
                              lut[96 + (dv & 0x1F)]);
        }
    }
    s_osd_blit_us = (int)(esp_timer_get_time() - t0);   /* 先计时，自检不算进叠加耗时 */
    if (++s_osd_check_n >= 6) {
        s_osd_check_n = 0;
        osd_selfcheck(pix, stride_px, ox, oy);
    }
    s_osd_last_sx = ox;
    s_osd_last_sy = oy;
    if (!s_osd_first_log) {
        s_osd_first_log = true;
        ESP_LOGI(TAG, "OSD: 首帧已显示（%d.%dfps 跳%u 丢%u）位置 (%d,%d) 叠加 %dus",
                 s_osd_cur_fps_x10 / 10, s_osd_cur_fps_x10 % 10,
                 (unsigned)s_osd_skip, (unsigned)s_osd_drop,
                 ox, oy, s_osd_blit_us);
    }
}

/* 每帧上屏成功后调用：跨过 1 秒就重排文本并打一条统计 */
static void osd_after_frame(void)
{
    if (!s_osd_on || !s_osd_sprite) return;
    int64_t now = esp_timer_get_time();
    s_osd_frames++;
    if (s_osd_t0 == 0) {
        s_osd_t0 = now;
        return;
    }
    int64_t dms = (now - s_osd_t0) / 1000;
    if (dms < 1000) return;   /* 不到 1 秒不改数字：屏上保持上一秒的值，不会闪没 */
    int fps_x10 = (s_osd_fed_fps_x10 >= 0)
                      ? s_osd_fed_fps_x10
                      : (int)((int64_t)s_osd_frames * 10000 / dms);
    osd_render(fps_x10, s_osd_skip, s_osd_drop);
    ESP_LOGI(TAG, "OSD: %d.%dfps 跳%u 丢%u | 本秒上屏 %u 帧 / %dms"
                  " | 文本重排 %dus | 每帧叠加 %dus",
             fps_x10 / 10, fps_x10 % 10, (unsigned)s_osd_skip, (unsigned)s_osd_drop,
             (unsigned)s_osd_frames, (int)dms, s_osd_render_us, s_osd_blit_us);
    s_osd_t0 = now;
    s_osd_frames = 0;
}

/* 每场直推开始时准备 OSD 缓冲（分配失败就这一场不显示，不影响播放） */
static void osd_session_begin(void)
{
    if (!s_osd_sprite) {
        /* 标记图放内部 RAM：每帧要逐像素查它，放 PSRAM 光读标记就多花几百微秒 */
        s_osd_sprite = (uint8_t *)heap_caps_malloc((size_t)OSD_W * OSD_H,
                                                   MALLOC_CAP_INTERNAL | MALLOC_CAP_8BIT);
        if (!s_osd_sprite) {
            s_osd_sprite = (uint8_t *)heap_caps_malloc((size_t)OSD_W * OSD_H,
                                                       MALLOC_CAP_SPIRAM | MALLOC_CAP_8BIT);
        }
    }
    if (!s_osd_backup) {
        s_osd_backup = (uint16_t *)heap_caps_malloc(OSD_W * OSD_H * sizeof(uint16_t),
                                                    MALLOC_CAP_SPIRAM | MALLOC_CAP_8BIT);
    }
    /* 横屏板型暂停还原时要把这块小图转成面板方向，单备一块同尺寸草稿 */
    if (!s_osd_scratch && display_sw_rotated()) {
        s_osd_scratch = (uint16_t *)heap_caps_malloc(OSD_W * OSD_H * sizeof(uint16_t),
                                                     MALLOC_CAP_SPIRAM | MALLOC_CAP_8BIT);
    }
    if (!s_osd_sprite || !s_osd_backup) {
        if (s_osd_sprite) { free(s_osd_sprite); s_osd_sprite = NULL; }
        if (s_osd_backup) { free(s_osd_backup); s_osd_backup = NULL; }
        ESP_LOGW(TAG, "video(直推): OSD 缓冲分配失败，本场不显示帧率");
        return;
    }
    s_osd_frames = 0;
    s_osd_t0 = 0;
    s_osd_skip = 0;
    s_osd_drop = 0;
    s_osd_fed_fps_x10 = -1;
    s_osd_last_sx = -1;
    s_osd_last_sy = -1;
    s_osd_first_log = false;
    s_osd_trim_t0 = 0;      /* 首帧就扫一遍黑边 */
    s_osd_trim_sig = -1;
    s_osd_trim_l = s_osd_trim_t = s_osd_trim_r = s_osd_trim_b = 0;
    /* 起播第一帧就要有字：先把 0.0fps 画进 sprite，第一帧 blit 立刻上屏，
       不等 1 秒统计窗口；之后每秒用实测值覆盖 */
    osd_render(0, 0, 0);
    ESP_LOGI(TAG, "OSD: 初始化完成（首帧即显示 0.0fps 跳0 丢0，%dx%d 标记图 %d 字节）",
             OSD_W, OSD_H, OSD_W * OSD_H);
}

static void osd_session_end(void)
{
    if (s_osd_sprite) { free(s_osd_sprite); s_osd_sprite = NULL; }
    if (s_osd_backup) { free(s_osd_backup); s_osd_backup = NULL; }
    if (s_osd_scratch) { free(s_osd_scratch); s_osd_scratch = NULL; }
    s_osd_last_sx = -1;
    s_osd_last_sy = -1;
    s_osd_t0 = 0;
    s_osd_frames = 0;
}
#endif  /* VIDEO_FPS_OSD */

extern "C" void eeui_port_video_osd_feed(int fps_x10, uint32_t skip, uint32_t drop)
{
#if VIDEO_FPS_OSD
    /* 调用方每秒统计出来的帧率/跳/丢：直接用它，保证屏幕上和串口那行逐位一致
       （两套 1 秒窗口相位不同，各自算会差 ±1 帧） */
    s_osd_fed_fps_x10 = fps_x10;
    s_osd_skip = skip;
    s_osd_drop = drop;
#else
    (void)fps_x10;
    (void)skip;
    (void)drop;
#endif
}

extern "C" void eeui_port_video_osd_enable(bool on)
{
#if VIDEO_FPS_OSD
    s_osd_on = on;
    if (!on) eeui_port_video_osd_clear();
#else
    (void)on;
#endif
}

extern "C" void eeui_port_video_osd_clear(void)
{
#if VIDEO_FPS_OSD
    /* 只有"这一幕已经贴在屏上、缓冲还在手里"时才需要还原 */
    if (!s_video_direct || !s_osd_backup || s_osd_last_sx < 0) return;
    if (s_lcd_panel == NULL) return;
    /* 先把在途帧排空：这块屏一次只能挂一块 DMA，叠图上去会打架（卡死/花屏） */
    while (s_vd_pending > 0) {
        if (xSemaphoreTake(s_vd_done_sem, pdMS_TO_TICKS(1000)) != pdTRUE) return;
        s_vd_pending--;
    }
    const int sx = s_osd_last_sx, sy = s_osd_last_sy;
    const int bw = OSD_W, bh = OSD_H;
    esp_err_t ret = ESP_ERR_INVALID_STATE;
    if (!display_sw_rotated()) {
        ret = esp_lcd_panel_draw_bitmap(s_lcd_panel, sx, sy, sx + bw, sy + bh,
                                        s_osd_backup);
    } else if (s_osd_scratch && s_display) {
        /* 横屏板型：整帧是"内容侧转置"后写屏的，这块小图也要转成面板方向，
           否则推回去的是一块旋转过的花像素（屏上会看到一块错位色块）。 */
        int cw = 0, ch = 0;
        video_canvas_dims(&cw, &ch);
        bool cw_rot = (display_rotate_angle() == 90);
        rotate_block(s_osd_backup, bw, s_osd_scratch, bw, bh, cw_rot);
        int px = cw_rot ? (ch - sy - bh) : sy;
        int py = cw_rot ? sx : (cw - sx - bw);
        ret = esp_lcd_panel_draw_bitmap(s_lcd_panel, px, py, px + bh, py + bw,
                                        s_osd_scratch);
    }
    if (ret == ESP_OK) {
        /* 这块小图也要等 DMA 发完：调用方随后可能释放缓冲 */
        s_vd_pending++;
        if (s_vd_done_sem && xSemaphoreTake(s_vd_done_sem, pdMS_TO_TICKS(100)) == pdTRUE &&
            s_vd_pending > 0) {
            s_vd_pending--;
        }
    }
    s_osd_last_sx = -1;
    s_osd_last_sy = -1;
#endif
}

extern "C" esp_err_t eeui_port_video_direct_begin(void)
{
    if (!s_lcd_panel || s_display == NULL) return ESP_ERR_INVALID_STATE;
    if (s_video_active) eeui_port_video_end();

    if (!s_vd_done_sem) {
        s_vd_done_sem = xSemaphoreCreateCounting(VIDEO_DIRECT_BUF_COUNT + 4, 0);
        if (!s_vd_done_sem) return ESP_ERR_NO_MEM;
    }
    while (xSemaphoreTake(s_vd_done_sem, 0) == pdTRUE) { }   // 清残留计数

    for (int i = 0; i < VIDEO_DIRECT_BUF_COUNT; i++) {
        /* 64 字节对齐：PSRAM 直连 DMA 要求地址与长度对齐到 dma_align_tx_ext，
           否则 spi_master 会退回"临时缓冲+memcpy"（正是我们要避免的那条路）。 */
        s_vd_bufs[i] = (uint8_t *)heap_caps_aligned_calloc(
            64, 1, VIDEO_BUF_BYTES, MALLOC_CAP_SPIRAM | MALLOC_CAP_8BIT);
        if (!s_vd_bufs[i]) {
            ESP_LOGE(TAG, "video(直推): 帧缓冲分配失败（%d/%d）",
                     i, VIDEO_DIRECT_BUF_COUNT);
            for (int j = 0; j < i; j++) {
                free(s_vd_bufs[j]);
                s_vd_bufs[j] = NULL;
            }
            return ESP_ERR_NO_MEM;
        }
    }
    s_vd_idx = VIDEO_DIRECT_BUF_COUNT - 1;   // 第一帧落到 0 号
    s_vd_pending = 0;
    s_vd_dump_left = 2;                      // 前 2 帧 dump 证据（源/解码/转置）
    s_vd_scale_logged = false;               // 每场各打一次"帧/画布/缩放结果"
    s_hw_diag_left = 3;                      // 本次直推允许打 3 条硬解失败原因
    s_vd_hw_cnt = 0;
    s_vd_sw_cnt = 0;

    // 先隐藏后台 UI（避免恢复时残留对象压在视频上），再暂停 LVGL 重绘
    eeui_port_set_ui_suspended(true);
    if (!lvgl_lock(500)) {
        for (int i = 0; i < VIDEO_DIRECT_BUF_COUNT; i++) {
            free(s_vd_bufs[i]);
            s_vd_bufs[i] = NULL;
        }
        eeui_port_set_ui_suspended(false);
        return ESP_ERR_TIMEOUT;
    }
    card_clear_objects();
    paint_hold_apply_locked(true);
    s_paint_hold_until = 0;   // 由直推路径显式恢复，不走超时兜底
    lvgl_unlock();

    /* 等可能还在途中的 LVGL flush 走完（整屏条带刷新实测 41~51ms），
       它的完成回调此刻还必须走 flush_ready 分支，否则 LVGL 的 flush
       状态机永远等不到通知，恢复后整屏不再刷新。 */
    vTaskDelay(pdMS_TO_TICKS(80));
    s_video_direct = true;
    s_video_active = true;
#if VIDEO_FPS_OSD
    osd_session_begin();
#endif

    /* 横屏板型：画面 320x240 横向铺满；面板 MADCTL 保持竖屏不动，直推前
       在内容侧把横图转置成 240x320 再整帧写屏（改 MADCTL 会让这块屏雪花）。 */
    if (display_sw_rotated()) {
        int cw = 0, ch = 0;
        video_canvas_dims(&cw, &ch);
        ESP_LOGI(TAG, "video(直推): 横屏显示 %d°（逻辑 %dx%d，面板竖屏转置），"
                      "画布 %dx%d",
                 display_rotate_angle(), s_screen_width, s_screen_height, cw, ch);
    }

    ESP_LOGI(TAG, "video(直推): 就绪 %d x %d 字节 PSRAM 帧缓冲，LVGL 重绘已暂停",
             VIDEO_DIRECT_BUF_COUNT, VIDEO_BUF_BYTES);
    return ESP_OK;
}

extern "C" esp_err_t eeui_port_video_direct_frame(const uint8_t *jpeg_data, size_t jpeg_len,
                                                 int *decode_us, int *wait_us)
{
    if (!s_video_direct || !jpeg_data || jpeg_len == 0) return ESP_ERR_INVALID_STATE;
    if (decode_us) *decode_us = 0;
    if (wait_us) *wait_us = 0;

    int idx = (s_vd_idx + 1) % VIDEO_DIRECT_BUF_COUNT;

    /* 写这块缓冲之前，必须确认它上一次的 DMA 已经发完。最多 2 帧在途时，
       与本次相隔 3 帧的复用点是安全的。这里的等待就是 SPI 带宽反压。 */
    int64_t t_w0 = esp_timer_get_time();
    while (s_vd_pending >= VIDEO_DIRECT_BUF_COUNT - 1) {
        if (xSemaphoreTake(s_vd_done_sem, pdMS_TO_TICKS(2000)) != pdTRUE) {
            ESP_LOGW(TAG, "video(直推): 等 DMA 完成超时（pending=%d）", s_vd_pending);
            break;
        }
        if (s_vd_pending > 0) s_vd_pending--;
    }
    if (wait_us) *wait_us = (int)(esp_timer_get_time() - t_w0);

    int w = 0, h = 0;
    int64_t t_d0 = esp_timer_get_time();
    if (!jpeg_decode_reuse(&s_vd_dec, jpeg_data, jpeg_len, s_vd_bufs[idx],
                           VIDEO_BUF_BYTES, &w, &h, true)) {
        ESP_LOGW(TAG, "video(直推): 帧解码失败 (%u bytes)", (unsigned)jpeg_len);
        return ESP_FAIL;
    }
    if (decode_us) *decode_us = (int)(esp_timer_get_time() - t_d0);

    int cw = 0, ch = 0;
    video_canvas_dims(&cw, &ch);
    if (w <= 0 || h <= 0) {
        ESP_LOGW(TAG, "video(直推): 帧尺寸非法 %dx%d（画布 %dx%d）",
                 w, h, cw, ch);
        return ESP_ERR_INVALID_SIZE;
    }
    int x0 = (cw - w) / 2;
    int y0 = (ch - h) / 2;

    uint16_t *pix = (uint16_t *)s_vd_bufs[idx];
    /* 解码缓冲行距是解码器对齐后的行宽（16 像素对齐），不能拿图像宽度当行距 */
    int pix_stride = (s_hw_stride_px > 0) ? s_hw_stride_px : w;
    bool dump_now = false;
    if (s_vd_dump_left > 0) {
        s_vd_dump_left--;
        dump_now = true;
        vd_dump_evidence(jpeg_data, jpeg_len, pix, pix_stride, w, h);
    }
    int dw = cw, dh = ch;
    /* 内容区 bbox（画布坐标）：默认就是这张图所在的位置；放大分支里改成
       等比缩放后的实际画面（有黑边时 OSD 要贴在画面上，而不是贴在黑边上） */
    int content_x = x0, content_y = y0, content_w = w, content_h = h;
    if (w != dw || h != dh) {
        /* 帧比面板小（如 160x160 / 200x200 片源塞 240x240 屏）：设备端放大到整屏，
           不能只画中间一小块。等比适配（不裁画面），多余留黑边。
           放大缓冲按槽分配（s_vd_scale[idx]），和帧缓冲同一套 3 槽轮转 + DMA
           完成信号保护；绝不能用单块共享缓冲，否则 DMA 读的同时被覆写就是花屏。 */
        if (s_vd_scale[idx] == NULL) {
            s_vd_scale[idx] = (uint16_t *)heap_caps_malloc((size_t)dw * dh * sizeof(uint16_t),
                                                           MALLOC_CAP_SPIRAM | MALLOC_CAP_8BIT);
        }
        if (s_vd_scale[idx] != NULL) {
            uint16_t *const dst_scale = s_vd_scale[idx];
            /* 等比：缩放系数取 min(dw/w, dh/h)。
               dw/w ≤ dh/h  ⟺  w*dh ≥ h*dw  → 宽度先撞边，tw=dw、th=h*dw/w。 */
            int tw, th;
            if ((int64_t)w * dh >= (int64_t)h * dw) {
                tw = dw;
                th = (int)((int64_t)h * dw / w);
            } else {
                th = dh;
                tw = (int)((int64_t)w * dh / h);
            }
            if (tw > dw) tw = dw;
            if (th > dh) th = dh;
            if (tw < 1) tw = 1;
            if (th < 1) th = 1;
            int ox = (dw - tw) / 2;
            int oy = (dh - th) / 2;
            int64_t t_s0 = esp_timer_get_time();
            if (ox > 0 || oy > 0) {
                memset(dst_scale, 0, (size_t)dw * dh * sizeof(uint16_t));
            }
            /* 源缓冲行距是解码器对齐后的行宽（硬件解码按 16 像素对齐），
               不能拿图像宽度 w 当行距，否则非 16 倍数宽的帧会逐行错位。 */
            const int sstride = (s_hw_stride_px > 0) ? s_hw_stride_px : w;
            /* 双线性（16.16 定点，RGB565 三通道分别插值）。比最近邻贵 2~3 倍，
               但 160/200 → 240 放大时块状边缘明显更平滑；帧预算 66ms（15fps）
               下实测仍在余量内。 */
            const int32_t sx_step = (tw > 1 && w > 1) ? (((int32_t)(w - 1) << 16) / (tw - 1)) : 0;
            const int32_t sy_step = (th > 1 && h > 1) ? (((int32_t)(h - 1) << 16) / (th - 1)) : 0;
            int32_t syf = 0;
            for (int y = 0; y < th; y++) {
                int y0 = syf >> 16;
                int fy = syf & 0xFFFF;
                if (y0 > h - 1) y0 = h - 1;
                int y1 = (y0 + 1 < h) ? y0 + 1 : y0;
                const uint16_t *r0 = pix + (size_t)y0 * sstride;
                const uint16_t *r1 = pix + (size_t)y1 * sstride;
                uint16_t *drow = dst_scale + (size_t)(y + oy) * dw + ox;
                int32_t sxf = 0;
                for (int x = 0; x < tw; x++) {
                    int x0 = sxf >> 16;
                    int fx = sxf & 0xFFFF;
                    if (x0 > w - 1) x0 = w - 1;
                    int x1 = (x0 + 1 < w) ? x0 + 1 : x0;
                    uint16_t p00 = r0[x0], p10 = r0[x1], p01 = r1[x0], p11 = r1[x1];
                    int a00r = (p00 >> 11) & 0x1F, a00g = (p00 >> 5) & 0x3F, a00b = p00 & 0x1F;
                    int a10r = (p10 >> 11) & 0x1F, a10g = (p10 >> 5) & 0x3F, a10b = p10 & 0x1F;
                    int a01r = (p01 >> 11) & 0x1F, a01g = (p01 >> 5) & 0x3F, a01b = p01 & 0x1F;
                    int a11r = (p11 >> 11) & 0x1F, a11g = (p11 >> 5) & 0x3F, a11b = p11 & 0x1F;
                    int wt0 = 65536 - fx, wt1 = fx, wu0 = 65536 - fy, wu1 = fy;
                    int tr = ((a00r * wt0 + a10r * wt1) >> 16) * wu0 + ((a01r * wt0 + a11r * wt1) >> 16) * wu1;
                    int tg = ((a00g * wt0 + a10g * wt1) >> 16) * wu0 + ((a01g * wt0 + a11g * wt1) >> 16) * wu1;
                    int tb = ((a00b * wt0 + a10b * wt1) >> 16) * wu0 + ((a01b * wt0 + a11b * wt1) >> 16) * wu1;
                    tr >>= 16; tg >>= 16; tb >>= 16;
                    drow[x] = (uint16_t)((tr << 11) | (tg << 5) | tb);
                    sxf += sx_step;
                }
                syf += sy_step;
            }
            if (decode_us) *decode_us += (int)(esp_timer_get_time() - t_s0);
            if (!s_vd_scale_logged) {
                s_vd_scale_logged = true;
                ESP_LOGI(TAG, "video(直推): 帧 %dx%d(stride %d) 放大到 %dx%d 画布内 %dx%d 居中，耗时 %dms",
                         w, h, sstride, dw, dh, tw, th,
                         (int)((esp_timer_get_time() - t_s0) / 1000));
            }
            pix = dst_scale;
            pix_stride = dw;
            x0 = 0;
            y0 = 0;
            w = dw;
            h = dh;
            content_x = ox;
            content_y = oy;
            content_w = tw;
            content_h = th;
        }
    } else if (!s_vd_scale_logged) {
        s_vd_scale_logged = true;
        ESP_LOGI(TAG, "video(直推): 帧 %dx%d(stride %d) 与画布 %dx%d 一致，整帧直推不缩放",
                 w, h, pix_stride, dw, dh);
    }

#if VIDEO_FPS_OSD
    /* OSD 要画在"横屏 320x240 图"里、跟着画面一起转置，屏上文字才是正的；
       贴的位置是内容区（有黑边时是画面本身）的右上角，距边缘 6/4px。
       片源自带的黑边每秒复核一次，收进内容区。 */
    int64_t tn = esp_timer_get_time();
    if (s_osd_trim_t0 == 0 || tn - s_osd_trim_t0 > 1000000) {
        s_osd_trim_t0 = tn;
        osd_trim_bars(pix, pix_stride, content_x, content_y, content_w, content_h);
    }
    osd_blit(pix, pix_stride, content_x + s_osd_trim_l, content_y + s_osd_trim_t,
             content_w - s_osd_trim_l - s_osd_trim_r,
             content_h - s_osd_trim_t - s_osd_trim_b);
#endif

    if (display_sw_rotated()) {
        /* 内容侧旋转：把横图（cw x ch = 320x240）转置成竖屏（240x320）再整帧推屏。
           面板始终按竖屏 240x320 开窗，和 LVGL 平时的画法完全一致，不碰 MADCTL。
           缓冲按 64B 对齐分配：这块要直接交给 SPI DMA 从 PSRAM 读，未对齐会让
           cache 行回写和 DMA 首尾错位（竖屏时解码缓冲恰好对齐，一直没暴露）。 */
        if (s_vd_rot[idx] == NULL) {
            s_vd_rot[idx] = (uint16_t *)heap_caps_aligned_alloc(
                64, (size_t)ch * (size_t)cw * sizeof(uint16_t),
                MALLOC_CAP_SPIRAM | MALLOC_CAP_8BIT);
        }
        if (s_vd_rot[idx] == NULL) {
            ESP_LOGW(TAG, "video(直推): 转置缓冲分配失败（%dx%d）", ch, cw);
            return ESP_ERR_NO_MEM;
        }
        int64_t t_r0 = esp_timer_get_time();
        rotate_block(pix, pix_stride, s_vd_rot[idx], cw, ch,
                     display_rotate_angle() == 90);
        int rot_us = (int)(esp_timer_get_time() - t_r0);
        if (decode_us) *decode_us += rot_us;
        static bool s_rot_logged = false;
        if (!s_rot_logged) {
            s_rot_logged = true;
            ESP_LOGI(TAG, "video(直推): 转置 %dx%d → %dx%d，耗时 %dms，源首像素 %04X",
                     cw, ch, ch, cw, rot_us / 1000, (unsigned)pix[0]);
        }
        /* 一次性自检（只前 3 帧）：把转置结果反着转回去，和源逐像素比对。
           用来把「转置数学错」和「DMA/面板环节错」分开——错像素为 0 说明
           送进 DMA 的内容就是正确的。 */
        static int s_rot_check_left = 3;
        if (s_rot_check_left > 0 && s_vd_bufs[idx]) {
            s_rot_check_left--;
            uint16_t *back = (uint16_t *)s_vd_bufs[idx];   // 解码缓冲此时可复用
            rotate_block(s_vd_rot[idx], ch, back, ch, cw,
                         display_rotate_angle() != 90);
            int bad = 0;
            for (int y = 0; y < ch; y++) {
                const uint16_t *a = pix + (size_t)y * pix_stride;
                const uint16_t *b = back + (size_t)y * cw;
                for (int x = 0; x < cw; x++) if (a[x] != b[x]) bad++;
            }
            ESP_LOGI(TAG, "video(直推): 转置自检 反转为 %dx%d 后错像素 %d/%d",
                     ch, cw, bad, cw * ch);
        }
        pix = s_vd_rot[idx];
        pix_stride = ch;
        x0 = 0;
        y0 = 0;
        w = ch;      // 竖屏宽 240
        h = cw;      // 竖屏高 320
        if (dump_now) {
            /* 转置结果的头 8 个像素 = 竖屏第一行：交给 DMA 的就是这一行开头，
               和上面"解码首像素"对得上（顺时针时 = 源图左下角起竖着取） */
            const uint16_t *r0 = s_vd_rot[idx];
            ESP_LOGW(TAG, "dump(直推): 转置 %dx%d 首8=%04X %04X %04X %04X %04X %04X %04X %04X",
                     w, h, r0[0], r0[1], r0[2], r0[3], r0[4], r0[5], r0[6], r0[7]);
        }
    }

    esp_err_t ret = esp_lcd_panel_draw_bitmap(s_lcd_panel, x0, y0, x0 + w, y0 + h,
                                              pix);
    if (ret == ESP_OK) {
        s_vd_pending++;
        s_vd_idx = idx;
#if VIDEO_FPS_OSD
        osd_after_frame();
#endif
    } else {
        ESP_LOGW(TAG, "video(直推): draw_bitmap 失败 %d", (int)ret);
    }
    return ret;
}

extern "C" void eeui_port_video_direct_end(void)
{
    if (!s_video_direct) return;

    /* 先把在途帧全部发完再释放缓冲/DMA 指针，否则最后一次传输会读到已释放内存 */
    while (s_vd_pending > 0) {
        if (xSemaphoreTake(s_vd_done_sem, pdMS_TO_TICKS(1000)) != pdTRUE) break;
        s_vd_pending--;
    }
#if VIDEO_FPS_OSD
    /* 先把右上角数字还原成原始像素，再恢复 LVGL：屏幕上不会留残影 */
    eeui_port_video_osd_clear();
    osd_session_end();
#endif
    s_video_direct = false;

    /* 横屏板型不需要还原任何面板状态：视频期间面板 MADCTL 一直是 0x00，
       恢复 LVGL 重绘后 flush 会按同一套转置规则画 UI，方向天然一致。 */

    if (s_vd_dec) {
        jpeg_dec_close(s_vd_dec);
        s_vd_dec = NULL;
    }
    for (int i = 0; i < VIDEO_DIRECT_BUF_COUNT; i++) {
        if (s_vd_bufs[i]) {
            free(s_vd_bufs[i]);
            s_vd_bufs[i] = NULL;
        }
    }
    s_vd_idx = 0;
    s_vd_pending = 0;
    s_video_active = false;
    for (int i = 0; i < VIDEO_DIRECT_BUF_COUNT; i++) {
        if (s_vd_scale[i]) {
            free(s_vd_scale[i]);
            s_vd_scale[i] = NULL;
        }
    }

    // 恢复 LVGL 重绘并整屏重画（视频帧留在 GRAM 里，必须盖掉）
    eeui_port_set_ui_suspended(false);
    if (s_display && lvgl_lock(300)) {
        paint_hold_apply_locked(false);
        s_paint_hold_until = 0;
        lv_obj_invalidate(lv_scr_act());
        lvgl_unlock();
    }
    ESP_LOGI(TAG, "video(直推): 结束，恢复 LVGL 重绘（解码路径统计: 硬解 %d 帧 / 软解 %d 帧）",
             s_vd_hw_cnt, s_vd_sw_cnt);
}

// 清除 show_card 卡片（会话边界调用：唤醒/会话结束/断线时让卡片让位恢复表情）
// 与 render_emotion 不同：卡片在会话内（TTS 播报等表情变化）保持显示
void eeui_port_clear_cards(void)
{
    if (!s_lvgl_mutex || s_display == NULL) return;  // 无屏/未初始化（C3 headless）
    if (!lvgl_lock(200)) return;
    card_clear_objects();
    s_card_hide_at_us = 0;   // 手动清除后不再走到期逻辑
    lvgl_unlock();
}

// 清除屏幕上的临时绘制（clear_screen 指令）：卡片 + Lua 绘图。
// 不能“删 scr 下除 s_container 外的全部子对象”——桌面菜单 s_launcher 也是
// scr 的直接子对象，会被一起删掉，屏幕变成只剩壁纸/空白（实测黑屏）。
void eeui_port_clear_overlays(void)
{
    if (!s_lvgl_mutex || s_display == NULL) return;
    if (!lvgl_lock(300)) return;
    card_clear_objects();
    s_card_hide_at_us = 0;
#if defined(CONFIG_ENABLE_LUA) && CONFIG_ENABLE_LUA
    lua_lvgl_reset();   // 只删 Lua 自己跟踪的对象（内部另有锁与执行中保护）
#endif
    lvgl_unlock();
    ESP_LOGI(TAG, "已清除临时绘制（卡片 + Lua 对象），保留桌面/状态栏");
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
// UI 3.0：3 列 × 3 行一页装完全部入口（8 项排 3+3+2，左对齐），不再分页；
// 顶部一行「时间 · 信号柱 · 电量胶囊」，底部一行操作提示。
// 全部颜色取自 ui_theme_palette()，四套主题各自成立。
static lv_obj_t *s_launcher = NULL;
static lv_obj_t *s_launcher_track = NULL;  // 图标网格轨道（预留翻页动画，单页时不动）
/* 尺寸 = 2 页 × 9 格（宏定义在下方，这里只能写死数字）。
   内置入口 8 个 + 动态应用最多 9 个，2 页装得下。 */
static lv_obj_t *s_launcher_cells[18] = {NULL};
static lv_obj_t *s_launcher_plates[18] = {NULL};  // 图标白底托盘（选中态画在这里）
static lv_obj_t *s_launcher_cell_lbl[18] = {NULL};
/* 本次建 UI 实际用了多少格（内置 + 动态）。选中态遍历、重建判断都用它；
   用编译期常量 LAUNCHER_COUNT 的话，动态格永远画不上选中态。 */
static int s_launcher_built_total = 0;
/* 本次实际页数（按格子数算出来，1~2） */
static int s_launcher_pages = 1;
/* 顶栏：时钟 + WiFi 扇形图标 + 电量胶囊 */
static lv_obj_t *s_launcher_clock = NULL;
/* WiFi 图标：3 条 lv_line 弧 + 1 个圆点（矢量，背景天然透明） */
static lv_obj_t *s_launcher_wifi_arcs[3] = {NULL, NULL, NULL};
static lv_obj_t *s_launcher_wifi_dot = NULL;
static lv_obj_t *s_launcher_bat_fill = NULL;   // 胶囊外框（描边随电量变色）
static lv_obj_t *s_launcher_bat_bar = NULL;    // 胶囊内电平条（宽度随电量）
static lv_obj_t *s_launcher_bat_term = NULL;   // 正极
static lv_obj_t *s_launcher_bat_label = NULL;  // 数字
static int s_launcher_bat_pct_last = -2;       // 上次画过的电量（重建菜单要重置）
static int s_launcher_wifi_strength = -1;      // 上次绘制的强度（0~3）
static lv_obj_t *s_launcher_offline = NULL;    // 「离线」标识（重连已停止）
static bool s_launcher_offline_shown = false;
static lv_obj_t *s_launcher_srv_dot = NULL;    // 服务连接状态灯（绿=已连接 红=未连接）
static int s_launcher_srv_state = -1;          // 上次绘制状态（0/1）
static int s_launcher_chg_state = -1;          // 上次充电状态（0/1）
static int s_launcher_clock_min = -1;          // 上次绘制的时间（分）
static int s_launcher_sel = -1;                // 上次绘制时的选中项
static int s_launcher_page = -1;               // 上次绘制的页码（单页时恒为 0）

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

#define LAUNCHER_COUNT   LAUNCHER_CHOICE_COUNT
#define LAUNCHER_COLS    3
#define LAUNCHER_ROWS    3
#define LAUNCHER_CELLS   (LAUNCHER_COLS * LAUNCHER_ROWS)   // 单页 9 格
#define LAUNCHER_MAX_CELLS 18                              // 2 页 × 9 格
#define LAUNCHER_MAX_PAGES 2
#define LAUNCHER_CELL_W  72
#define LAUNCHER_CELL_H  60
#define LAUNCHER_GRID_X  12
#define LAUNCHER_GRID_Y_MIN  32   // 顶栏之下；240x240 屏即用此值
#define LAUNCHER_GRID_H  (LAUNCHER_ROWS * LAUNCHER_CELL_H)   // 180
/* 图标托盘：36px 白底超椭圆盘，56px 位图缩到 25px 居中放进去 */
#define LAUNCHER_PLATE   36
#define LAUNCHER_ICON_SCALE  114   // 56 * 114/256 ≈ 25px

/* 屏幕高度自适应：240x240 时网格 32..212、提示 214；240x320 时整块竖向居中。 */
static int launcher_grid_y(void)
{
    int y = (s_screen_height - LAUNCHER_GRID_H) / 2 - 4;
    return y < LAUNCHER_GRID_Y_MIN ? LAUNCHER_GRID_Y_MIN : y;
}
static int launcher_foot_y(void)
{
    return s_screen_height - 26;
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

/* 取 UTF-8 首字符（动态应用没有图标时的占位字） */
static void launcher_utf8_first(char *dst, size_t dst_size, const char *src)
{
    if (dst_size == 0) return;
    dst[0] = '\0';
    if (src == NULL || src[0] == '\0') return;
    unsigned char c = (unsigned char)src[0];
    size_t len = 1;
    if ((c & 0xE0) == 0xC0) len = 2;
    else if ((c & 0xF0) == 0xE0) len = 3;
    else if ((c & 0xF8) == 0xF0) len = 4;
    for (size_t i = 0; i < len; i++) {
        if (src[i] == '\0') { len = i; break; }
    }
    if (len + 1 > dst_size) len = dst_size - 1;
    memcpy(dst, src, len);
    dst[len] = '\0';
}

/* 从 SD 卡读 56x56 RGB565A8 图标，格式与 lua_lvgl.c 的 lvgl.img 一致：
   w*h*2 字节 RGB565 小端 + w*h 字节 A8 平面。
   像素缓存放 PSRAM，随图片对象的 LV_EVENT_DELETE 释放。 */
typedef struct {
    lv_image_dsc_t dsc;
    uint8_t *pixels;
} launcher_icon_data_t;

static void launcher_icon_delete_cb(lv_event_t *e)
{
    launcher_icon_data_t *d = (launcher_icon_data_t *)lv_event_get_user_data(e);
    if (d) { free(d->pixels); free(d); }
}

/* 从已预加载的内存拷一份给 LVGL。
   不在建格阶段读文件：调用方（launcher 任务）的栈在 PSRAM，fopen 读 SD 会
   触发 flash cache 关闭 + esp_task_stack_is_sane_cache_disabled() 断言重启。
   像素由 launcher_apps 在内部栈任务里预读，这里只做内存拷贝（PSRAM）。 */
static lv_obj_t *launcher_icon_from_pixels(lv_obj_t *parent, const uint8_t *src,
                                           int w, int h)
{
    if (src == NULL || w <= 0 || h <= 0) return NULL;
    size_t need = (size_t)w * h * 3;
    uint8_t *pixels = (uint8_t *)heap_caps_malloc(need, MALLOC_CAP_SPIRAM | MALLOC_CAP_8BIT);
    if (pixels == NULL) pixels = (uint8_t *)malloc(need);
    if (pixels == NULL) return NULL;
    memcpy(pixels, src, need);
    launcher_icon_data_t *d = (launcher_icon_data_t *)malloc(sizeof(*d));
    if (d == NULL) { free(pixels); return NULL; }
    memset(d, 0, sizeof(*d));
    d->pixels = pixels;
    d->dsc.header.magic = LV_IMAGE_HEADER_MAGIC;
    d->dsc.header.cf = LV_COLOR_FORMAT_RGB565A8;
    d->dsc.header.w = (uint32_t)w;
    d->dsc.header.h = (uint32_t)h;
    d->dsc.header.stride = (uint32_t)(w * 2);
    d->dsc.data_size = need;
    d->dsc.data = pixels;
    lv_obj_t *img = lv_image_create(parent);
    lv_image_set_src(img, &d->dsc);
    lv_obj_add_event_cb(img, launcher_icon_delete_cb, LV_EVENT_DELETE, d);
    return img;
}

static void launcher_build_cell_ex(int idx, const char *title,
                                   const uint8_t *icon_px, int icon_w, int icon_h);

static void launcher_build_cell(int idx, const char *title)
{
    launcher_build_cell_ex(idx, title, NULL, 0, 0);
}

static void launcher_build_cell_ex(int idx, const char *title,
                                   const uint8_t *icon_px, int icon_w, int icon_h)
{
    int page = idx / LAUNCHER_CELLS;
    int inpage = idx % LAUNCHER_CELLS;
    int col = inpage % LAUNCHER_COLS;
    int row = inpage / LAUNCHER_COLS;
    /* 8 项排 3+3+2：最后一行不满时**不**居中，按左到右的自然顺序排。
       之前刻意把落单的那项放到中间列，看着像跟上一行错位了。 */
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

    /* 图标托盘：UI 3.0 的白底超椭圆盘 —— 1px 描边 + 纯白填充。
       不用半透明/阴影——LVGL 软件渲染下 alpha 混合和 shadow 都很贵，
       是不透明纯色绘制零开销；浅色界面的"浮起感"由描边和明度差承担。 */
    const ui_palette_t *pal = ui_theme_palette();
    lv_obj_t *plate = lv_obj_create(cell);
    lv_obj_remove_style_all(plate);
    lv_obj_set_pos(plate, (LAUNCHER_CELL_W - LAUNCHER_PLATE) / 2, 0);
    lv_obj_set_size(plate, LAUNCHER_PLATE, LAUNCHER_PLATE);
    lv_obj_set_style_radius(plate, 12, 0);
    lv_obj_set_style_bg_color(plate, lv_color_hex(pal->card), 0);
    lv_obj_set_style_bg_opa(plate, LV_OPA_COVER, 0);
    lv_obj_set_style_border_width(plate, 1, 0);
    lv_obj_set_style_border_color(plate, lv_color_hex(pal->border), 0);
    lv_obj_clear_flag(plate, LV_OBJ_FLAG_SCROLLABLE);
    s_launcher_plates[idx] = plate;

    // 图标统一用位图（阿里图标库 → LVGL RGB565A8，56x56）
    // 顺序必须与 launcher.h 的 LAUNCHER_CHOICE_* 枚举一致（可选功能关闭时同步删减）
    static const lv_img_dsc_t *const s_cell_icons[LAUNCHER_COUNT] = {
        &launcher_ai_icon,       // AI 聊天
        &launcher_games_icon,    // 游戏
        &launcher_store_icon,    // 应用商店
        &launcher_calendar_icon, // 日历
        &launcher_ebook_icon,    // 电子书
#ifdef CONFIG_FEATURE_INTERCOM
        &launcher_friend_icon,   // 好友
#endif
        &launcher_settings_icon, // 设置
        &launcher_weather_icon,  // 天气
    };
    lv_obj_t *icon = NULL;
    if (idx < LAUNCHER_COUNT) {
        icon = lv_image_create(plate);
        lv_image_set_src(icon, s_cell_icons[idx]);
        /* 56px 位图缩到 25px：托盘只有 36px，原尺寸会顶满且没有留白 */
        lv_image_set_scale(icon, LAUNCHER_ICON_SCALE);
        lv_obj_align(icon, LV_ALIGN_CENTER, 0, 0);
    } else {
        /* 动态应用：优先用 SD 卡上的 icon.bin，读不到退回名字首字。
           绝不复用内置图标——用错图标比没图标更容易让人误解。 */
        if (icon_px != NULL && icon_w > 0 && icon_h > 0) {
            icon = launcher_icon_from_pixels(plate, icon_px, icon_w, icon_h);
        }
        if (icon != NULL) {
            lv_image_set_scale(icon, LAUNCHER_ICON_SCALE);
            lv_obj_align(icon, LV_ALIGN_CENTER, 0, 0);
        } else {
            char first[8];
            launcher_utf8_first(first, sizeof(first), title);
            lv_obj_t *g = lv_label_create(plate);
            lv_label_set_text(g, first);
            lv_obj_set_style_text_font(g, &font_puhui_16_4, 0);
            lv_obj_set_style_text_color(g, lv_color_hex(pal->text_strong), 0);
            lv_obj_align(g, LV_ALIGN_CENTER, 0, 0);
        }
    }

    lv_obj_t *lbl = lv_label_create(cell);
    lv_obj_set_width(lbl, LAUNCHER_CELL_W);
    /* 文字基线放在 38：托盘高 36，留 2px 气口，不压托盘 */
    lv_obj_set_pos(lbl, 0, 38);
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
    for (int i = 0; i < s_launcher_built_total; i++) {
        if (prev >= 0 && i != selected && i != prev) continue;
        lv_obj_t *cell = s_launcher_cells[i];
        if (cell == NULL || !lv_obj_is_valid(cell)) continue;
        bool on = (i == selected);
        /* 格子本体永远透明，视觉全在玻璃底板上 */
        lv_obj_set_style_bg_opa(cell, LV_OPA_TRANSP, 0);
        lv_obj_set_style_border_width(cell, 0, 0);
        lv_obj_t *plate = s_launcher_plates[i];
        if (plate && lv_obj_is_valid(plate)) {
            lv_obj_set_style_bg_color(plate,
                lv_color_hex(on ? pal->card_sel : pal->card), 0);
            lv_obj_set_style_bg_opa(plate, LV_OPA_COVER, 0);
            lv_obj_set_style_border_width(plate, on ? 2 : 1, 0);
            lv_obj_set_style_border_color(plate,
                lv_color_hex(on ? pal->accent : pal->border), 0);
        }
        lv_obj_t *lbl = s_launcher_cell_lbl[i];
        if (lbl && lv_obj_is_valid(lbl)) {
            lv_obj_set_style_text_color(
                lbl, lv_color_hex(on ? pal->accent : pal->text), 0);
        }
    }
}

/* 翻页：轨道横移到目标页。UI 3.0 单页装完，这里只在首次落位时跑一次；
   保留动画路径，将来入口超过 9 个时不用重写调用方。 */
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
}

/* WiFi 图标：底部圆点 + 三圈弧线（强度 0~3），颜色随主题。
   设备只走 WiFi，用 4 根竖条会被看成"4G 信号格"，所以还是画 WiFi 的扇形弧。
   弧线用 lv_line 折线，每段 2°（外圈 100° → 51 点），只在构建时算一次三角函数，
   之后只改颜色，绘制是纯折线，没有 canvas 底色问题。 */
#define WIFI_CX   14      /* 圆心相对绘制原点的偏移 */
#define WIFI_CY   18
#define WIFI_ARC_POINTS  64   /* 单条弧最多 51 点（100°/2° + 1），留余量 */

static lv_point_precise_t s_wifi_pts[3][WIFI_ARC_POINTS];

static void launcher_build_wifi(lv_obj_t *parent, int ox, int oy)
{
    /* 半径 / 半张角：内 60°、中 90°、外 100° */
    static const struct { int radius; int half; } arcs[3] = {
        {5, 30}, {9, 45}, {13, 50},
    };
    const ui_palette_t *pal = ui_theme_palette();
    for (int i = 0; i < 3; i++) {
        int n = 0;
        for (int a = 270 - arcs[i].half; a <= 270 + arcs[i].half; a += 2) {
            float rad = (float)a * 3.14159f / 180.0f;
            s_wifi_pts[i][n].x = (lv_value_precise_t)(WIFI_CX + arcs[i].radius * cosf(rad));
            s_wifi_pts[i][n].y = (lv_value_precise_t)(WIFI_CY + arcs[i].radius * sinf(rad));
            n++;
        }
        lv_obj_t *ln = lv_line_create(parent);
        lv_obj_remove_style_all(ln);
        lv_line_set_points(ln, s_wifi_pts[i], n);
        lv_obj_set_pos(ln, ox, oy);
        lv_obj_set_style_line_width(ln, 2, 0);
        lv_obj_set_style_line_rounded(ln, true, 0);
        lv_obj_set_style_line_color(ln, lv_color_hex(pal->track), 0);
        lv_obj_remove_flag(ln, LV_OBJ_FLAG_CLICKABLE);
        s_launcher_wifi_arcs[i] = ln;
    }
    s_launcher_wifi_dot = launcher_rect(parent, ox + WIFI_CX - 2, oy + WIFI_CY - 2,
                                        4, 4, pal->track, 2);
}

static void launcher_draw_wifi(int strength)
{
    const ui_palette_t *pal = ui_theme_palette();
    lv_color_t on = lv_color_hex(pal->accent);
    lv_color_t off = lv_color_hex(pal->track);
    if (s_launcher_wifi_dot && lv_obj_is_valid(s_launcher_wifi_dot)) {
        lv_obj_set_style_bg_color(s_launcher_wifi_dot, strength > 0 ? on : off, 0);
    }
    for (int i = 0; i < 3; i++) {
        lv_obj_t *ln = s_launcher_wifi_arcs[i];
        if (ln == NULL || !lv_obj_is_valid(ln)) continue;
        /* 强度 1/2/3 点亮内/中/外圈；用 >= 保证满格时外圈也亮 */
        lv_obj_set_style_line_color(ln, strength >= i + 1 ? on : off, 0);
    }
}

/* 顶部状态：时间 · 信号柱 · 电量胶囊 · 服务灯（主界面常驻显示） */
static void launcher_update_status(void)
{
    const ui_palette_t *pal = ui_theme_palette();

    /* --- 时钟：只在"分钟"变化时改文本，避免每 500ms 触发一次局部重绘 --- */
    if (s_launcher_clock && lv_obj_is_valid(s_launcher_clock)) {
        time_t now = time(NULL);
        struct tm tmv;
        localtime_r(&now, &tmv);
        /* 未对时（1970）时显示 --:--，不要让用户看到 1970 年 */
        int minute = (tmv.tm_year + 1900 >= 2024)
                         ? tmv.tm_hour * 60 + tmv.tm_min
                         : -1;
        if (minute != s_launcher_clock_min) {
            s_launcher_clock_min = minute;
            char buf[8];
            if (minute < 0) {
                snprintf(buf, sizeof(buf), "--:--");
            } else {
                snprintf(buf, sizeof(buf), "%02d:%02d", tmv.tm_hour, tmv.tm_min);
            }
            lv_label_set_text(s_launcher_clock, buf);
        }
    }

    /* --- 信号：0~3 档（对应 WiFi 图标的内/中/外三圈弧） --- */
    bool online = wifi_is_connected();
    int rssi = wifi_get_rssi();
    int strength = 0;
    if (online) {
        if (rssi >= -62) strength = 3;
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
    if (srv_state != s_launcher_srv_state &&
        s_launcher_srv_dot && lv_obj_is_valid(s_launcher_srv_dot)) {
        lv_obj_set_style_bg_color(s_launcher_srv_dot,
                                  lv_color_hex(srv_on ? pal->success : pal->danger), 0);
        s_launcher_srv_state = srv_state;
    }

    /* 颜色/数字只在电量或充电状态变化时更新（无条件 set_text 会让 LVGL 多做
       一次局部重绘）；充电中例外——电平条要律动（当前电量 ↔ 55%，500ms 一帧），
       每次 tick 都得改宽度，所以 chg!=0 时不提前 return */
    int pct = battery_get_percent();
    int chg = (battery_is_charging() && !battery_is_full()) ? 1 : 0;
    if (s_launcher_bat_pct_last == pct && s_launcher_chg_state == chg && chg == 0) return;
    s_launcher_bat_pct_last = pct;
    s_launcher_chg_state = chg;

    /* 电量三件套同色：≤10% 红 / ≤30% 黄 / 其余绿；充电不参与配色
       （插着电充满也是绿的，不再被 charging 强行染成黄色） */
    uint32_t cap_fg = bat_level_color(pct, pal);

    if (s_launcher_bat_fill && lv_obj_is_valid(s_launcher_bat_fill)) {
        lv_obj_set_style_border_color(s_launcher_bat_fill, lv_color_hex(cap_fg), 0);
    }
    if (s_launcher_bat_term && lv_obj_is_valid(s_launcher_bat_term)) {
        lv_obj_set_style_bg_color(s_launcher_bat_term, lv_color_hex(cap_fg), 0);
    }
    if (s_launcher_bat_bar && lv_obj_is_valid(s_launcher_bat_bar)) {
        /* 20px 是可用的最大宽度（框内 184..204）；1% 也要看得见，最小 2px */
        int bar_w = (pct > 0) ? (20 * pct / 100) : 0;
        if (pct > 0 && bar_w < 2) bar_w = 2;
        /* 充电指示：12px 高的胶囊里画不下能认出来的闪电，沿用 AI 界面的做法——
           电平条横向律动表达"正在充"；满电(100%)不律动，避免误解成没充满 */
        if (chg && pct < 100) {
            static bool pulse = false;
            pulse = !pulse;
            int low = bar_w * 55 / 100;
            if (low < 2) low = 2;
            if (!pulse) bar_w = low;
        }
        lv_obj_set_style_bg_color(s_launcher_bat_bar, lv_color_hex(cap_fg), 0);
        if (bar_w <= 0) {
            lv_obj_add_flag(s_launcher_bat_bar, LV_OBJ_FLAG_HIDDEN);
        } else {
            lv_obj_remove_flag(s_launcher_bat_bar, LV_OBJ_FLAG_HIDDEN);
            lv_obj_set_size(s_launcher_bat_bar, bar_w, 9);
        }
    }
    if (s_launcher_bat_label && lv_obj_is_valid(s_launcher_bat_label)) {
        lv_obj_set_style_text_color(s_launcher_bat_label, lv_color_hex(cap_fg), 0);
        if (pct < 0) {
            lv_label_set_text(s_launcher_bat_label, "--");
        } else {
            char buf[16];
            /* 只显示数字：16px 下 "%" 又宽又碎，胶囊里显脏 */
            snprintf(buf, sizeof(buf), "%d", pct);
            lv_label_set_text(s_launcher_bat_label, buf);
        }
    }
}

/* 未接来电弹窗置顶（假定调用方已持有 LVGL 锁；定义见文件后部） */
static void missed_panel_raise_unlocked(void);

extern "C" void eeui_port_show_launcher(int selected)
{
    if (!eeui_port_lvgl_lock(300)) return;
    /* 动态应用数量变了（AI 刚装完/卸载完）：整页重建，否则新格子不会出现。
       只在数量变化时重建，普通 A/B 切换走下面的增量路径。 */
    if (s_launcher != NULL && lv_obj_is_valid(s_launcher) &&
        s_launcher_built_total != launcher_apps_total_cells()) {
        lv_obj_del(s_launcher);
        s_launcher = NULL;
        s_launcher_track = NULL;
        for (int i = 0; i < LAUNCHER_MAX_CELLS; i++) {
            s_launcher_cells[i] = NULL;
            s_launcher_plates[i] = NULL;
            s_launcher_cell_lbl[i] = NULL;
        }
        s_launcher_sel = -1;
        s_launcher_page = -1;
    }
    const ui_palette_t *pal = ui_theme_palette();

    if (s_launcher == NULL || !lv_obj_is_valid(s_launcher)) {
        /* 页数按实际格子数算：只有 8 个内置入口时不摆一条空的第二页 */
        int total_cells = launcher_apps_total_cells();
        s_launcher_pages = (total_cells + LAUNCHER_CELLS - 1) / LAUNCHER_CELLS;
        if (s_launcher_pages < 1) s_launcher_pages = 1;
        if (s_launcher_pages > LAUNCHER_MAX_PAGES) s_launcher_pages = LAUNCHER_MAX_PAGES;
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
        lv_obj_set_size(s_launcher_track, s_screen_width * s_launcher_pages, LAUNCHER_GRID_H);
        lv_obj_set_style_bg_opa(s_launcher_track, LV_OPA_TRANSP, 0);
        lv_obj_clear_flag(s_launcher_track, LV_OBJ_FLAG_SCROLLABLE);

        /* 条目必须与 LAUNCHER_COUNT / launcher.c 的 LAUNCHER_CHOICE_* 顺序一一对应，
           少一条就少一格（图标数组按下标取，漏加会出现空图标格）。
           可选功能关闭时对应条目一起消失，下标由 idx 递增保证连续。 */
        int idx = 0;
        launcher_build_cell(idx++, "AI 聊天");
        launcher_build_cell(idx++, "游戏");
        launcher_build_cell(idx++, "商店");
        /* 日历必须在这里：枚举里它在 EBOOK 之前，漏掉这一行会让后面所有格子的
           图标整体错位一格（电子书显示日历图标、好友显示电子书图标…）。 */
        launcher_build_cell(idx++, "日历");
        launcher_build_cell(idx++, "电子书");
#ifdef CONFIG_FEATURE_INTERCOM
        launcher_build_cell(idx++, "好友");
#endif
        launcher_build_cell(idx++, "设置");
        launcher_build_cell(idx++, "天气");

        /* 动态应用格：AI 现做、注册在 /sdcard/apps/registry.json 的应用，
           一律排在所有内置入口之后。数量由 launcher_run() 在开菜单前 reload。 */
        int app_n = launcher_apps_count();
        for (int i = 0; i < app_n; i++) {
            const launcher_app_t *app = launcher_apps_at(i);
            if (app == NULL) continue;
            launcher_build_cell_ex(idx++, app->name, app->icon_px,
                                   app->icon_w, app->icon_h);
        }
        s_launcher_built_total = idx;

        /* 单页装完，不再画页码圆点 */
        s_launcher_sel = -1;
        s_launcher_page = -1;
        s_launcher_clock_min = -1;

        /* 顶栏（y 6..28）：时钟 …… 服务灯 · WiFi 扇形 · 电量胶囊
           服务灯挪到 WiFi 图标左边：放时间前面会顶掉时钟、left 边又空一块，
           和"网络状态"这组信息挤在一起才读得顺。 */
        s_launcher_clock = lv_label_create(s_launcher);
        lv_obj_set_pos(s_launcher_clock, 12, 8);
        lv_obj_set_style_text_font(s_launcher_clock, &font_puhui_16_4, 0);
        lv_obj_set_style_text_color(s_launcher_clock,
                                    lv_color_hex(pal->text_strong), 0);
        lv_label_set_text(s_launcher_clock, "--:--");

        /* 服务灯：绿 = 后端已连接，红 = 未连接（贴在 WiFi 图标左侧） */
        s_launcher_srv_dot = launcher_rect(s_launcher, 134, 14, 8, 8,
                                           pal->danger, LV_RADIUS_CIRCLE);
        s_launcher_srv_state = -1;

        /* WiFi 扇形图标：只连 WiFi，不画"信号格"（会被当成 4G） */
        launcher_build_wifi(s_launcher, 148, 6);
        s_launcher_wifi_strength = -1;

        /* 电量：横向胶囊 + 内嵌电平条 + 数字（设计稿同款画法）。
           旧版是个纯色药丸，不管剩多少都画成满的，根本看不出剩余——这就是
           "满电不满电都显示填充满"的来源。现在电平条宽度 = 电量比例，
           绿 = 正常 / 红 = ≤20% / 充电黄，数字与描边同色。
           24x13、y=9：和时钟（8..29）、WiFi（圆心 18）同一条中轴。 */
        s_launcher_bat_fill = lv_obj_create(s_launcher);
        lv_obj_remove_style_all(s_launcher_bat_fill);
        lv_obj_set_pos(s_launcher_bat_fill, 182, 9);
        lv_obj_set_size(s_launcher_bat_fill, 24, 13);
        lv_obj_set_style_radius(s_launcher_bat_fill, 4, 0);
        lv_obj_set_style_bg_opa(s_launcher_bat_fill, LV_OPA_TRANSP, 0);
        lv_obj_set_style_border_width(s_launcher_bat_fill, 1, 0);
        lv_obj_set_style_border_color(s_launcher_bat_fill,
                                      lv_color_hex(pal->success), 0);
        lv_obj_set_style_pad_all(s_launcher_bat_fill, 0, 0);
        lv_obj_clear_flag(s_launcher_bat_fill, LV_OBJ_FLAG_SCROLLABLE);

        /* 电平条（框内左侧）+ 正极（右侧） */
        s_launcher_bat_bar = launcher_rect(s_launcher, 184, 11, 20, 9, pal->success, 3);
        s_launcher_bat_term = launcher_rect(s_launcher, 206, 12, 2, 7, pal->success, 1);

        s_launcher_bat_label = lv_label_create(s_launcher);
        lv_obj_set_style_text_font(s_launcher_bat_label, &font_puhui_16_4, 0);
        lv_obj_set_style_text_color(s_launcher_bat_label,
                                    lv_color_hex(pal->success), 0);
        lv_label_set_text(s_launcher_bat_label, "--");
        lv_obj_set_pos(s_launcher_bat_label, 211, 5);
        s_launcher_chg_state = -1;
        s_launcher_bat_pct_last = -2;   /* 新建的条是满宽，必须强制重画一次 */

        /* 底部操作提示（相比旧版只有两页圆点，这里把按键说明直接写出来） */
        lv_obj_t *foot = lv_label_create(s_launcher);
        lv_obj_set_width(foot, s_screen_width);
        lv_obj_set_pos(foot, 0, launcher_foot_y());
        lv_obj_set_style_text_align(foot, LV_TEXT_ALIGN_CENTER, 0);
        lv_obj_set_style_text_font(foot, &font_puhui_16_4, 0);
        lv_obj_set_style_text_color(foot, lv_color_hex(pal->dim), 0);
        lv_label_set_text(foot, "A / B 选择   BOOT 进入");

        /* 离线标识：连续重连失败后停止自动重连时显示（用户唤醒可主动重连） */
        s_launcher_offline = lv_label_create(s_launcher);
        lv_obj_set_pos(s_launcher_offline, 64, 7);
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
    launcher_update_status();   /* 进菜单/按键时同步刷一次；常态由 launcher 主循环
                                   每 500ms 调 eeui_port_launcher_status_tick 刷新 */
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

    /* 整个菜单（含页码/选中态/状态栏）都建好了才放行重绘：
       放在函数中段会让选中态和电量条落到下一次刷新，白多画一帧。 */
    eeui_port_paint_release();
    eeui_port_lvgl_unlock();
}

extern "C" void eeui_port_launcher_status_tick(void)
{
    /* 桌面状态栏轻量刷新：时钟 / WiFi 信号 / 服务状态灯 / 电量（充电律动）。
       只动小部件、内部全带变化检测，不做整页重建——launcher 主循环每 500ms
       调一次。不能直接调 show_launcher：整页重绘会干扰麦克风唤醒检测
       （见 launcher.c 主循环里的注释），这是之前状态栏"冻住"的根源。 */
    if (s_ui_suspended) return;
    if (!eeui_port_lvgl_lock(100)) return;
    launcher_update_status();
    eeui_port_lvgl_unlock();
}

extern "C" void eeui_port_refresh_launcher(void)
{
    /* 桌面不在前台就什么都不做：show_launcher 会新建整个菜单盖到当前界面上。
       调用方（launcher_apps_refresh_task）已判过 launcher_is_active()，
       这里再判一次，防止中间态（刚被会话顶掉）误建菜单。 */
    if (s_launcher == NULL || !lv_obj_is_valid(s_launcher)) return;

    /* 强制整页重建：不能只比格子数量。
       改应用（原地覆盖）时数量不变，但图标/名字可能都换了；只走增量路径的话
       桌面上还是旧图标，用户会以为"改了没生效"。装/卸/改都是低频操作，
       重建一次的代价可以接受。置 -1 让 show_launcher 走整页重建分支。 */
    s_launcher_built_total = -1;

    int sel = s_launcher_sel;
    if (sel < 0) sel = 0;
    int total = launcher_apps_total_cells();
    if (sel >= total) sel = total > 0 ? total - 1 : 0;
    ESP_LOGI("eeui_port", "刷新桌面：重建（格子数 %d，选中 %d）", total, sel);
    eeui_port_show_launcher(sel);
}

extern "C" int eeui_port_launcher_cell_count(void)
{
    /* 只读一个 int，不加 LVGL 锁：调用方是菜单主循环，加锁反而会和
       refresh 任务里的 show_launcher 抢锁，把按键响应拖到下一帧。 */
    return s_launcher_built_total;
}

extern "C" void eeui_port_hide_launcher(void)
{
    /* 删菜单后紧接着要建目标页面：先冻结重绘，避免中间闪一帧空背景 */
    eeui_port_paint_hold(400);
    if (!eeui_port_lvgl_lock(300)) return;
    /* 菜单期间的 60fps 只服务滑动动画；关掉菜单立刻恢复 30fps，
       避免 AI 会话里表情动画白白翻倍占用 CPU。 */
    launcher_set_refr_period(LV_DEF_REFR_PERIOD);
    if (s_launcher && lv_obj_is_valid(s_launcher)) {
        lv_obj_del(s_launcher);
    }
    s_launcher = NULL;
    s_launcher_track = NULL;
    for (int i = 0; i < LAUNCHER_MAX_CELLS; i++) {
        s_launcher_cells[i] = NULL;
        s_launcher_plates[i] = NULL;
        s_launcher_cell_lbl[i] = NULL;
    }
    s_launcher_sel = -1;
    s_launcher_page = -1;
    for (int i = 0; i < 3; i++) s_launcher_wifi_arcs[i] = NULL;
    s_launcher_wifi_dot = NULL;
    s_launcher_clock = NULL;
    s_launcher_clock_min = -1;
    s_launcher_wifi_strength = -1;
    s_launcher_bat_fill = NULL;
    s_launcher_bat_bar = NULL;
    s_launcher_bat_term = NULL;
    s_launcher_bat_label = NULL;
    s_launcher_bat_pct_last = -2;
    s_launcher_offline = NULL;
    s_launcher_offline_shown = false;
    s_launcher_srv_dot = NULL;
    s_launcher_srv_state = -1;
    s_launcher_chg_state = -1;
    eeui_port_lvgl_unlock();
}

/* 全屏提示页：桌面入口指向的脚本没同步下来时，给一句人话而不是让 Lua 直接在
   空白画布上抛错。阻塞到 duration_ms 结束（调用方是 launcher 的入口任务，
   这里短暂阻塞不影响按键/音频），随后自行销毁并恢复重绘。
   样式与游戏出错页一致：主题底色 + 22px 标题 + 16px 正文。 */
extern "C" void eeui_port_show_hint(const char *title, const char *line1,
                                    const char *line2, uint32_t duration_ms)
{
    if (!s_lvgl_ready) {
        vTaskDelay(pdMS_TO_TICKS(duration_ms));
        return;
    }
    if (eeui_port_lvgl_lock(300)) {
        const ui_palette_t *pal = ui_theme_palette();
        lv_obj_t *panel = lv_obj_create(lv_scr_act());
        lv_obj_remove_style_all(panel);
        lv_obj_set_pos(panel, 0, 0);
        lv_obj_set_size(panel, LV_PCT(100), LV_PCT(100));
        lv_obj_set_style_bg_color(panel, lv_color_hex(pal->bg), 0);
        lv_obj_set_style_bg_opa(panel, LV_OPA_COVER, 0);
        lv_obj_set_style_radius(panel, 0, 0);
        lv_obj_clear_flag(panel, LV_OBJ_FLAG_SCROLLABLE);

        const int M = 16;
        lv_obj_t *t = lv_label_create(panel);
        lv_obj_set_width(t, s_screen_width - M * 2);
        lv_obj_set_pos(t, M, s_screen_height / 2 - 46);
        lv_obj_set_style_text_align(t, LV_TEXT_ALIGN_CENTER, 0);
        lv_obj_set_style_text_font(t, &font_puhui_22_4, 0);
        lv_obj_set_style_text_color(t, lv_color_hex(pal->text_strong), 0);
        lv_label_set_text(t, title ? title : "");

        const char *lines[2] = {line1, line2};
        int y = s_screen_height / 2 - 8;
        for (int i = 0; i < 2; i++) {
            if (!lines[i] || !lines[i][0]) continue;
            lv_obj_t *b = lv_label_create(panel);
            lv_obj_set_width(b, s_screen_width - M * 2);
            lv_obj_set_pos(b, M, y);
            lv_obj_set_style_text_align(b, LV_TEXT_ALIGN_CENTER, 0);
            lv_obj_set_style_text_font(b, &font_puhui_16_4, 0);
            lv_obj_set_style_text_color(b, lv_color_hex(pal->dim), 0);
            lv_label_set_text(b, lines[i]);
            y += 22;
        }
        lv_obj_move_foreground(panel);
        eeui_port_lvgl_unlock();

        vTaskDelay(pdMS_TO_TICKS(duration_ms));

        if (eeui_port_lvgl_lock(300)) {
            if (lv_obj_is_valid(panel)) lv_obj_del(panel);
            eeui_port_lvgl_unlock();
        }
        return;
    }
    vTaskDelay(pdMS_TO_TICKS(duration_ms));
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
#define IC_TITLE_Y 6
#define IC_SUB_Y   46
#define IC_ROW_Y0  44
#define IC_ROW_H   40
#define IC_ROW_STEP 44
#define IC_VIS_ROWS 4          /* 44 + 4*44 = 220，一屏 4 行；超过就跟着焦点滚 */
#define IC_AV_SIZE 26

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
    lv_obj_set_width(s_ic_title, 200);
    lv_obj_set_pos(s_ic_title, 12, IC_TITLE_Y);
    lv_obj_set_style_text_align(s_ic_title, LV_TEXT_ALIGN_LEFT, 0);
    lv_obj_set_style_text_font(s_ic_title, &font_puhui_22_4, 0);
    lv_obj_set_style_text_color(s_ic_title, lv_color_hex(pal->text_strong), 0);
    lv_label_set_long_mode(s_ic_title, LV_LABEL_LONG_DOT);

    /* 头部 1px 分隔线：好友页原来是一行居中小字飘在白底上，
       和设置页完全不是一个体系；改成 22px 标题 + 细线，两页看着是一家人 */
    lv_obj_t *ic_div = lv_obj_create(s_ic_root);
    lv_obj_remove_style_all(ic_div);
    lv_obj_set_pos(ic_div, 12, 38);
    lv_obj_set_size(ic_div, 216, 1);
    lv_obj_set_style_bg_color(ic_div, lv_color_hex(pal->track), 0);
    lv_obj_set_style_bg_opa(ic_div, LV_OPA_COVER, 0);
    lv_obj_clear_flag(ic_div, LV_OBJ_FLAG_SCROLLABLE);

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
        lv_obj_set_pos(row, 12, IC_ROW_Y0 + i * IC_ROW_STEP);
        lv_obj_set_size(row, 216, IC_ROW_H);
        lv_obj_set_style_radius(row, 12, 0);
        lv_obj_set_style_bg_color(row, lv_color_hex(pal->card), 0);
        lv_obj_set_style_bg_opa(row, LV_OPA_COVER, 0);
        lv_obj_set_style_border_width(row, 1, 0);
        lv_obj_set_style_border_color(row, lv_color_hex(pal->accent), 0);
        lv_obj_set_style_pad_all(row, 0, 0);
        lv_obj_clear_flag(row, LV_OBJ_FLAG_SCROLLABLE);
        lv_obj_add_flag(row, LV_OBJ_FLAG_HIDDEN);
        s_ic_rows[i] = row;

        /* 圆形首字头像：未选中用次要色底，字用白色 */
        lv_obj_t *av = lv_obj_create(row);
        lv_obj_remove_style_all(av);
        lv_obj_set_pos(av, 8, (IC_ROW_H - IC_AV_SIZE) / 2);
        lv_obj_set_size(av, IC_AV_SIZE, IC_AV_SIZE);
        lv_obj_set_style_radius(av, LV_RADIUS_CIRCLE, 0);
        lv_obj_set_style_bg_color(av, lv_color_hex(pal->accent_bg), 0);
        lv_obj_set_style_bg_opa(av, LV_OPA_COVER, 0);
        lv_obj_clear_flag(av, LV_OBJ_FLAG_SCROLLABLE);
        s_ic_row_av[i] = av;

        lv_obj_t *avtxt = lv_label_create(av);
        lv_obj_align(avtxt, LV_ALIGN_CENTER, 0, 0);
        lv_obj_set_style_text_font(avtxt, &font_puhui_16_4, 0);
        lv_obj_set_style_text_color(avtxt, lv_color_hex(pal->accent), 0);
        lv_label_set_text(avtxt, "");
        s_ic_row_av_txt[i] = avtxt;

        lv_obj_t *nm = lv_label_create(row);
        lv_obj_set_pos(nm, 44, (IC_ROW_H - 20) / 2);
        lv_obj_set_width(nm, 92);
        lv_obj_set_style_text_font(nm, &font_puhui_16_4, 0);
        lv_obj_set_style_text_color(nm, lv_color_hex(pal->text), 0);
        lv_label_set_long_mode(nm, LV_LABEL_LONG_DOT);
        lv_label_set_text(nm, "");
        s_ic_row_name[i] = nm;

        lv_obj_t *st = lv_label_create(row);
        lv_obj_set_pos(st, 146, (IC_ROW_H - 20) / 2);
        lv_obj_set_width(st, 60);
        lv_obj_set_style_text_align(st, LV_TEXT_ALIGN_RIGHT, 0);
        lv_obj_set_style_text_font(st, &font_puhui_16_4, 0);
        lv_obj_set_style_text_color(st, lv_color_hex(pal->dim), 0);
        lv_label_set_text(st, "");
        s_ic_row_state[i] = st;
    }

    s_ic_empty = lv_label_create(s_ic_root);
    lv_obj_set_width(s_ic_empty, 216);
    lv_obj_set_pos(s_ic_empty, 12, IC_ROW_Y0 + 6);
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
        /* 一屏只放得下 IC_VIS_ROWS 行：焦点走出可视区时整列表上移。
           原来 8 行按固定步进往下排，第 5 行以后直接画到屏幕外，
           好友一多就"看不见但选得到" */
        int top = 0;
        if (count > IC_VIS_ROWS) {
            top = selected - IC_VIS_ROWS + 1;
            if (top < 0) top = 0;
            if (top > count - IC_VIS_ROWS) top = count - IC_VIS_ROWS;
        }
        for (int i = 0; i < IC_ROW_MAX; i++) {
            lv_obj_t *row = s_ic_rows[i];
            if (row == NULL || !lv_obj_is_valid(row)) continue;
            int slot = i - top;
            if (i >= count || slot < 0 || slot >= IC_VIS_ROWS) {
                lv_obj_add_flag(row, LV_OBJ_FLAG_HIDDEN);
                continue;
            }
            lv_obj_set_pos(row, 12, IC_ROW_Y0 + slot * IC_ROW_STEP);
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
                                          lv_color_hex(sel ? pal->accent : pal->accent_bg), 0);
            }
            if (s_ic_row_av_txt[i] && lv_obj_is_valid(s_ic_row_av_txt[i])) {
                lv_obj_set_style_text_color(s_ic_row_av_txt[i],
                                            lv_color_hex(sel ? pal->on_accent : pal->accent), 0);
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

            /* 白卡常驻 + 选中转淡蓝底 / 强调描边：
               原来未选中是"透明行"，浅底上根本看不出这是一行 */
            lv_obj_set_style_bg_color(row, lv_color_hex(sel ? pal->card_sel : pal->card), 0);
            lv_obj_set_style_bg_opa(row, LV_OPA_COVER, 0);
            lv_obj_set_style_border_color(row,
                                          lv_color_hex(sel ? pal->accent : pal->border), 0);
            lv_obj_set_style_border_width(row, 1, 0);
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
        lv_obj_set_pos(row, 12, IC_ROW_Y0 + i * IC_ROW_STEP);
        if (s_ic_row_av[i] && lv_obj_is_valid(s_ic_row_av[i])) {
            lv_obj_set_style_bg_color(s_ic_row_av[i],
                                      lv_color_hex(sel ? pal->accent : pal->accent_bg), 0);
        }
        if (s_ic_row_av_txt[i] && lv_obj_is_valid(s_ic_row_av_txt[i])) {
            lv_obj_set_style_text_color(s_ic_row_av_txt[i],
                                        lv_color_hex(sel ? pal->on_accent : pal->accent), 0);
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
        lv_obj_set_style_bg_color(row, lv_color_hex(sel ? pal->card_sel : pal->card), 0);
        lv_obj_set_style_bg_opa(row, LV_OPA_COVER, 0);
        lv_obj_set_style_border_color(row,
                                      lv_color_hex(sel ? pal->accent : pal->border), 0);
        lv_obj_set_style_border_width(row, 1, 0);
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

        /* 卡片 204×148，按运行时逻辑分辨率居中（原来按 240×240 写死 18,46） */
        lv_obj_t *card = lv_obj_create(s_missed_root);
        lv_obj_remove_style_all(card);
        lv_obj_set_size(card, 204, 148);
        lv_obj_center(card);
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

        /* 卡片 204×160，按运行时逻辑分辨率居中（原来按 240×240 写死 18,40） */
        lv_obj_t *card = lv_obj_create(s_msgpopup_root);
        lv_obj_remove_style_all(card);
        lv_obj_set_size(card, 204, 160);
        lv_obj_center(card);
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
   头像颜色随主题：自己 = 强调色，好友 = 次要色；气泡配色固定微信绿/白。
   头像里放名字首字，由 s_chat_peer_initial 缓存（每帧从标题重算一次）。 */
static char s_chat_peer_initial[8] = {0};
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

    /* 首字头像：好友取名字第一个字（和好友列表同一个取字函数），自己固定「我」。
       之前这里只有一个纯色圆，空得像加载失败。 */
    lv_obj_t *t = lv_label_create(av);
    lv_obj_set_style_text_font(t, &font_puhui_16_4, 0);
    lv_obj_set_style_text_color(t, lv_color_hex(0xFFFFFF), 0);
    lv_obj_align(t, LV_ALIGN_CENTER, 0, 0);
    if (mine) {
        lv_label_set_text(t, "我");
    } else if (s_chat_peer_initial[0]) {
        lv_label_set_text(t, s_chat_peer_initial);
    } else {
        lv_label_set_text(t, "友");
    }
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

    /* 好友首字：标题就是对方名字，每帧刷新一次（服务端改名后能跟着变） */
    ic_avatar_first_char(title, s_chat_peer_initial, sizeof(s_chat_peer_initial));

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
