/*
 * SPDX-FileCopyrightText: 2026 Espressif Systems (Shanghai) CO LTD
 *
 * SPDX-License-Identifier: Apache-2.0
 */
#pragma once

#include "lua.h"

#ifdef __cplusplus
extern "C" {
#endif

/**
 * @brief 打开 net 模块（HTTP 下载：net.base/online/get/save）
 */
int luaopen_net(lua_State *L);

#ifdef __cplusplus
}
#endif
