/**
 * eeui_port.h - EEUI 表情显示移植接口（C 接口）
 *
 * 移植自 Arduino esp-ai-emo-ui 库（eeui.h / eeui.cpp）
 * 将 LVGL 8.4 + TFT_eSPI 实现移植为 ESP-IDF + esp_lcd 实现
 *
 * C 代码（display.c 等）通过这些 extern "C" 接口调用 C++ 实现的 EEUI 功能
 */
#pragma once

#include "esp_err.h"
#include <stdbool.h>
#include <stdint.h>
#include <stddef.h>

#ifdef __cplusplus
extern "C" {
#endif

/**
 * 初始化 EEUI 显示系统
 * 内部完成: LVGL 初始化、显示驱动注册、LVGL 任务创建、根容器创建
 * @return ESP_OK 或错误码
 */
esp_err_t eeui_port_init(void);

/**
 * 渲染表情（按名称，对应 Arduino eeui.render_gif_by_name）
 * @param name 表情名称: "联网中"/"聆听中"/"说话中"/"休息中"/"快乐"/"伤心"/"愤怒" 等
 */
void eeui_port_render_emotion(const char *name);

/**
 * 设置顶部状态文字（对应 Arduino eeui.set_status_text）
 * @param text 状态文字，如 "休息中"、"聆听中"
 * @param need_ani 是否需要滑入动画
 * @param align 对齐方式: "top_left" 或 "bottom_center"
 */
void eeui_port_set_status_text(const char *text, bool need_ani, const char *align);

/**
 * 设置底部滚动字幕（对应 Arduino eeui.set_bottom_scrolling_text）
 * 用于显示 ASR 文本、LLM 回复、歌词
 * @param text 字幕文本
 */
void eeui_port_set_bottom_text(const char *text);

/**
 * 设置背光亮度（对应 Arduino set_brightness / ledcWrite）
 * @param percent 0-100
 */
void eeui_port_set_brightness(int percent);

/**
 * 渲染电量图标
 * @param percent 0-100
 * @return 1 已更新到界面；0 未更新（LVGL 未就绪或加锁失败，调用方应稍后重试）
 */
int eeui_port_render_battery(int percent);

/**
 * 隐藏电量图标
 */
void eeui_port_hide_battery(void);

/**
 * 设置充电状态：充电中在电池内显示闪烁闪电
 * @param charging true=充电中
 */
void eeui_port_set_charging(bool charging);

/**
 * 渲染音量条
 * @param volume 0.0-1.0
 */
void eeui_port_render_volume(float volume);

/**
 * 渲染信号强度
 * @param strength 0-3
 */
void eeui_port_render_signal(int strength);

/**
 * 等待 LVGL 初始化完成
 */
void eeui_port_wait_init(void);

/**
 * 设置工具状态文字（底部，与字幕同位置但独立标签）
 * 显示时覆盖字幕区域，不影响字幕数据
 * @param text 工具状态文字，如 "正在调用xx工具..."
 */
void eeui_port_set_tool_status_text(const char *text);

/**
 * 清除工具状态文字（字幕恢复可见）
 */
void eeui_port_clear_tool_status(void);

/**
 * 渲染 OTA 升级圆形进度条（对应 Arduino eeui.render_ota_percent）
 * 使用 LVGL arc 控件创建圆形进度环 + 百分比文字
 * @param percent 0-100
 */
void eeui_port_render_ota_percent(int percent);
/**
 * 清除 OTA 进度条（升级完成或失败后调用）
 */
void eeui_port_clear_ota_progress(void);

/** 升级页是否在前台（无锁读取；功能菜单/按键据此让位） */
bool eeui_port_ota_visible(void);

/**
 * 更新升级页底部状态文字
 * @param text   状态文案，如"升级完成，正在重启"
 * @param failed true 时进度环与百分比变红（失败态）
 */
void eeui_port_ota_set_status(const char *text, bool failed);

/**
 * 更新升级进度页的版本/文件名提示行（下载开始后调用，覆盖默认文案）
 */
void eeui_port_ota_set_info(const char *text);

/**
 * 显示"发现新版本"询问弹窗（确定 / 取消）
 * @param version   新版本标识（bin_id 前 8 位或版本名）
 * @param size_text 文件大小文本，如 "5.7 MB"，传空则不显示该行
 * @param notes     升级内容说明，传空则用通用文案
 */
void eeui_port_ota_prompt_show(const char *version, const char *size_text, const char *notes);
/** 高亮选项：0=确定 1=取消 */
void eeui_port_ota_prompt_choice(int idx);
/** 关闭询问弹窗（不改动底层界面） */
void eeui_port_ota_prompt_hide(void);

/**
 * 显示绑定码提示弹窗（确认 / 取消），交互与升级询问弹窗一致：
 * 短按 BOOT 切换选项，长按 BOOT 确认；两个选项都只收起弹窗。
 * @param code 绑定码文本（为空时显示占位提示）
 */
void eeui_port_bind_prompt_show(const char *code);
/** 高亮选项：0=确认 1=取消 */
void eeui_port_bind_prompt_choice(int idx);
/** 关闭绑定码提示弹窗 */
void eeui_port_bind_prompt_hide(void);
/** 弹窗打开期间绑定码过期换新码时刷新显示（仅改文字，不重建弹窗） */
void eeui_port_bind_prompt_update_code(const char *code);

/**
 * 显示音乐播放器覆盖层（白色全屏，音符 + "正在播放音乐"）
 * 播放网络音乐时调用
 */
void eeui_port_show_music_player(void);

/**
 * 隐藏音乐播放器覆盖层
 * 停止播放网络音乐时调用
 */
void eeui_port_hide_music_player(void);

/**
 * 音乐播放器 UI - 设置歌曲信息和艺术家
 * @param song 歌曲名
 * @param artist 艺术家名
 */
void eeui_port_music_set_song_info(const char *song, const char *artist);

/**
 * 音乐播放器 UI - 更新歌词（当前行 + 下一行）
 * @param current_lyric 当前歌词（可见）
 * @param next_lyric 下一句歌词（灰色）
 */
void eeui_port_music_update_lyrics(const char *current_lyric, const char *next_lyric);

/**
 * 音乐播放器 UI - 更新播放进度
 * @param current_ms 当前播放位置（毫秒）
 * @param total_ms 总时长（毫秒）
 */
void eeui_port_music_update_progress(uint32_t current_ms, uint32_t total_ms);

/**
 * 音乐播放器 UI - 销毁覆盖层（彻底清理）
 */
void eeui_port_music_destroy(void);

/**
 * 显示表情下载中全屏提示
 * 下载表情包时调用，覆盖整个屏幕显示"表情下载中..."文字
 */
void eeui_port_show_emo_downloading(void);

/**
 * 设置表情下载进度（0-100），下载线程每下完一个文件调用一次。
 * 只写一个 volatile 变量，真正的 UI 刷新由 LVGL 任务里的定时器完成，
 * 因此可以安全地在下载任务里调用。
 * @param percent 0-100，只增不减
 */
void eeui_port_set_emo_download_progress(int percent);

/**
 * 隐藏表情下载中提示，恢复之前的表情状态
 */
void eeui_port_hide_emo_downloading(void);

/**
 * 获取 LVGL 互斥锁（供外部模块如 Lua 脚本安全操作 LVGL）
 * @param timeout_ms 超时毫秒
 * @return true=获取成功, false=超时
 */
bool eeui_port_lvgl_lock(uint32_t timeout_ms);

/**
 * 获取 LVGL 显示设备句柄，用于屏幕旋转等操作
 */
void *eeui_port_get_display(void);
void *eeui_port_get_lcd_panel(void);
void *eeui_port_get_panel_io(void);

/**
 * 释放 LVGL 互斥锁
 */
void eeui_port_lvgl_unlock(void);

/**
 * 通用卡片渲染（show_card 指令）
 * @param json_str JSON 描述的卡片（协议见 eeui_port.cpp show_card 模块注释）
 * 原生 LVGL 渲染，支持大号数字字体/中文字体/天气符号；
 * 卡片在会话边界（唤醒/会话结束）由 eeui_port_clear_cards 清除。无屏板型自动忽略。
 */
void eeui_port_show_card(const char *json_str);

/**
 * 显示图片（show_image 指令）
 * @param json_str JSON: {"url":"http://...或data:image/jpeg;base64,...","w":宽,"h":高}
 *   - url 为 HTTP(S) URL 或 base64 data URL
 *   - w/h 可选（缺省时固件下载后从 JPEG 头解析）
 * 固件下载 JPEG → 解码为 RGB565A8 → LVGL lv_image 全屏渲染。
 * 图片对象随 show_card 卡片一同在会话边界清除。无屏板型自动忽略。
 */
void eeui_port_show_image(const char *json_str);

/**
 * 本地视频播放（firmware video_play 指令使用）
 *
 * 与 show_image 的区别：不下载、不每帧重建 LVGL 对象，播放器把 JPEG 帧
 * 直接交给这里解码到轮换的 PSRAM 像素缓冲，再刷新同一个 lv_image。
 * 调用顺序：video_begin → video_frame × N → video_end。
 * 无屏板型返回 ESP_ERR_INVALID_STATE，调用方应降级/放弃播放。
 */
esp_err_t eeui_port_video_begin(void);
esp_err_t eeui_port_video_frame(const uint8_t *jpeg_data, size_t jpeg_len);
void eeui_port_video_end(void);
bool eeui_port_video_active(void);

/**
 * 视频/UI 画布尺寸（逻辑分辨率，像素）
 *
 * 就是 s_screen_width x s_screen_height：普通板型等于面板分辨率；横屏板型
 * （板型写了 display_width=320/display_height=240 + display_rotate=90）是
 * 320x240，播放器按它做分辨率校验/等比放大，正好铺满整屏。
 */
void eeui_port_video_canvas_size(int *w, int *h);

/**
 * 当前板型是否「逻辑横屏 + 面板物理竖屏」（板型 display_rotate = 90/270）
 *
 * 为真时 flush 与视频直推都会在内容侧转置成面板竖屏方向再写屏，面板
 * MADCTL 始终 0x00；此时硬件旋转指令（set_rotation）不生效。
 */
bool eeui_port_display_sw_rotated(void);

/**
 * 写面板 MADCTL(0x36) 并记录当前方向
 *
 * 视频旋屏（板型 video_rotate）内部靠它切横向/还原竖屏；硬件旋转指令
 * （set_rotation）也应走这里，保证视频结束能还原成用户设置的方向。
 */
esp_err_t eeui_port_panel_set_madctl(uint8_t madctl);

/**
 * 直推帧模式（绕开 LVGL 合成，等价于"硬解后直接 esp_lcd_panel_draw_bitmap 推屏"）
 *
 * 与上面的 lv_image 路径的差别：
 *   - 播放期间暂停 LVGL 重绘定时器（ST7789 自带 GRAM，画面不会清空），
 *     整条 SPI 总线只服务视频帧，不和 UI 合成抢带宽；
 *   - JPEG 解码成 RGB565_BE（屏幕字节序），直接交给 esp_lcd_panel_draw_bitmap
 *     整帧推屏，不经 LVGL 的脏区/条带/字节交换；
 *   - 帧缓冲放在 PSRAM 并开 psram_dma_direct，DMA 直接读 PSRAM，
 *     不再逐帧 malloc 内部堆临时缓冲（115KB/帧，内部堆分不出来）；
 *   - 三缓冲轮换，解码下一帧与上一帧 DMA 并行。
 * 调用顺序：video_direct_begin → video_direct_frame × N → video_direct_end。
 * decode_us / wait_us 回传每帧的解码与 DMA 反压耗时（诊断 fps 上限用）。
 */
esp_err_t eeui_port_video_direct_begin(void);
esp_err_t eeui_port_video_direct_frame(const uint8_t *jpeg_data, size_t jpeg_len,
                                       int *decode_us, int *wait_us);
void eeui_port_video_direct_end(void);

/**
 * 直推路径的画面 OSD：右上角实时帧率（14.8fps 跳1 丢0）
 *
 * 默认开启（编译期宏 VIDEO_FPS_OSD，见 eeui_port.cpp）。帧率取"最近 1 秒实际
 * 上屏帧数"，每秒重排一次文本；每帧只把这一小块贴进 RGB565 帧缓冲，不碰
 * 解码/缩放/转置/推屏主逻辑。lv_image 回退路径不画 OSD。
 * feed() 喂的是调用方每秒统计里的帧率/跳帧/丢帧（跳/丢 0~99，超出按 99 显示），
 * 屏幕上显示的就是串口统计那一行的数字（两套 1 秒窗口各算各的会差 ±1 帧）。
 */
void eeui_port_video_osd_feed(int fps_x10, uint32_t skip, uint32_t drop);
void eeui_port_video_osd_enable(bool on);
/* 暂停/定格时把 OSD 那块区域还原成原始像素，屏幕上不留数字残影 */
void eeui_port_video_osd_clear(void);

/**
 * 清除 show_card 卡片（会话边界调用：唤醒/会话结束/断线时恢复表情显示）
 * 会话内（TTS 播报等表情变化）卡片保持显示，不会被清除
 */
void eeui_port_clear_cards(void);

/**
 * 清除屏幕上的临时绘制：show_card 卡片 + Lua 脚本创建的对象。
 * 保留 s_container / s_launcher 等系统级对象（桌面菜单与状态栏不能用
 * 「删掉 scr 下除 container 外的全部子对象」这种方式清，那会把桌面一起删掉）。
 */
void eeui_port_clear_overlays(void);

/** 当前屏幕逻辑宽/高（无屏板型返回 0），供旋转等指令判断是否需要交换窗口 */
int eeui_port_get_screen_width(void);
int eeui_port_get_screen_height(void);

/**
 * 设置机器人模式（只显示表情，隐藏所有文字/图标/横条）
 * @param enabled true=机器人模式（纯表情），false=正常模式
 */
void eeui_port_set_robot_mode(bool enabled);

/**
 * 查询当前是否处于机器人模式
 * @return true=机器人模式
 */
bool eeui_port_is_robot_mode(void);

/**
 * 显示开机选择菜单（AI 聊天 / 游戏 / 电子书 / 对讲）
 * @param selected 0=AI 聊天，1=游戏，2=电子书，3=对讲
 */
void eeui_port_show_launcher(int selected);
/* 桌面状态栏轻量刷新（时钟/WiFi/服务状态灯/电量/充电律动），只动小部件不重建菜单 */
void eeui_port_launcher_status_tick(void);

/**
 * 关闭开机选择菜单并销毁其控件
 */
void eeui_port_hide_launcher(void);

/**
 * 桌面在前台时按最新注册表重建图标网格（格子数没变就什么都不做）。
 * 服务端装完/卸载完应用后调用，避免屏幕上留着旧图标。
 */
void eeui_port_refresh_launcher(void);

/**
 * 当前桌面实际建出来的格子数（含内置入口 + 动态应用）。
 * 菜单主循环必须用它做选择范围：refresh_launcher 可能在菜单开着的时候
 * 重建网格（AI 会话在后台跑，菜单仍在前台），此时 launcher_apps_total_cells()
 * 已经变了，而循环里缓存的旧值会让光标永远走不到新格子。
 * 返回 0 表示菜单还没建出来。
 */
int eeui_port_launcher_cell_count(void);

/**
 * 全屏提示页（标题 + 最多两行说明），阻塞 duration_ms 后自动关闭。
 * 桌面入口指向的脚本还没同步下来时用，避免 Lua 直接跑不存在的文件留下白屏。
 */
void eeui_port_show_hint(const char *title, const char *line1,
                         const char *line2, uint32_t duration_ms);

/**
 * 暂停/恢复后台 UI 刷新（表情、状态文字、字幕、电量、音量、信号、表情下载进度、音乐播放器）
 * 开机功能选择菜单和游戏模式期间置 true，避免后台任务盖住主界面。
 */
void eeui_port_set_ui_suspended(bool suspended);

/**
 * 查询后台 UI 是否处于挂起状态
 * true 表示当前正被某个全屏应用占用（开机菜单 / 游戏 / 设置 / 对讲 / 天气），
 * 此时自动 OTA 会下载完重启，把用户从当前应用踢回 AI 聊天界面，应跳过。
 */
bool eeui_port_ui_suspended(void);

// ==================== 对讲 UI（好友列表 / 来电 / 通话） ====================
/**
 * 显示好友列表
 * @param title  标题（如 "好友"）
 * @param names  好友名称数组
 * @param online 在线状态数组
 * @param count  好友数量（最多 8 条展示）
 * @param selected 当前高亮的索引
 */
void eeui_port_show_intercom_list(const char *title, const char *const *names,
                                  const bool *online, int count, int selected);

/** 显示通知状态页（对方未接听 / 网络断开等，无头像） */
void eeui_port_show_intercom_status(const char *title, const char *subtitle);

/** 显示对讲操作菜单（复用列表行样式，行尾不显示在线状态）：语音通话/发消息/返回 */
void eeui_port_show_intercom_menu(const char *const *items, int count, int selected);

/**
 * 显示好友文字消息编辑页（复用对讲页框架）
 * @param title 标题（如 "发消息 · 小明"）
 * @param text  已识别的口述文本（空则显示占位提示）
 * @param hint  底部按键提示
 */
void eeui_port_show_intercom_msg(const char *title, const char *text, const char *hint);

// ==================== 微信风格聊天页 ====================
typedef struct {
    bool mine;        // true=自己发的（右侧绿色气泡），false=好友发的（左侧白色气泡）
    bool failed;      // true=未送达（气泡内追加红色「未送达」标记）
    const char *text; // 消息内容（UTF-8）
} eeui_chat_bubble_t;

/**
 * 聊天页输入条状态（决定输入条的配色与文案语义）
 *  IDLE      待机：显示占位提示「按 BOOT 说话…」
 *  LISTENING 正在收音：绿色高亮 + 「聆听中…」
 *  READY     已识别出文本：绿色描边，等待短按发送
 *  SENDING   发送中：置灰
 *  FAILED    发送失败：红色提示
 */
typedef enum {
    EEUI_CHAT_IDLE = 0,
    EEUI_CHAT_LISTENING,
    EEUI_CHAT_READY,
    EEUI_CHAT_SENDING,
    EEUI_CHAT_FAILED,
} eeui_chat_state_t;

/**
 * 显示微信风格聊天页：浅灰底 (#EDEDED) + 白色顶栏 + 绿色右气泡 (#95EC69)
 * + 白色左气泡，底部为独立的白色圆角输入条（带描边与投影，状态色随 state 变化）。
 * 气泡区自动滚动到最新一条。
 * @param title      标题（好友备注名 + 在线状态）
 * @param items      气泡数组（时间正序）
 * @param count      气泡数（0 显示"暂无消息"）
 * @param input_text 输入条文本（空且在 IDLE 时显示「按 BOOT 说话…」占位）
 * @param hint       底部按键提示（保留，当前不常驻显示）
 * @param state      输入条状态，见 eeui_chat_state_t
 */
void eeui_port_show_intercom_chat(const char *title, const eeui_chat_bubble_t *items,
                                  int count, const char *input_text, const char *hint,
                                  int state);

/** 关闭聊天页（离开聊天状态时必须调用，否则浅灰页会盖住其它界面） */
void eeui_port_hide_intercom_chat(void);

/** 聊天记录滚动：dir>0 向上翻（更新的消息），dir<0 向下翻（更早的消息） */
void eeui_port_chat_scroll(int dir);

/**
 * 显示电话风格页（来电 / 呼叫中 / 通话中）：头像圆 + 大名字 + 状态行
 * @param status 状态文字（"来电" / "呼叫中…" / "通话中 · 00:12"）
 * @param name   对方名字（取首字画头像）
 * @param hint   底部按键提示
 * @param pulse  头像呼吸动画（来电时开启）
 */
void eeui_port_show_intercom_call(const char *status, const char *name,
                                  const char *hint, bool pulse);

/** 关闭对讲界面 */
void eeui_port_hide_intercom(void);

/** 对讲页对象是否已创建（供按键任务检测首帧渲染丢失并补绘） */
bool eeui_port_intercom_visible(void);

/** 对讲页周期性置顶（后台 UI 刷新会盖住来电弹窗） */
void eeui_port_raise_intercom(void);

// ==================== 未接来电全局弹窗 ====================
/**
 * 显示未接来电提示（红色感叹号 + “未接电话” + 来电人名字）。
 * 不进入对讲界面，只是覆盖在当前界面之上；关闭后原界面保持不变。
 * @param name  来电人名字（传空则外部应传 MAC 兜底）
 * @param count 合并后的未接次数（>1 时显示“未接电话 ×N”）
 */
void eeui_port_show_missed_call(const char *name, int count);

/** 关闭未接来电弹窗（销毁对象，原界面自动恢复） */
void eeui_port_hide_missed_call(void);

/** 未接弹窗是否可见（无锁读取，可在按键轮询/热路径里调用） */
bool eeui_port_missed_call_visible(void);

/** 未接弹窗周期性置顶（功能菜单等界面会周期性置顶自己，需要反向压回去） */
void eeui_port_raise_missed_call(void);

// ==================== 好友文字消息全局弹窗 ====================
/** 显示新消息弹窗（深色卡片：名字 + 消息内容，最多 3 行，超出截断） */
void eeui_port_show_msg_popup(const char *name, const char *text);

/** 关闭新消息弹窗 */
void eeui_port_hide_msg_popup(void);

/** 新消息弹窗是否可见（无锁读取，可在按键轮询/热路径里调用） */
bool eeui_port_msg_popup_visible(void);

/** 新消息弹窗周期性置顶 */
void eeui_port_raise_msg_popup(void);

// ==================== 切页重绘控制 ====================
/**
 * 暂停屏幕重绘 ms 毫秒（到时自动恢复）。
 * 用途：切页时要「先删旧页面，再建新页面」，中间那次只有背景的刷新会让用户
 * 看到白闪 + 整屏扫描；暂停期间面板 GRAM 保持上一帧，画面不会跳。
 * 有超时兜底，不会永久冻屏。
 */
void eeui_port_paint_hold(uint32_t ms);

/** 立刻恢复重绘并画出挂起的改动（新页面建好后调用） */
void eeui_port_paint_release(void);

#ifdef __cplusplus
}
#endif
