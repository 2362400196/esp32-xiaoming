/**
 * command_registry.c - 指令注册系统实现
 *
 * 使用链表管理所有通过 REGISTER_COMMAND 宏注册的指令。
 * 注册通过 __attribute__((constructor)) 在 app_main 之前自动完成。
 */
#include "command_registry.h"
#include "esp_log.h"
#include "cJSON.h"
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

static const char *TAG = "cmd_registry";

// 注册表链表头（BSS 变量，在构造函数之前已清零）
//
// 线程安全约定：
//   注册（command_registry_add）通过 __attribute__((constructor)) 在 app_main
//   启动前单线程执行，此时 commands_dispatch 尚未被调用，无读写并发风险。
//   分发（commands_dispatch / commands_list）仅在 app_main 之后的运行期被调用，
//   此时注册阶段已全部结束，链表只读。
//   若后续需要在运行期动态注册指令，必须引入 portENTER_CRITICAL 锁保护链表操作。
static command_entry_t *s_head = NULL;

void command_registry_add(command_entry_t *entry)
{
    if (entry == NULL) {
        return;
    }

    // 归一化：未标注等级的视为「可信」——也就是**最严**的一档。
    //
    // 【为什么不是 STANDARD】旧实现把漏标注归一到 STANDARD（对外 1），
    // 而 Lua 脚本的默认档位正好也是 STANDARD，于是 `cmd_level > s_level`
    // 永远不成立：cap 栅栏对所有漏标注的指令完全失效。实测全仓 40 条
    // instruct 里只有约 1/3 标了 cap，sd_write / set_rotation / refresh_emo
    // 这些会覆盖应用脚本、能转反屏幕、会重下表情包的指令全落在"默认放行"，
    // 等级系统看着完整实际只剩装饰作用。
    // 归一到 TRUSTED 后，漏标注 = 需要显式提权才能调用：漏写只会让指令
    // **被挡住并报 needs level 2**，当场暴露，而不是悄悄放开。
    if (entry->cap == CMD_CAP_UNSET || entry->cap > CMD_CAP_TRUSTED) {
        entry->cap = CMD_CAP_TRUSTED;
    }

    // 参数形态同理：未标注按 NONE（无参数）处理，漏写会让指令收不到参数、
    // 立刻被发现，而不是把错误编码默默送进 handler（见 cmd_data_kind_t 注释）
    if (entry->data_kind == CMD_DATA_UNSET || entry->data_kind > CMD_DATA_JSON) {
        entry->data_kind = CMD_DATA_NONE;
    }

    // 查重：遍历链表，若该 entry 已注册则跳过，避免重复条目
    for (command_entry_t *cur = s_head; cur != NULL; cur = cur->next) {
        if (cur == entry) {
            ESP_LOGW(TAG, "指令已注册，跳过重复注册: [%s] %s",
                     entry->type, entry->description ? entry->description : "");
            return;
        }
    }

    // 头插法
    entry->next = s_head;
    s_head = entry;
}

uint8_t command_entry_level(const command_entry_t *entry)
{
    if (entry == NULL) {
        return CMD_CAP_TRUSTED - 1;
    }
    uint8_t cap = entry->cap;
    // 防御：未经过 add 的静态 entry（理论上不会发生）也按最严档处理
    if (cap == CMD_CAP_UNSET || cap > CMD_CAP_TRUSTED) {
        cap = CMD_CAP_TRUSTED;
    }
    return (uint8_t)(cap - 1);
}

uint8_t command_entry_data_kind(const command_entry_t *entry)
{
    if (entry == NULL) {
        return (uint8_t)(CMD_DATA_NONE - 1);
    }
    uint8_t k = entry->data_kind;
    // 同样做一次防御（返回对外值，即枚举减一：NONE=0, NUMBER=1...）
    if (k == CMD_DATA_UNSET || k > CMD_DATA_JSON) {
        k = CMD_DATA_NONE;
    }
    return (uint8_t)(k - 1);
}

const command_entry_t *command_registry_find(const char *type, const char *command_id)
{
    if (type == NULL) {
        return NULL;
    }
    for (command_entry_t *e = s_head; e != NULL; e = e->next) {
        if (e->type == NULL || strcmp(e->type, type) != 0) {
            continue;
        }
        if (command_id == NULL) {
            return e;
        }
        if (e->command_id != NULL && strcmp(e->command_id, command_id) == 0) {
            return e;
        }
    }
    return NULL;
}

void command_registry_foreach(const char *type, command_iter_fn fn, void *ctx)
{
    if (fn == NULL) {
        return;
    }
    // 头插法使链表逆序，导出时倒序无意义但不影响正确性；
    // 调用方如需稳定顺序应自行排序（服务端会按 id 重排）。
    for (command_entry_t *e = s_head; e != NULL; e = e->next) {
        if (type != NULL && (e->type == NULL || strcmp(e->type, type) != 0)) {
            continue;
        }
        fn(e, ctx);
    }
}

char *command_registry_export_json(const char *type)
{
    cJSON *arr = cJSON_CreateArray();
    if (!arr) {
        return NULL;
    }

    for (command_entry_t *e = s_head; e != NULL; e = e->next) {
        if (type != NULL && (e->type == NULL || strcmp(e->type, type) != 0)) {
            continue;
        }
        // 只有带 command_id 的才能被远端/脚本寻址
        if (e->command_id == NULL) {
            continue;
        }
        cJSON *item = cJSON_CreateObject();
        if (!item) {
            continue;
        }
        // 短键控制体积：54 条指令约 3KB，长键会多出一倍
        cJSON_AddStringToObject(item, "id", e->command_id);
        cJSON_AddNumberToObject(item, "lv", command_entry_level(e));
        // param 是参数形态（0 无 / 1 数值 / 2 字符串 / 3 JSON），服务端必须靠它
        // 决定 data 怎么编码——若服务端继续用「参数个数」去猜，{volume=60,fade=true}
        // 会被当 JSON 整串下发，固件 strtol 得 0，音量/亮度直接跑飞。
        // 老固件不上报这个字段，服务端会退回到原来的启发式（见 to_device_data）。
        cJSON_AddNumberToObject(item, "param", command_entry_data_kind(e));
        if (e->resource) {
            cJSON_AddStringToObject(item, "res", e->resource);
        }
        if (e->description) {
            cJSON_AddStringToObject(item, "desc", e->description);
        }
        cJSON_AddItemToArray(arr, item);
    }

    char *out = cJSON_PrintUnformatted(arr);
    cJSON_Delete(arr);
    return out;  // 调用方 cJSON_free()（cJSON 的内存约定）
}

esp_err_t commands_dispatch(const char *type, const char *command_id, cJSON *json)
{
    if (type == NULL) {
        return ESP_ERR_INVALID_ARG;
    }

    for (command_entry_t *e = s_head; e != NULL; e = e->next) {
        // 类型不匹配，跳过
        if (strcmp(e->type, type) != 0) {
            continue;
        }

        // command_id 为 NULL 表示匹配整个 type（如 emotion、hardware-fns 等）
        if (e->command_id == NULL) {
            ESP_LOGD(TAG, "分发: type=%s → %s", type, e->description);
            return e->handler(json);
        }

        // 否则需要匹配 command_id
        if (command_id != NULL && strcmp(e->command_id, command_id) == 0) {
            ESP_LOGD(TAG, "分发: type=%s cmd=%s → %s", type, command_id, e->description);
            return e->handler(json);
        }
    }

    return ESP_ERR_NOT_FOUND;
}

void commands_list(void)
{
    int count = 0;
    ESP_LOGI(TAG, "========== 已注册指令列表 ==========");
    for (command_entry_t *e = s_head; e != NULL; e = e->next) {
        count++;
        if (e->command_id) {
            ESP_LOGI(TAG, "  %2d. [%s] %s - %s", count, e->type, e->command_id, e->description);
        } else {
            ESP_LOGI(TAG, "  %2d. [%s] * - %s", count, e->type, e->description);
        }
    }
    ESP_LOGI(TAG, "========== 共 %d 条指令 ==========", count);
}
