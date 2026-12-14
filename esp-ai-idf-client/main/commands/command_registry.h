#ifndef COMMAND_REGISTRY_H
#define COMMAND_REGISTRY_H

#include <stdint.h>

#include "esp_err.h"
#include "cJSON.h"

#ifdef __cplusplus
extern "C" {
#endif

/* 能力等级（对外语义与 Lua / 服务端目录一致：0 只读、1 常规、2 可信）。
 *
 * 存储值 = 对外等级 + 1，0 专门留给「未显式指定」：C 结构体零初始化时该字段
 * 就是 0，于是**忘记标注 = 常规**（中性、不会意外放宽也不会意外锁死）。
 * 若让 0 直接表示只读，漏标注的写操作会被当成「谁都能调」，是隐性安全缺口。
 * 读取时一律用 command_entry_level() 拿对外等级，不要直接读 cap。 */
typedef enum {
    CMD_CAP_UNSET    = 0,   /* 未指定，注册时归一到 STANDARD */
    CMD_CAP_READONLY = 1,   /* 对外 0：只看不动 */
    CMD_CAP_STANDARD = 2,   /* 对外 1：可逆的日常操作（默认） */
    CMD_CAP_TRUSTED  = 3,   /* 对外 2：不可逆或影响可用性 */
} cmd_cap_t;

// 指令条目结构体
typedef struct command_entry command_entry_t;
struct command_entry {
    const char *type;                    // 指令类型（如 "instruct"）
    const char *command_id;              // 指令 ID（如 "on_iat_cb"）
    esp_err_t (*handler)(cJSON *json);   // 处理函数
    const char *description;             // 描述
    uint8_t cap;                         // cmd_cap_t（0 = 未指定，见上方说明）
    uint8_t data_kind;                   // cmd_data_kind_t（0 = 未指定，归一为 NONE）
    const char *resource;                // 占用资源名，无占用为 NULL
    command_entry_t *next;               // 链表指针
};

/* 资源名（与 Lua device.claim / 服务端 resource_label 同一套词）
 *
 * 语义是「正在被某脚本独占使用」而不是「这条指令碰了哪个外设」——
 * 只有会**持续占用**资源的指令才该标注（游戏占屏、对讲占麦克风），
 * 一次性可逆操作（调音量、调亮度）不要标，否则脚本 A 占着 audio
 * 播放时脚本 B 连音量都改不了。 */
#define CMD_RES_DISPLAY "display"
#define CMD_RES_AUDIO   "audio"
#define CMD_RES_STORAGE "storage"
#define CMD_RES_MIC     "mic"
#define CMD_RES_GPIO    "gpio"
#define CMD_RES_NET     "net"

/* 参数形态（data 字段该怎么编码）——**必须显式声明**，不许桥层猜。
 *
 * 历史教训：Lua 桥曾用「单键标量发裸值、多键发 JSON」的启发式去适配
 * 两套风格不一的 C handler，结果 {volume=60} 被整串 JSON 塞进 data，
 * strtol 解析失败回落 1.0 → 音量爆满；set_brightness 同源问题解析成 0
 * → 黑屏。这类凭参数**个数**猜语义的做法，只要 handler 加一个可选参数
 * 就会静默失效，所以改成注册条目里写死。
 *
 * 与 CMD_CAP_UNSET 同理：0 留给「未指定」，归一化到 CMD_DATA_NONE
 * （= 无参数指令，data 缺省），这是最保守的一档——漏写只会让指令
 * 收不到参数、当场暴露，而不是把错误的编码默默送到 handler。 */
typedef enum {
    CMD_DATA_UNSET  = 0,   /* 未指定，注册时归一到 NONE */
    CMD_DATA_NONE   = 1,   /* 无参数：data 不加进 payload */
    CMD_DATA_NUMBER = 2,   /* 单个数值：60 → "60"（strtol/strtof 消费） */
    CMD_DATA_STRING = 3,   /* 单个字符串：路径 / 模式 / 表情名 */
    CMD_DATA_JSON   = 4,   /* 结构化：多键表 / 数组 / 嵌套，整串 JSON 透传 */
} cmd_data_kind_t;

// 注册指令宏（兼容旧代码，在 ESP-IDF 静态库中可能无效，建议使用显式注册）
#define REGISTER_COMMAND(type_, id_, handler_, desc_) \
    static command_entry_t CONCAT(__cmd_, __LINE__) __attribute__((section(".commands"))) = { \
        .type = type_, .command_id = id_, .handler = handler_, .description = desc_ \
    }; \
    __attribute__((constructor)) static void CONCAT(__reg_, __LINE__)() { \
        command_registry_add(&CONCAT(__cmd_, __LINE__)); \
    }

// CONCAT 辅助宏
#define CONCAT(a, b) CONCAT_INNER(a, b)
#define CONCAT_INNER(a, b) a ## b

/**
 * 列出所有已注册指令（调试用）
 */
void commands_list(void);

/**
 * 注册回调指令（在 main.c 初始化时调用）
 */
void register_callback_commands(void);

/**
 * 注册显示指令（在 main.c 初始化时调用）
 */
void register_display_commands(void);
void display_restore_rotation(void);
void display_apply_rotation(int angle);

/**
 * 重置 LLM 文本缓存（新对话开始 / on_iat_cb 时调用）
 */
void callback_reset_llm_text(void);

/**
 * 获取 LLM 文本缓冲区指针（供 eeui_port 渲染循环使用）
 * 注意：返回的是内部缓冲区指针，调用方应在持有 s_llm_mutex 时使用，
 * 或使用 callback_copy_llm_text() 获取线程安全的拷贝。
 */
const char *callback_get_llm_text(void);

/**
 * 线程安全地拷贝 LLM 文本到调用方提供的缓冲区
 */
bool callback_copy_llm_text(char *buf, size_t buf_size);

/**
 * 根据 command_id 和 type 分发指令
 */
esp_err_t commands_dispatch(const char *type, const char *command_id, cJSON *json);

/**
 * 注册指令（会把未指定的 cap 归一到 STANDARD）
 */
void command_registry_add(command_entry_t *entry);

/**
 * 取指令的对外能力等级（0 只读 / 1 常规 / 2 可信），已归一
 */
uint8_t command_entry_level(const command_entry_t *entry);

/**
 * 取指令的参数形态（cmd_data_kind_t 的对外值，已归一，不会返回 UNSET）
 */
uint8_t command_entry_data_kind(const command_entry_t *entry);

/**
 * 按 type + command_id 查找已注册指令（未找到返回 NULL）
 *
 * 这是「指令清单的单一来源」的读入口：Lua 桥、握手上报都从这里取，
 * 不再各自维护一份硬编码表。
 */
const command_entry_t *command_registry_find(const char *type, const char *command_id);

/**
 * 遍历某类指令（type 为 NULL 表示全部）
 */
typedef void (*command_iter_fn)(const command_entry_t *entry, void *ctx);
void command_registry_foreach(const char *type, command_iter_fn fn, void *ctx);

/**
 * 导出指令清单 JSON（握手时上报服务端，让服务端不再手抄清单）
 *
 * 形如 [{"id":"set_volume","lv":1,"res":"audio","desc":"设置音量"}, ...]
 * 返回堆内存字符串，调用方负责 cJSON_free()（cJSON 的内存约定）；失败返回 NULL。
 */
char *command_registry_export_json(const char *type);

#ifdef __cplusplus
}
#endif

#endif
