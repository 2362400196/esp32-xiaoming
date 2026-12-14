/**
 * lua_module_device.h - Lua 通用设备指令桥
 *
 * 让脚本用一条通路控制设备的全部 instruct 指令，并提供能力分级、
 * 资源锁、上行事件订阅、常驻脚本退出信号。
 */
#ifndef LUA_MODULE_DEVICE_H
#define LUA_MODULE_DEVICE_H

#include <stdbool.h>
#include <stdint.h>

#include "lua.h"

#ifdef __cplusplus
extern "C" {
#endif

/* 能力等级：数字越大权限越高，脚本只能调用 <= 当前等级的指令。
 *
 * 注意：指令**本身的**等级来自固件注册表（command_entry_t.cap，未标注的
 * 一律按 TRUSTED 处理），这里只是脚本当前持有的权限等级（s_level）。
 *
 * 默认 STANDARD，**脚本不能自行提权**：device.set_level(2) 会失败并返回
 * "needs user/server authorization"。提权必须由外部调用
 * lua_module_device_grant_level()（服务端指令或用户按键确认），
 * 且授权只对当次运行有效（每次加载模块清零）。 */
#define LUA_DEV_LEVEL_READONLY 0  /* 只看不动 */
#define LUA_DEV_LEVEL_STANDARD 1  /* 可逆的日常操作（默认） */
#define LUA_DEV_LEVEL_TRUSTED  2  /* 不可逆/影响可用性 */

/**
 * 外部提权：把脚本权限等级提到 level（并持久化到 NVS）。
 *
 * 只有服务端下发的指令或用户明确确认才可以调用——不要在任何脚本可达的
 * 路径上直接暴露它，否则等级栅栏形同虚设。
 */
void lua_module_device_grant_level(int level);

/** 注册 Lua 模块（device）。由 register_lua_modules() 调用。 */
int luaopen_lua_module_device(lua_State *L);

/**
 * 上行事件入队（线程安全，不触碰 Lua 状态）。
 *
 * 在 websocket 指令分发处调用。事件只 memcpy 进环形队列，脚本用
 * device.poll()/device.wait() 取出并分发给自己的回调 —— 绝不在 ws 任务里
 * 直接调 Lua，那个任务和脚本任务不是同一个，跨任务动 lua_State 必崩。
 */
void lua_module_device_dispatch_event(const char *type, const char *command_id,
                                      const void *json);

/** 请求常驻脚本退出（stop_lua / daemon_stop 调用），脚本用 device.stopping() 看到 */
void lua_module_device_request_stop(void);

/** 清除停止位（新脚本开始执行前调用，避免上一轮的停止位把新脚本立刻结束） */
void lua_module_device_clear_stop(void);

#ifdef __cplusplus
}
#endif

#endif /* LUA_MODULE_DEVICE_H */