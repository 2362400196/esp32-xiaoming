/**
 * sdcard.c - SD 卡挂载（SDMMC 1-bit）
 *
 * AI-VOX3 的 TF 卡座只连了 CLK / CMD / DAT0 三根线（IO39 / IO38 / IO40），
 * 因此使用 SDMMC 外设的 1-bit 模式，比 SPI 模式速度快且不占用额外引脚。
 *
 * 挂载成功后可通过标准 POSIX 接口访问 /sdcard 下的文件（fopen / opendir）。
 * 注意：ESP-IDF 的 FATFS 只支持 FAT12/16/32，exFAT 卡会挂载失败。
 */
#include "sdcard.h"

#include "boards/board_interface.h"

#include "driver/sdmmc_host.h"
#include "esp_log.h"
#include "esp_vfs_fat.h"
#include "sdmmc_cmd.h"

#include <dirent.h>
#include <string.h>
#include <sys/stat.h>

#include "freertos/FreeRTOS.h"
#include "freertos/task.h"

#define TAG "sdcard"
#define MOUNT_POINT "/sdcard"

static sdmmc_card_t *s_card = NULL;
static bool s_mounted = false;

bool sdcard_is_mounted(void)
{
    return s_mounted;
}

const char *sdcard_mount_point(void)
{
    return MOUNT_POINT;
}

uint64_t sdcard_total_bytes(void)
{
    if (!s_mounted || s_card == NULL) return 0;
    return (uint64_t)s_card->csd.capacity * (uint64_t)s_card->csd.sector_size;
}

/* ==================== 已用空间（目录扫描）====================
 * 为什么不用 esp_vfs_fat_info 的"总容量 - 剩余"反推：
 * FatFs 挂载时把 FAT32 FSINFO 里的空闲簇数直接当成 free_clst，不做任何校验
 * （ff.c: fs->free_clst = ld_dword(fs->win + FSI_Free_Count)）。卡只要被某个
 * 工具格式化过一次、FSINFO 里写的是 0，f_getfree 就永远返回 0 可用——
 * 现场 64G 卡因此显示"62.0 / 62.5 GB 已满"，而卡上其实只有几十 MB 资源。
 *
 * 设备上文件很少（表情/壁纸/书/游戏脚本，几百个），递归统计一遍既准确又不依赖
 * FSINFO。扫描放在独立低优先级任务里，挂载后跑一次，不占 UI 的时间片。
 * 预算 4000 项：正常卡远用不完，异常目录结构也不会把任务拖死。 */
static volatile uint64_t s_used_bytes = 0;
static volatile bool s_used_ready = false;

#define USED_SCAN_BUDGET 4000
#define USED_SCAN_DEPTH  5

static uint64_t scan_dir_used(const char *path, int depth, int *budget)
{
    if (depth > USED_SCAN_DEPTH || *budget <= 0) return 0;
    DIR *dir = opendir(path);
    if (!dir) return 0;

    uint64_t total = 0;
    struct dirent *ent;
    while ((ent = readdir(dir)) != NULL && *budget > 0) {
        if (strcmp(ent->d_name, ".") == 0 || strcmp(ent->d_name, "..") == 0) continue;
        char full[320];
        int n = snprintf(full, sizeof(full), "%s/%s", path, ent->d_name);
        if (n <= 0 || (size_t)n >= sizeof(full)) continue;

        struct stat st;
        if (stat(full, &st) != 0) continue;
        (*budget)--;
        if (S_ISDIR(st.st_mode)) {
            total += scan_dir_used(full, depth + 1, budget);
        } else {
            total += (uint64_t)st.st_size;
        }
    }
    closedir(dir);
    return total;
}

static void used_scan_task(void *arg)
{
    int budget = USED_SCAN_BUDGET;
    uint64_t bytes = scan_dir_used(MOUNT_POINT, 0, &budget);
    s_used_bytes = bytes;
    s_used_ready = true;
    ESP_LOGI(TAG, "已用空间（目录扫描）: %llu KB，剩余配额 %d 项",
             (unsigned long long)(bytes / 1024), budget);
    vTaskDelete(NULL);
}

uint64_t sdcard_used_bytes(void)
{
    return s_used_bytes;
}

bool sdcard_used_ready(void)
{
    return s_used_ready;
}

// 列出根目录前 20 项，用于插卡后快速确认可读
static void list_root(void)
{
    DIR *dir = opendir(MOUNT_POINT);
    if (!dir) {
        ESP_LOGW(TAG, "打开根目录失败");
        return;
    }

    int count = 0;
    struct dirent *entry;
    while ((entry = readdir(dir)) != NULL) {
        if (strcmp(entry->d_name, ".") == 0 || strcmp(entry->d_name, "..") == 0) {
            continue;
        }
        if (count == 0) {
            ESP_LOGI(TAG, "根目录内容:");
        }
        ESP_LOGI(TAG, "  %s%s", entry->d_name,
                 entry->d_type == DT_DIR ? "/" : "");
        if (++count >= 20) {
            ESP_LOGI(TAG, "  ...");
            break;
        }
    }
    if (count == 0) {
        ESP_LOGI(TAG, "根目录为空");
    }
    closedir(dir);
}

esp_err_t sdcard_init(void)
{
    const board_config_t *cfg = board_get_config();
    if (!cfg || cfg->sd_clk_gpio < 0 || cfg->sd_cmd_gpio < 0 || cfg->sd_d0_gpio < 0) {
        ESP_LOGI(TAG, "板型未配置 SD 卡，跳过");
        return ESP_ERR_NOT_SUPPORTED;
    }

    sdmmc_host_t host = SDMMC_HOST_DEFAULT();
    // WT9932S31-TINY 卡座走线（CLK=IO24 CMD=IO25 D0=IO20）正是 ESP32-S31
    // SDMMC slot0 的 IOMUX 专用引脚。S31 不支持 GPIO matrix 任意路由
    // （与 S3 不同，S3 上才可以用 slot1 + 任意引脚），必须用 slot0。
    host.slot = SDMMC_HOST_SLOT_0;
    host.max_freq_khz = SDMMC_FREQ_DEFAULT;

    // 1-bit 模式：只接 CLK / CMD / DAT0
    sdmmc_slot_config_t slot = SDMMC_SLOT_CONFIG_DEFAULT();
    slot.width = 1;
    slot.clk = cfg->sd_clk_gpio;
    slot.cmd = cfg->sd_cmd_gpio;
    slot.d0 = cfg->sd_d0_gpio;
    slot.flags |= SDMMC_SLOT_FLAG_INTERNAL_PULLUP;

    esp_vfs_fat_mount_config_t mount_cfg = {
        .format_if_mount_failed = false,
        .max_files = 4,
        .allocation_unit_size = 16 * 1024,
    };

    esp_err_t ret = esp_vfs_fat_sdmmc_mount(MOUNT_POINT, &host, &slot, &mount_cfg, &s_card);
    if (ret != ESP_OK) {
        s_card = NULL;
        ESP_LOGW(TAG, "SD 卡挂载失败(%s)，可能未插卡或不是 FAT32", esp_err_to_name(ret));
        return ret;
    }

    s_mounted = true;
    uint64_t bytes = (uint64_t)s_card->csd.capacity * s_card->csd.sector_size;
    ESP_LOGI(TAG, "SD 卡已挂载: %s, %llu MB, %d kHz, 1-bit (CLK=%d CMD=%d D0=%d)",
             s_card->cid.name, (unsigned long long)(bytes / (1024 * 1024)),
             s_card->real_freq_khz,
             cfg->sd_clk_gpio, cfg->sd_cmd_gpio, cfg->sd_d0_gpio);
    list_root();
    /* 已用空间交给后台任务算：目录项可能上千，别卡住调用方（开机流程） */
    if (xTaskCreate(used_scan_task, "sd_used", 4096, NULL, 1, NULL) != pdPASS) {
        ESP_LOGW(TAG, "已用空间扫描任务创建失败");
    }
    return ESP_OK;
}
