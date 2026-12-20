/**
 * esp32s3_breadboard_2_8_lcd 板型定义
 *
 * ESP32-S3 面包板 + 2.8 寸 SPI TFT（240x320 竖屏，ST7789 类控制器）
 *
 * 与 esp32s3_breadboard_1.54_lcd 同一套面包板接线，只换屏：
 * | 功能        | GPIO | 说明                                        |
 * |-------------|------|---------------------------------------------|
 * | LCD CS      | 9    |                                             |
 * | LCD DC      | 13   |                                             |
 * | LCD CLK     | 38   | SPI2 时钟                                   |
 * | LCD MOSI    | 39   | SPI2 数据                                   |
 * | LCD BL      | 16   | LEDC PWM 调光，0-100%                       |
 * | LCD RST     | -1   | 接模块复位脚或直接接 3V3（驱动走软件复位）  |
 *
 * 颜色反相：这块 2.8 寸 240x320（蓝板 2.8'TFT_LCD）**不需要** INVON。
 * 实测开反相后整屏呈负片：粉发变青绿、白色披风变棕色、浅肤色脸变黑。
 * 若换成品相反相的 IPS 屏（白底变黑底、颜色像底片），把 invert 改 true 重编。
 *
 * 音频方案由 Kconfig → 音频编解码器 选择（与板型独立）：
 *   - I2S 直连：INMP441 数字麦 + MAX98357 数字功放
 *   - ES8311：ES8311 编解码器 + NS4150B 功放（全双工 I2S）
 *
 * UI 侧：框架按 s_screen_height 自适应，240x320 时多出的 80px 会均分到
 * 桌面网格、聊天列表、OTA 进度页等纵向布局里，无需另做一套界面。
 */
/// @meta chip=esp32s3 vendor=espressif series=esp32s3_breadboard
#pragma once

#include "boards/defs/board_templates.h"

static const board_config_t BOARD_CONFIG = {
    .name        = "esp32s3_breadboard_2.8_lcd",
    .description = "ESP32-S3 面包板 (2.8寸 LCD 240x320)",

    BOARD_BASE_ESP32S3(0),
    // cs=9, dc=13, clk=38, mosi=39, 背光=16, invert=false（此屏不需要反相）
    BOARD_DISPLAY_ST7789_240X320_BL(9, 13, 38, 39, 16, false),
    // 无电池检测；A 键 GPIO46、B 键 GPIO45（与 1.54 面包板接线一致）
    // 注意：这两个键不能省！launcher_run() 在 volume_up/down 为 -1 时会直接返回，
    // 开机菜单根本不创建，而 AI 界面此时已被挂起 → 屏幕只剩底色（看起来一片白）。
    BOARD_BATTERY_KEYS(-1, 0, 46, 45),
    BOARD_SD_CARD(-1, -1, -1),
    BOARD_SERVICE_SELF_HOSTED(),
    BOARD_EXTRAS_NONE(),
    BOARD_DISPLAY_ROTATE(0),
};
