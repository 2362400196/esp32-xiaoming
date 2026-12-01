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
 * 丢弃所有待处理事件（游戏切换状态、重开一局前调用）。
 * 只清队列，不改抑制窗口。
 */
void keys_flush_events(void);

/**
 * 当前是否处于"输入抑制"窗口（进入游戏/重开后，直到按键全部松开）。
 * 抑制期间 keys_poll_event 取不到新事件，keys_a_down/keys_b_down 返回 false。
 * 游戏里做"等玩家松手"提示时可用来判断。
 */
bool keys_input_suppressed(void);

/**
 * 查询 A 键当前是否按住（游戏模式，供蓄力类玩法使用）
 * 抑制窗口内恒为 false。
 */
bool keys_a_down(void);

/**
 * 查询 B 键当前是否按住（游戏模式，供加速/转向类玩法使用）
 * 抑制窗口内恒为 false。
 */
bool keys_b_down(void);

/**
 * 当前是否有 UI 正在占用 BOOT 键（功能菜单 / 设置页 / 对讲 / 未接弹窗 / OTA 弹窗与进度页）。
 * wakeup 按键唤醒任务用它判断：UI 占用期间的按键（含松手）不得升级为一次 AI 唤醒。
 * 统一入口，避免每个界面各写一套抑制窗口。
 */
bool keys_boot_owned_by_ui(void);

/* ==================== 消抖边沿读取（所有界面共用） ==================== */
/*
 * 机械按键（尤其 BOOT）松手时会有 1~5ms 的抖动：直接用 gpio_get_level()
 * 做边沿判断，一次按压会被识别成"按下-松开-按下-松开"，表现就是
 * "BOOT 确认两次 / 按一下菜单翻两格"。这里统一按"连续 N 次采样一致
 * 才认账"消抖，各界面只消费 press/release 事件。
 *
 * 用法（20ms 轮询为例，约 40ms 消抖）：
 *   keys_edge_t e; keys_edge_init(&e, gpio);
 *   for (;;) {
 *       int ev = keys_edge_poll(&e);
 *       if (ev == KEYS_EDGE_PRESS) { ... }
 *       else if (ev == KEYS_EDGE_RELEASE) { ... }
 *       vTaskDelay(pdMS_TO_TICKS(20));
 *   }
 */
#define KEYS_EDGE_NONE     0
#define KEYS_EDGE_PRESS    1
#define KEYS_EDGE_RELEASE  2
#define KEYS_EDGE_STABLE   2   /* 连续 2 次采样一致才更新稳定电平 */

typedef struct {
    int gpio;
    int raw;        /* 上一次原始电平 */
    int stable;     /* 消抖后的稳定电平：0=按下 1=松开 */
    int cnt;
    bool inited;
} keys_edge_t;

/** 初始化（gpio<0 时 poll 永远返回 NONE） */
void keys_edge_init(keys_edge_t *e, int gpio);

/** 轮询一次，返回 KEYS_EDGE_PRESS / RELEASE / NONE。须按固定周期调用 */
int keys_edge_poll(keys_edge_t *e);

/** 消抖后的当前状态：true = 按下 */
bool keys_edge_down(const keys_edge_t *e);

/** 强制同步到当前电平（进入界面时用，避免"进入时已按住"被当成一次按下） */
void keys_edge_sync(keys_edge_t *e);

#ifdef __cplusplus
}
#endif
