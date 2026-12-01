/**
 * weather_app.h - 天气应用（全屏页面）
 *
 * 从功能菜单进入，长按 BOOT 退出。数据由服务端 /sdk/weather 提供
 * （高德实况+预报，体感/气压在服务端补算），设备端只负责画界面。
 */
#pragma once

#ifdef __cplusplus
extern "C" {
#endif

/** 进入天气应用（阻塞，长按 BOOT 退出后返回） */
void weather_app_enter(void);

#ifdef __cplusplus
}
#endif
