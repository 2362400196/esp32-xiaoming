/**
 * settings_mode.h - 设置页（WiFi 网络 / 关于）
 */
#pragma once

#include <stdbool.h>

#ifdef __cplusplus
extern "C" {
#endif

/** 进入设置页（阻塞，长按 BOOT 返回功能选择菜单） */
void settings_mode_enter(void);

/** 设置页是否正在前台（供按键归属判断：BOOT 归设置页，不触发 AI 唤醒） */
bool settings_mode_is_active(void);

#ifdef __cplusplus
}
#endif
