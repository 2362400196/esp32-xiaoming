#pragma once

#include <stdbool.h>

#ifdef __cplusplus
extern "C" {
#endif

/**
 * 本地音量按键初始化（板型配置了 volume_up_gpio / volume_down_gpio 才生效）
 * 短按步进 10%，长按 700ms 后连续调节，松开时写入 NVS 持久化。
 */
void keys_init(void);

/**
 * 切换游戏模式：开启后 A/B 键不再调节音量，改为产生按键事件交给 Lua 游戏读取。
 */
void keys_set_game_mode(bool on);
bool keys_game_mode_active(void);

/**
 * 标记"当前正在跑某个游戏"（由 menu.lua 在 dofile 前后设置）
 * 用于区分 BOOT 长按语义：游戏中=返回菜单，菜单中=退出游戏模式
 */
void keys_set_in_game(bool on);
bool keys_in_game(void);

/**
 * 向游戏事件队列投递一个事件（wakeup 用它把 BOOT 短按/长按送进 Lua）
 * @return 成功投递 true
 */
bool keys_push_event(char ev);

/**
 * 读取一个待处理的按键事件（游戏模式）。
 * @return 'a' / 'b'（短按），'l'（长按 B 800ms，用于返回菜单），无事件返回 0
 */
char keys_poll_event(void);

/**
 * 查询 A 键当前是否按住（游戏模式，供蓄力类玩法使用）
 */
bool keys_a_down(void);

/**
 * 查询 B 键当前是否按住（游戏模式，供加速/转向类玩法使用）
 */
bool keys_b_down(void);

/**
 * 当前是否有 UI 正在占用 BOOT 键（功能菜单 / 设置页 / 对讲 / 未接弹窗 / OTA 弹窗与进度页）。
 * wakeup 按键唤醒任务用它判断：UI 占用期间的按键（含松手）不得升级为一次 AI 唤醒。
 * 统一入口，避免每个界面各写一套抑制窗口。
 */
bool keys_boot_owned_by_ui(void);

#ifdef __cplusplus
}
#endif
