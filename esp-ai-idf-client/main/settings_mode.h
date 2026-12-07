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

/* ── 微信绑定（设置页「微信绑定」项，绑定数据由服务端下发） ── */

/* settings_mode_wx_bind_event 的 event 参数 */
#define WX_BIND_EV_QR        0   /* 服务端下发二维码数据：code = 6 位配对码 */
#define WX_BIND_EV_FAIL      1   /* 插件未启用 / 处理失败：msg = 提示语 */
#define WX_BIND_EV_SUCCESS   2   /* 微信端绑定完成（配对码消费或扫码确认） */
#define WX_BIND_EV_QR_LOGIN  3   /* 设备引导扫码登录：code = ilink 确认 URL，设备本地生成二维码 */
#define WX_BIND_EV_SCANNED   4   /* 用户已扫码，等待微信内确认：msg = 进度提示 */

/**
 * 推送微信绑定事件到设置页（bind_commands.c 收到服务端指令后调用）。
 * 设置页在前台时直接刷新绑定页；返回 true 表示已接管显示，
 * 返回 false（设置页没开）时调用方自行走整屏文本兜底。
 */
bool settings_mode_wx_bind_event(int event, const char *code, const char *msg);

#ifdef __cplusplus
}
#endif
