/**
 * sdcard.h - SD 卡挂载（SDMMC 1-bit）
 *
 * 板型通过 BOARD_SD_CARD(clk, cmd, d0) 配置引脚后，调用 sdcard_init() 挂载到 /sdcard。
 * 未配置（引脚为 -1）时直接跳过，不影响其他板型。
 */
#pragma once

#include <stdbool.h>
#include <stdint.h>
#include "esp_err.h"

#ifdef __cplusplus
extern "C" {
#endif

/** 挂载 SD 卡到 /sdcard（未配置或未插卡时返回错误，不阻塞启动） */
esp_err_t sdcard_init(void);

/** 是否已成功挂载 */
bool sdcard_is_mounted(void);

/** 挂载点路径（固定 "/sdcard"） */
const char *sdcard_mount_point(void);

/** 卡的总容量（字节）。未挂载返回 0。
 *  直接取 CSD 里的扇区数，比 esp_vfs_fat_info() 的 total 可靠：
 *  FATFS 那一路在 64G 大卡上会算出一个明显偏小的值。 */
uint64_t sdcard_total_bytes(void);

/** 已用空间（字节）：递归统计 /sdcard 下所有文件大小，挂载后由后台任务算一次。
 *  不用 esp_vfs_fat_info 的"总-剩余"反推：FatFs 挂载时直接采用 FAT32 FSINFO
 *  里的空闲簇数且不校验，卡被某些工具格式化过就是 0，界面会把整卡显示成已满。 */
uint64_t sdcard_used_bytes(void);

/** 已用空间的扫描是否完成（未完成时调用方应退回到 FATFS 反推） */
bool sdcard_used_ready(void);

#ifdef __cplusplus
}
#endif
