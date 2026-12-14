/**
 * game_mode.c - 单键小游戏模式
 *
 * 进入游戏模式后：
 *   1. keys.c 不再把 A/B 键当音量键，改为产生游戏按键事件
 *   2. 运行 SD 卡上的 /sdcard/games/menu.lua（菜单里可选择具体游戏）
 *   3. Lua 脚本以"游戏模式"执行：不受 3 秒超时限制，可被长按 BOOT 中断
 */
#include "game_mode.h"

#include <stdbool.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/stat.h>
#include <sys/types.h>

#include "cJSON.h"
#include "command_registry.h"
#include "config.h"
#include "device_id.h"
#include "esp_log.h"
#include "freertos/FreeRTOS.h"
#include "freertos/task.h"
#include "gif_downloader.h"
#include "keys.h"
#include "power_manager.h"
#include "eeui_port.h"
#include "config.h"

#define TAG "game_mode"
#define GAME_SD_DIR    "/sdcard/games"
#define GAME_SPIFFS_DIR "/spiffs/games"

/* 由 lua_commands.c 提供（Lua 关闭时为空实现） */
extern bool lua_commands_start_file(const char *path, bool game);
extern void lua_commands_stop(void);

static volatile bool s_active;

/* ==================== 游戏安装位置 ====================
 * 优先 SD 卡；无 SD 卡（或卡里没装游戏）时回退内置 SPIFFS 存储：
 * storage 分区共 3MB（GIF 缓存约 600KB），游戏脚本总共 ~165KB，空间充足。
 * 游戏永远从服务端下载安装：按服务器 index.json 清单同步，
 * SD 卡上已有游戏就更新 SD，否则写内置存储 /spiffs/games。
 * 开机联网后后台同步一次（等表情下载会话结束，避免并发 HTTP/SPIFFS）；
 * 用户进游戏菜单时若还没有菜单文件，也会现场补一次同步。 */

static const char *game_menu_path(void)
{
    struct stat st;
    if (stat(GAME_SD_DIR "/menu.lua", &st) == 0) {
        return GAME_SD_DIR "/menu.lua";
    }
    if (stat(GAME_SPIFFS_DIR "/menu.lua", &st) == 0) {
        return GAME_SPIFFS_DIR "/menu.lua";
    }
    return NULL;
}

/* 下载一个 URL 内容写入文件，并核对服务端标称大小（不符即删，返回失败） */
static bool game_http_fetch_to_file(const char *url, const char *path, int expect_size)
{
    size_t size = 0;
    uint8_t *data = gif_downloader_fetch_url(url, &size);
    if (data == NULL || size == 0) {
        if (data) free(data);
        return false;
    }
    if (expect_size > 0 && (int)size != expect_size) {
        ESP_LOGW(TAG, "大小不符(%d != %d): %s", (int)size, expect_size, path);
        free(data);
        remove(path);
        return false;
    }
    FILE *f = fopen(path, "wb");
    if (f == NULL) {
        ESP_LOGW(TAG, "写入失败: %s", path);
        free(data);
        return false;
    }
    bool ok = (fwrite(data, 1, size, f) == size);
    fclose(f);
    free(data);
    if (!ok) remove(path);
    return ok;
}

/* 本机已安装的游戏 id（store.lua 维护的 installed.json），拼成 "a,b,c"。
 * 文件不存在（没进过商店的老设备）时返回空串：服务端按全量下发，
 * 行为与新增商店前一致，不会因为升级固件把已有游戏清掉。 */
static void game_installed_csv(const char *dir, char *out, size_t out_len)
{
    out[0] = '\0';
    char path[96];
    snprintf(path, sizeof(path), "%s/installed.json", dir);
    FILE *f = fopen(path, "rb");
    if (f == NULL) return;
    char buf[1024];
    size_t n = fread(buf, 1, sizeof(buf) - 1, f);
    fclose(f);
    buf[n] = '\0';
    cJSON *root = cJSON_Parse(buf);
    if (root == NULL) return;
    cJSON *arr = cJSON_GetObjectItem(root, "installed");
    if (cJSON_IsArray(arr)) {
        size_t used = 0;
        cJSON *it = NULL;
        cJSON_ArrayForEach(it, arr) {
            if (!cJSON_IsString(it) || it->valuestring[0] == '\0') continue;
            const char *id = it->valuestring;
            /* 只接受 id 字符集，防注入额外 query 参数 */
            bool safe = true;
            for (const char *c = id; *c; c++) {
                if (!((*c >= 'a' && *c <= 'z') || (*c >= '0' && *c <= '9') || *c == '_')) {
                    safe = false;
                    break;
                }
            }
            if (!safe) continue;
            int need = snprintf(out + used, out_len - used, used ? ",%s" : "%s", id);
            if (need < 0 || (size_t)need >= out_len - used) break;
            used += (size_t)need;
        }
    }
    cJSON_Delete(root);
}

/* 同步目标目录：SD 卡上已有游戏就更新 SD（设备优先跑 SD 上的脚本），
 * 否则写内置存储。以前 SD 有菜单就直接跳过整个同步，服务端后来对
 * menu.lua / 游戏脚本的修正永远到不了 SD 卡，设备会一直跑旧脚本
 * （旧 menu.lua 进游戏前不删自己，旧游戏背景半透明，切换页面时能
 * 透出上一页的内容）。 */
static const char *game_sync_dir(void)
{
    struct stat st;
    return (stat(GAME_SD_DIR "/menu.lua", &st) == 0) ? GAME_SD_DIR : GAME_SPIFFS_DIR;
}

/* 同步一轮：按服务器 index.json 清单把缺失/变更的游戏下载到目标目录。
 * 返回 0 成功（或无需同步），-1 失败 */
int game_sync_run_once(void)
{
    struct stat st;
    if (!wifi_is_connected()) {
        ESP_LOGW(TAG, "游戏同步跳过：WiFi 未连接");
        return -1;
    }
    const char *base = websocket_get_http_base();
    if (base == NULL || base[0] == '\0') {
        ESP_LOGW(TAG, "游戏同步跳过：服务器地址未配置");
        return -1;
    }
    const char *dir = game_sync_dir();

    char url[640];
    char csv[512];
    game_installed_csv(dir, csv, sizeof(csv));
    /* 带 installed 时服务端只下发菜单 + 已装游戏，开机不再拉整个商店；
     * device= 让服务端登记本机已装清单（Web 后台展示/远程卸载用） */
    char dev_id[16];
    device_id_get_compact(dev_id, sizeof(dev_id));
    snprintf(url, sizeof(url), "%s/api/v1/apps/device/index.json?device=%s%s%s",
             base, dev_id, csv[0] ? "&installed=" : "", csv);
    size_t n = 0;
    uint8_t *idx = gif_downloader_fetch_url(url, &n);
    if (idx == NULL || n == 0) {
        if (idx) free(idx);
        ESP_LOGW(TAG, "游戏清单下载失败");
        return -1;
    }
    cJSON *root = cJSON_ParseWithLength((const char *)idx, n);
    free(idx);
    if (root == NULL) {
        ESP_LOGW(TAG, "游戏清单解析失败");
        return -1;
    }
    cJSON *files = cJSON_GetObjectItem(root, "files");
    if (!cJSON_IsArray(files)) {
        cJSON_Delete(root);
        ESP_LOGW(TAG, "游戏清单格式错误");
        return -1;
    }

    mkdir(dir, 0777);   /* 已存在则忽略 */
    int updated = 0, failed = 0;
    cJSON *it = NULL;
    cJSON_ArrayForEach(it, files) {
        cJSON *name = cJSON_GetObjectItem(it, "name");
        cJSON *size = cJSON_GetObjectItem(it, "size");
        if (!cJSON_IsString(name) || name->valuestring[0] == '\0') continue;
        /* 安全检查：只允许纯文件名，防路径穿越 */
        if (strchr(name->valuestring, '/') || strchr(name->valuestring, '\\') ||
            strstr(name->valuestring, "..")) continue;

        char path[96];
        snprintf(path, sizeof(path), "%s/%s", dir, name->valuestring);
        bool need = true;
        if (stat(path, &st) == 0 && cJSON_IsNumber(size) &&
            (int)st.st_size == (int)size->valuedouble) {
            need = false;   /* 大小一致视为已安装 */
        }
        if (!need) continue;

        snprintf(url, sizeof(url), "%s/api/v1/apps/device/file/%s",
                 base, name->valuestring);
        int expect = cJSON_IsNumber(size) ? (int)size->valuedouble : -1;
        /* 每个文件重试一次；失败时等 200ms 让服务器喘口气 */
        bool ok = game_http_fetch_to_file(url, path, expect);
        if (!ok) {
            vTaskDelay(pdMS_TO_TICKS(200));
            ok = game_http_fetch_to_file(url, path, expect);
        }
        if (ok) {
            updated++;
        } else {
            ESP_LOGW(TAG, "下载失败: %s", name->valuestring);
            failed++;
        }
        vTaskDelay(pdMS_TO_TICKS(30));   /* 文件间小间隔，降低并发压力 */
    }
    cJSON_Delete(root);
    ESP_LOGI(TAG, "游戏同步完成（%s）：更新 %d 个，失败 %d 个", dir, updated, failed);
    return (failed == 0) ? 0 : -1;
}

/* ==================== 后台同步任务 ====================
 * 同步必须在自己的任务里跑（esp_http_client 栈需求大，且要等表情
 * 下载会话结束），游戏菜单进入时等待其完成。 */
static volatile bool s_sync_running = false;
static volatile bool s_sync_done = true;
static volatile bool s_sync_ok = false;

/* 同步必须等 DHCP 拿到 IP：仅关联上 AP（wifi_is_connected）时 HTTP 仍会失败，
   会让本次开机彻底不再同步 */
static bool wifi_has_ip(void)
{
    char ip[16];
    return wifi_get_ip_str(ip, sizeof(ip));
}

static void game_sync_task(void *arg)
{
    /* 等 WiFi 就绪（最多 3 分钟），再等表情下载会话结束（最多 3 分钟），
       避免并发 HTTP 下载与 SPIFFS 写入 */
    ESP_LOGI(TAG, "游戏同步任务启动");
    for (int i = 0; i < 180 && !wifi_has_ip(); i++) {
        vTaskDelay(pdMS_TO_TICKS(1000));
    }
    for (int i = 0; i < 300 && gif_downloader_is_busy(); i++) {
        if (i % 10 == 0) {
            ESP_LOGI(TAG, "等待表情下载结束: %ds (busy=%d wifi=%d)", i,
                     (int)gif_downloader_is_busy(), (int)wifi_has_ip());
        }
        vTaskDelay(pdMS_TO_TICKS(1000));
    }
    struct stat st;
    bool sd_menu = (stat(GAME_SD_DIR "/menu.lua", &st) == 0);
    ESP_LOGI(TAG, "同步前置检查: wifi=%d sd_menu=%d", (int)wifi_has_ip(), (int)sd_menu);
    if (wifi_has_ip()) {
        ESP_LOGI(TAG, "开始游戏同步（目标 %s），按清单补齐/更新变更文件",
                 sd_menu ? "SD 卡" : "内置存储");
        s_sync_ok = (game_sync_run_once() == 0);
    } else {
        s_sync_ok = true;
    }
    s_sync_done = true;
    s_sync_running = false;
    vTaskDelete(NULL);
}

void game_sync_start(void)
{
    if (s_sync_running) return;
    s_sync_running = true;
    s_sync_done = false;
    s_sync_ok = false;
    if (xTaskCreate(game_sync_task, "gamesync", 8192, NULL, 1, NULL) != pdPASS) {
        ESP_LOGW(TAG, "创建游戏同步任务失败");
        s_sync_running = false;
        s_sync_done = true;
        s_sync_ok = false;
    }
}

/* 阻塞等待进行中的同步结束（进游戏菜单时用，最多等 90 秒） */
static void game_sync_wait(void)
{
    if (!s_sync_running) return;
    for (int i = 0; i < 450 && s_sync_running; i++) {
        vTaskDelay(pdMS_TO_TICKS(200));
    }
}

/* ==================== 远程卸载（Web 后台 → instruct uninstall_app） ====================
 * 与 store.lua 的卸载语义一致：只删主脚本、不删封面（商店页共用资源），
 * 并从 installed.json 移除该 id（下次开机同步不再把它算作已装）。 */

/* 从 installed.json 的 installed 数组移除一个 id 并写回；文件不存在则跳过 */
static void game_installed_json_remove(const char *dir, const char *id)
{
    char path[96];
    snprintf(path, sizeof(path), "%s/installed.json", dir);
    FILE *f = fopen(path, "rb");
    if (f == NULL) return;
    char buf[1024];
    size_t n = fread(buf, 1, sizeof(buf) - 1, f);
    fclose(f);
    buf[n] = '\0';
    cJSON *root = cJSON_Parse(buf);
    if (root == NULL) return;
    cJSON *arr = cJSON_GetObjectItem(root, "installed");
    if (cJSON_IsArray(arr)) {
        int idx = 0;
        cJSON *it = NULL;
        cJSON_ArrayForEach(it, arr) {
            if (cJSON_IsString(it) && strcmp(it->valuestring, id) == 0) {
                cJSON_DetachItemFromArray(arr, idx);
                break;
            }
            idx++;
        }
        char *out = cJSON_PrintUnformatted(root);
        if (out) {
            FILE *w = fopen(path, "wb");
            if (w) {
                fwrite(out, 1, strlen(out), w);
                fclose(w);
            }
            free(out);
        }
    }
    cJSON_Delete(root);
}

/* 卸载一个应用：主脚本 SD/内置存储两处都试（installed.json 只在同步目录） */
static void game_uninstall(const char *id)
{
    const char *dirs[] = { GAME_SD_DIR, GAME_SPIFFS_DIR };
    int removed = 0;
    for (int i = 0; i < 2; i++) {
        char path[96];
        snprintf(path, sizeof(path), "%s/%s.lua", dirs[i], id);
        if (remove(path) == 0) removed++;
    }
    const char *dir = game_sync_dir();
    game_installed_json_remove(dir, id);
    ESP_LOGI(TAG, "远程卸载 %s: 删除脚本 %d 个, 清单目录 %s", id, removed, dir);
}

/* uninstall_app: data 为应用 id（[a-z0-9_]，服务端 Web 后台下发） */
static esp_err_t cmd_uninstall_app(cJSON *json)
{
    cJSON *data = cJSON_GetObjectItem(json, "data");
    if (!data || !cJSON_IsString(data) || data->valuestring[0] == '\0') return ESP_OK;
    const char *id = data->valuestring;
    for (const char *c = id; *c; c++) {
        if (!((*c >= 'a' && *c <= 'z') || (*c >= '0' && *c <= '9') || *c == '_')) {
            ESP_LOGW(TAG, "uninstall_app: 非法 id: %s", id);
            return ESP_OK;
        }
    }
    game_uninstall(id);
    return ESP_OK;
}

/* ==================== 远程安装（Web 后台 → instruct install_app） ====================
 * 与固件同步同一条下载链路：先拉 index.json?installed=<id> 拿到脚本标称大小
 * （顺带刷新服务端已装登记），再按大小校验下载到同步目录，成功后把 id
 * 写进 installed.json —— 设备端商店「已装」页立即能看到。 */

/* 向 installed.json 的 installed 数组追加一个 id（存在则跳过；文件缺失则新建） */
static void game_installed_json_add(const char *dir, const char *id)
{
    char path[96];
    snprintf(path, sizeof(path), "%s/installed.json", dir);
    cJSON *root = NULL;
    FILE *f = fopen(path, "rb");
    if (f != NULL) {
        char buf[1024];
        size_t n = fread(buf, 1, sizeof(buf) - 1, f);
        fclose(f);
        buf[n] = '\0';
        root = cJSON_Parse(buf);
    }
    if (root == NULL) {
        root = cJSON_CreateObject();   /* 老设备没有 installed.json：新建 */
    }
    cJSON *arr = cJSON_GetObjectItem(root, "installed");
    if (!cJSON_IsArray(arr)) {
        cJSON_DeleteItemFromObject(root, "installed");
        arr = cJSON_CreateArray();
        cJSON_AddItemToObject(root, "installed", arr);
    }
    bool exists = false;
    cJSON *it = NULL;
    cJSON_ArrayForEach(it, arr) {
        if (cJSON_IsString(it) && strcmp(it->valuestring, id) == 0) {
            exists = true;
            break;
        }
    }
    if (!exists) cJSON_AddItemToArray(arr, cJSON_CreateString(id));
    char *out = cJSON_PrintUnformatted(root);
    if (out) {
        FILE *w = fopen(path, "wb");
        if (w) {
            fwrite(out, 1, strlen(out), w);
            fclose(w);
        }
        free(out);
    }
    cJSON_Delete(root);
}

/* 安装单个应用到同步目录；返回 0 成功 */
static int game_install(const char *id)
{
    const char *base = websocket_get_http_base();
    if (base == NULL || base[0] == '\0' || !wifi_is_connected()) {
        ESP_LOGW(TAG, "install_app: 网络未就绪，跳过 %s", id);
        return -1;
    }
    const char *dir = game_sync_dir();
    char url[640], path[96];

    /* 先拉清单拿标称大小：既做下载校验，也把服务端登记刷新成已装 */
    char dev_id[16];
    device_id_get_compact(dev_id, sizeof(dev_id));
    snprintf(url, sizeof(url),
             "%s/api/v1/apps/device/index.json?device=%s&installed=%s",
             base, dev_id, id);
    size_t n = 0;
    uint8_t *idx = gif_downloader_fetch_url(url, &n);
    if (idx == NULL || n == 0) {
        if (idx) free(idx);
        ESP_LOGW(TAG, "install_app: 清单拉取失败 %s", id);
        return -1;
    }
    cJSON *root = cJSON_ParseWithLength((const char *)idx, n);
    free(idx);
    if (root == NULL) {
        ESP_LOGW(TAG, "install_app: 清单解析失败 %s", id);
        return -1;
    }
    int expect = -1;
    char want[80];
    snprintf(want, sizeof(want), "%s.lua", id);
    cJSON *files = cJSON_GetObjectItem(root, "files");
    if (cJSON_IsArray(files)) {
        cJSON *it = NULL;
        cJSON_ArrayForEach(it, files) {
            cJSON *name = cJSON_GetObjectItem(it, "name");
            cJSON *size = cJSON_GetObjectItem(it, "size");
            if (cJSON_IsString(name) && strcmp(name->valuestring, want) == 0 &&
                cJSON_IsNumber(size)) {
                expect = (int)size->valuedouble;
                break;
            }
        }
    }
    cJSON_Delete(root);
    if (expect <= 0) {
        ESP_LOGW(TAG, "install_app: 服务端无此应用或未上架: %s", id);
        return -1;
    }

    snprintf(path, sizeof(path), "%s/%s.lua", dir, id);
    snprintf(url, sizeof(url), "%s/api/v1/apps/device/file/%s.lua", base, id);
    if (!game_http_fetch_to_file(url, path, expect)) {
        ESP_LOGW(TAG, "install_app: 脚本下载失败 %s", id);
        return -1;
    }
    game_installed_json_add(dir, id);
    ESP_LOGI(TAG, "install_app: 已安装 %s (%d 字节) → %s", id, expect, dir);
    return 0;
}

/* 安装必须独立任务跑（esp_http_client 栈需求大，指令分发上下文栈小）；
 * id 复制到静态缓冲区再传（cJSON 在指令分发返回后即被释放） */
static volatile bool s_install_running = false;
static char s_install_id[24];

static void game_install_task(void *arg)
{
    game_install((const char *)arg);
    s_install_running = false;
    vTaskDelete(NULL);
}

/* install_app: data 为应用 id（[a-z0-9_]，服务端 Web 后台下发） */
static esp_err_t cmd_install_app(cJSON *json)
{
    cJSON *data = cJSON_GetObjectItem(json, "data");
    if (!data || !cJSON_IsString(data) || data->valuestring[0] == '\0') return ESP_OK;
    const char *id = data->valuestring;
    for (const char *c = id; *c; c++) {
        if (!((*c >= 'a' && *c <= 'z') || (*c >= '0' && *c <= '9') || *c == '_')) {
            ESP_LOGW(TAG, "install_app: 非法 id: %s", id);
            return ESP_OK;
        }
    }
    if (s_install_running) {
        ESP_LOGW(TAG, "install_app: 上一次安装还在进行，忽略 %s", id);
        return ESP_OK;
    }
    snprintf(s_install_id, sizeof(s_install_id), "%s", id);
    s_install_running = true;
    if (xTaskCreate(game_install_task, "appinstall", 8192,
                    s_install_id, 1, NULL) != pdPASS) {
        s_install_running = false;
        ESP_LOGW(TAG, "install_app: 创建安装任务失败");
        return ESP_OK;
    }
    return ESP_OK;
}

void register_game_commands(void)
{
    static command_entry_t cmds[] = {
        {
            .type = "instruct", .command_id = "uninstall_app",
            .handler = cmd_uninstall_app, .description = "远程卸载设备应用",
            .resource = CMD_RES_STORAGE
        },
        {
            .type = "instruct", .command_id = "install_app",
            .handler = cmd_install_app, .description = "远程安装设备应用",
            .resource = CMD_RES_STORAGE
        },
    };
    for (int i = 0; i < sizeof(cmds) / sizeof(cmds[0]); i++) {
        command_registry_add(&cmds[i]);
    }
    ESP_LOGI(TAG, "游戏指令注册完成: uninstall_app, install_app");
}

bool game_mode_active(void)
{
    return s_active;
}

void game_mode_enter(void)
{
    const char *menu = game_menu_path();
    if (menu == NULL) {
        /* 无 SD 卡且还没同步过：启动现场同步（独立任务，esp_http_client
           需要较大栈，不能跑在 4KB 的菜单任务栈上），阻塞等待其结束 */
        ESP_LOGW(TAG, "未找到游戏菜单，开始从服务器同步到内置存储");
        game_sync_start();
        game_sync_wait();
        menu = game_menu_path();
    }
    if (menu == NULL) {
        ESP_LOGE(TAG, "游戏不可用：无 SD 卡且服务器同步失败");
        /* 从菜单选择进入：恢复按键与界面，避免黑屏 */
        keys_set_game_mode(false);
        eeui_port_set_ui_suspended(false);
        return;
    }
    game_mode_enter_file(menu);
}

/* 商店脚本位置：与游戏同一目录（SD 卡优先，其次内置存储） */
static const char *game_store_path(void)
{
    struct stat st;
    if (stat(GAME_SD_DIR "/store.lua", &st) == 0) {
        return GAME_SD_DIR "/store.lua";
    }
    if (stat(GAME_SPIFFS_DIR "/store.lua", &st) == 0) {
        return GAME_SPIFFS_DIR "/store.lua";
    }
    return NULL;
}

void game_mode_enter_store(void)
{
    const char *store = game_store_path();
    if (store == NULL) {
        /* 开机同步还没跑完（或首次升级到带商店的固件）：现场补一次 */
        ESP_LOGW(TAG, "未找到 store.lua，先同步一次");
        game_sync_start();
        game_sync_wait();
        store = game_store_path();
    }
    if (store == NULL) {
        ESP_LOGE(TAG, "应用商店不可用：store.lua 未同步成功");
        keys_set_game_mode(false);
        eeui_port_set_ui_suspended(false);
        return;
    }
    game_mode_enter_file(store);
}

void game_mode_enter_file(const char *path)
{
    if (s_active) {
        // 已在游戏模式：停止当前脚本后再运行新脚本
        lua_commands_stop();
    }
    s_active = true;
    keys_set_game_mode(true);
    /* 启动脚本前先清掉功能选择层，避免游戏菜单叠在半透明背景上 */
    eeui_port_hide_launcher();
    /* 游戏期间屏蔽表情/字幕/下载进度等后台 UI，避免盖住游戏画面 */
    eeui_port_set_ui_suspended(true);
    /* 游戏期间跳过屏保/省电，这里刷新一次空闲计时，避免退出后立刻黑屏 */
    power_manager_notify_user_activity();
    ESP_LOGI(TAG, "进入游戏模式，运行: %s", path);
    if (!lua_commands_start_file(path, true)) {
        /* 启动失败（Lua 未就绪/内存不足/队列满）绝不能静默返回：
           此刻功能菜单已被隐藏、后台 UI 已挂起，静默 = 用户面对一片空白屏，
           而且 keys_in_game() 还在，BOOT 事件推进游戏队列没人消费，
           长按也退不出去（现场表现：进应用一片空白，只能重启）。 */
        ESP_LOGE(TAG, "Lua 脚本启动失败: %s", path);
        eeui_port_show_hint("应用没能启动", "内存不足或系统忙，稍后再试", NULL, 2000);
        game_mode_exit();
        return;
    }
}

void game_mode_exit(void)
{
    if (!s_active) {
        return;
    }
    s_active = false;
    ESP_LOGI(TAG, "退出游戏模式");
    eeui_port_set_ui_suspended(false);
    // 先关掉按键事件模式，让 Lua 脚本的 keys.game() 循环尽快退出
    keys_set_game_mode(false);
    lua_commands_stop();
    /* 游戏期间屏保/省电被跳过，空闲计时早已超时：
     * 退出时刷新计时并恢复亮度，否则回到主界面会立刻黑屏 */
    power_manager_notify_user_activity();
}

void game_mode_toggle(void)
{
    if (s_active) {
        game_mode_exit();
    } else {
        game_mode_enter();
    }
}
