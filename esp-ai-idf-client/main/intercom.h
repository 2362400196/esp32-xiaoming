/**
 * intercom.h - 语音对讲（好友打电话）
 *
 * 设备端负责：
 *   - 主菜单第 4 项进入好友列表（A/B 选择、BOOT 拨号）
 *   - 来电全局弹窗（BOOT 接听，长按 BOOT 拒绝）
 *   - 通话中全双工音频：AFE AEC 后的 PCM 上行，对端 PCM 直接播放
 *   - 通话中 BOOT 挂断
 * 服务端通过 WebSocket JSON 信令驱动状态（intercom_*）。
 */
#pragma once

#include <stdbool.h>

#include "cJSON.h"

#ifdef __cplusplus
extern "C" {
#endif

/** 从主菜单进入对讲（拉取好友列表并显示） */
void intercom_open(void);

/** 当前对讲界面是否处于激活状态（wakeup 用它屏蔽 BOOT 唤醒/长按） */
bool intercom_is_active(void);

/** 处理服务端下发的对讲 JSON 消息（websocket.c 文本消息分发调用） */
void intercom_handle_json(cJSON *root);

/** 口述识别结果回调（服务端听写模式经 instruct intercom_iat_result 下发） */
void intercom_on_iat_result(const char *text);

/** 服务端 session_end：复位可能卡住的听写"聆听中"状态 */
void intercom_on_session_end(void);

/** WebSocket 断开：结束当前通话/界面 */
void intercom_on_disconnected(void);

#ifdef __cplusplus
}
#endif
