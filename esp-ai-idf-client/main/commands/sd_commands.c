/**
 * sd_commands.c - SD 卡内容查询指令（AI 工具 list_sd_files / read_sd_file 使用）
 *
 * sd_list: data = 目录路径（空或 "/" 表示根目录），回复：
 *   {"type":"instruct","command_id":"device_state_result",
 *    "data":"sd_list=path=/sdcard;item=a.txt|file|123;item=dir1|dir|0;count=2"}
 *   未插卡时 data="sd_list=unmounted"
 *
 * sd_read: data = 文件路径，回复：
 *   {"type":"instruct","command_id":"device_state_result",
 *    "data":"sd_read=path=/sdcard/a.txt;size=123;read=123;truncated=0;content=..."}
 *   超过 SD_READ_MAX 字节会被截断（truncated=1），控制字符替换为 '.'。
 *
 * sd_delete: data = 要删除的路径（文件或目录，目录递归删除），回复：
 *   {"type":"instruct","command_id":"device_state_result",
 *    "data":"sd_delete=ok;path=/sdcard/apps/app_x;type=dir"}
 *   用于卸载 AI 现场做的应用（桌面注册表摘掉后，脚本和图标一起删）。
 *   根目录 /sdcard 拒绝删除。
 *
 * 所有路径都限制在 /sdcard 下，拒绝 ".."。
 */
#include "command_registry.h"
#include "sdcard.h"
#include "esp_spiffs.h"
#include "esp_log.h"
#include "esp_http_client.h"
#include "esp_crt_bundle.h"
#include "esp_attr.h"
#include "esp_heap_caps.h"
#include "cJSON.h"
#include "freertos/FreeRTOS.h"
#include "freertos/idf_additions.h"
#include "freertos/task.h"
#include <dirent.h>
#include <sys/stat.h>
#include <stdio.h>
#include <stdbool.h>
#include <stdlib.h>
#include <string.h>
#include <errno.h>
#include <unistd.h>

static const char *TAG = "cmd_sd";

#define SD_LIST_MAX      40       // 单次最多返回的目录项
#define SD_READ_MAX      1500     // 单次最多返回的文件字节数
#define SD_WRITE_MAX     4096     // 单次最多写入的字节数
#define SD_REPLY_BUF     3072

// 指令按顺序执行，可用静态缓冲，避免占用 WebSocket 任务栈
// 缓冲放 PSRAM：仅指令任务上下文使用，不参与 DMA，外置省内部 RAM
static EXT_RAM_BSS_ATTR char s_reply_buf[SD_REPLY_BUF];

static void reply_state(const char *data)
{
    extern esp_err_t websocket_send_text(const char *text);

    cJSON *root = cJSON_CreateObject();
    if (!root) return;
    cJSON_AddStringToObject(root, "type", "instruct");
    cJSON_AddStringToObject(root, "command_id", "device_state_result");
    cJSON_AddStringToObject(root, "data", data);
    char *out = cJSON_PrintUnformatted(root);
    if (out) {
        websocket_send_text(out);
        cJSON_free(out);
    }
    cJSON_Delete(root);
}

/* 内置 SPIFFS 是否可用（挂载失败时 esp_spiffs_info 返回非 OK） */
static bool spiffs_ready(void)
{
    size_t total = 0, used = 0;
    return esp_spiffs_info("storage", &total, &used) == ESP_OK;
}

/* 应用存储根：优先 SD 卡，没插卡时落到内置 SPIFFS。
   很多板子根本没有卡槽，AI 现场做的应用必须还能装得下，
   所以 /apps/... 这类"设备路径"按当前根动态解析，服务端不用关心存在哪。 */
static const char *app_storage_root(void)
{
    return sdcard_is_mounted() ? "/sdcard" : "/spiffs";
}

static bool storage_ready(void)
{
    return sdcard_is_mounted() || spiffs_ready();
}

/** 归一化路径：拒绝 .. 穿越，按当前存储根重写前缀。
 *  传 "/apps/x/main.lua" → /sdcard/apps/x/main.lua 或 /spiffs/apps/x/main.lua。
 *  也接受带旧根的绝对路径（/sdcard/... 或 /spiffs/...），一律按当前根重拼，
 *  这样换卡/拔卡后旧注册表里的绝对路径依然能用。 */
static bool resolve_sd_path(const char *in, char *out, size_t out_size)
{
    if (!in || !in[0]) in = "/";
    if (strstr(in, "..")) return false;

    const char *rest = in;
    if (strncmp(in, "/sdcard", 7) == 0) {
        rest = in + 7;
    } else if (strncmp(in, "/spiffs", 7) == 0) {
        rest = in + 7;
    }
    if (rest[0] == '\0') rest = "/";

    const char *root = app_storage_root();
    if (rest[0] == '/') {
        snprintf(out, out_size, "%s%s", root, rest);
    } else {
        snprintf(out, out_size, "%s/%s", root, rest);
    }
    return true;
}

static const char *cmd_data_string(cJSON *json)
{
    cJSON *data = cJSON_GetObjectItem(json, "data");
    return (data && cJSON_IsString(data)) ? data->valuestring : "";
}

static esp_err_t cmd_sd_list(cJSON *json)
{
    if (!storage_ready()) {
        reply_state("sd_list=unmounted");
        return ESP_OK;
    }

    char path[192];
    if (!resolve_sd_path(cmd_data_string(json), path, sizeof(path))) {
        reply_state("sd_list=error:invalid path");
        return ESP_OK;
    }

    DIR *dir = opendir(path);
    if (!dir) {
        snprintf(s_reply_buf, sizeof(s_reply_buf), "sd_list=error:%s", strerror(errno));
        ESP_LOGW(TAG, "打开目录失败: %s (%s)", path, strerror(errno));
        reply_state(s_reply_buf);
        return ESP_OK;
    }

    // 目录项先单独拼，最后再补 count，避免中途截断算错数量
    // items[0] 必须初始化：空目录时下面 "%s" 会直接读它，未初始化会吐乱码
    char items[2048];
    items[0] = '\0';
    size_t items_len = 0;
    int count = 0;
    struct dirent *ent;
    while ((ent = readdir(dir)) != NULL) {
        if (!strcmp(ent->d_name, ".") || !strcmp(ent->d_name, "..")) continue;

        /* SPIFFS 是扁平命名空间：列 /apps 时 readdir 返回的是 "app_x/main.lua"
           这种带子路径的名字，而且目录本身不是对象（stat 必然失败）。
           这里把带 '/' 的条目归并成第一段目录项，让 sd_list 在 FATFS 和
           SPIFFS 上输出一致（item=app_x|dir|0）。
           FATFS 的 d_name 不含 '/'，走不到这个分支，行为不变。
           去重直接查已拼好的 items，省一个几十项的数组（handler 栈不宽裕）。 */
        const char *sub = strchr(ent->d_name, '/');
        if (sub != NULL) {
            size_t seg_len = (size_t)(sub - ent->d_name);
            if (seg_len == 0 || seg_len > 64) continue;

            char key[80];
            int klen = snprintf(key, sizeof(key), "item=%.*s|", (int)seg_len, ent->d_name);
            if (klen <= 0 || (size_t)klen >= sizeof(key)) continue;
            if (items_len > 0 && strstr(items, key) != NULL) continue;

            if (count >= SD_LIST_MAX) break;
            int n = snprintf(items + items_len, sizeof(items) - items_len, "%sdir|0;", key);
            if (n <= 0 || (size_t)n >= sizeof(items) - items_len) break;
            items_len += (size_t)n;
            count++;
            continue;
        }

        if (count >= SD_LIST_MAX) break;

        char full[512];
        snprintf(full, sizeof(full), "%s/%s", path, ent->d_name);

        bool is_dir = (ent->d_type == DT_DIR);
        long size = 0;
        struct stat st;
        if (stat(full, &st) == 0) {
            is_dir = S_ISDIR(st.st_mode);
            size = (long)st.st_size;
        }

        int n = snprintf(items + items_len, sizeof(items) - items_len,
                         "item=%s|%s|%ld;", ent->d_name, is_dir ? "dir" : "file", size);
        if (n <= 0 || (size_t)n >= sizeof(items) - items_len) break;
        items_len += (size_t)n;
        count++;
    }
    closedir(dir);

    snprintf(s_reply_buf, sizeof(s_reply_buf), "sd_list=path=%s;%scount=%d", path, items, count);
    ESP_LOGI(TAG, "列出目录 %s: %d 项", path, count);
    reply_state(s_reply_buf);
    return ESP_OK;
}

static esp_err_t cmd_sd_read(cJSON *json)
{
    if (!storage_ready()) {
        reply_state("sd_read=unmounted");
        return ESP_OK;
    }

    char path[192];
    if (!resolve_sd_path(cmd_data_string(json), path, sizeof(path))) {
        reply_state("sd_read=error:invalid path");
        return ESP_OK;
    }

    struct stat st;
    if (stat(path, &st) != 0 || S_ISDIR(st.st_mode)) {
        snprintf(s_reply_buf, sizeof(s_reply_buf), "sd_read=error:%s",
                 S_ISDIR(st.st_mode) ? "is a directory" : strerror(errno));
        reply_state(s_reply_buf);
        return ESP_OK;
    }

    FILE *f = fopen(path, "rb");
    if (!f) {
        snprintf(s_reply_buf, sizeof(s_reply_buf), "sd_read=error:%s", strerror(errno));
        reply_state(s_reply_buf);
        return ESP_OK;
    }

    char content[SD_READ_MAX + 1];
    size_t rd = fread(content, 1, SD_READ_MAX, f);
    fclose(f);

    // 控制字符替换为 '.'：避免 JSON 里出现 \0 等破坏消息的字节
    for (size_t i = 0; i < rd; i++) {
        unsigned char c = (unsigned char)content[i];
        if (c < 0x09 || (c > 0x0A && c < 0x20)) content[i] = '.';
    }
    content[rd] = '\0';

    long size = (long)st.st_size;
    snprintf(s_reply_buf, sizeof(s_reply_buf),
             "sd_read=path=%s;size=%ld;read=%u;truncated=%d;content=%s",
             path, size, (unsigned)rd, (size > (long)rd) ? 1 : 0, content);
    ESP_LOGI(TAG, "读取文件 %s: %ld 字节，返回 %u 字节", path, size, (unsigned)rd);
    reply_state(s_reply_buf);
    return ESP_OK;
}

/**
 * sd_write: data = JSON 字符串 {"path":"/a.txt","content":"...","append":false}
 * 自动创建一级父目录；单次最多 SD_WRITE_MAX 字节。
 * 回复: sd_write=ok;path=/sdcard/a.txt;bytes=12
 */
static esp_err_t cmd_sd_write(cJSON *json)
{
    if (!storage_ready()) {
        reply_state("sd_write=unmounted");
        return ESP_OK;
    }

    cJSON *req = cJSON_Parse(cmd_data_string(json));
    if (!req) {
        reply_state("sd_write=error:invalid request json");
        return ESP_OK;
    }

    cJSON *p = cJSON_GetObjectItem(req, "path");
    cJSON *c = cJSON_GetObjectItem(req, "content");
    cJSON *a = cJSON_GetObjectItem(req, "append");
    const char *path_in = (p && cJSON_IsString(p)) ? p->valuestring : "";
    const char *content = (c && cJSON_IsString(c)) ? c->valuestring : "";
    bool append = (a && cJSON_IsTrue(a));

    char path[192];
    if (!path_in[0] || !resolve_sd_path(path_in, path, sizeof(path))) {
        cJSON_Delete(req);
        reply_state("sd_write=error:invalid path");
        return ESP_OK;
    }

    size_t len = strlen(content);
    if (len > SD_WRITE_MAX) {
        cJSON_Delete(req);
        snprintf(s_reply_buf, sizeof(s_reply_buf),
                 "sd_write=error:content too large (%u > %d)", (unsigned)len, SD_WRITE_MAX);
        reply_state(s_reply_buf);
        return ESP_OK;
    }

    // 自动创建一级父目录（如写 /doc/a.txt 时自动建 /sdcard/doc）
    char parent[192];
    snprintf(parent, sizeof(parent), "%s", path);
    char *slash = strrchr(parent, '/');
    if (slash && slash != parent) {
        *slash = '\0';
        mkdir(parent, 0777);  // 已存在时返回 EEXIST，忽略
    }

    FILE *f = fopen(path, append ? "ab" : "wb");
    if (!f) {
        cJSON_Delete(req);
        snprintf(s_reply_buf, sizeof(s_reply_buf), "sd_write=error:%s", strerror(errno));
        reply_state(s_reply_buf);
        return ESP_OK;
    }

    size_t written = fwrite(content, 1, len, f);
    fclose(f);
    cJSON_Delete(req);

    if (written != len) {
        snprintf(s_reply_buf, sizeof(s_reply_buf), "sd_write=error:write incomplete %u/%u",
                 (unsigned)written, (unsigned)len);
        reply_state(s_reply_buf);
        return ESP_OK;
    }

    snprintf(s_reply_buf, sizeof(s_reply_buf), "sd_write=ok;path=%s;bytes=%u",
             path, (unsigned)written);
    ESP_LOGI(TAG, "写入文件 %s: %u 字节%s", path, (unsigned)written, append ? "（追加）" : "");
    reply_state(s_reply_buf);
    return ESP_OK;
}

/* sd_download: data = {"url":"/api/...","path":"/books/a.txt"}
 * url 可写相对路径，自动拼接当前服务器 HTTP 地址。
 * 大文件（电子书）走 HTTP 直下，避免 sd_write 分块往返过慢。
 * 回复: sd_download=ok;path=/sdcard/books/a.txt;bytes=123 */
typedef struct {
    char url[320];
    char path[192];
    bool stack_in_psram;
} sd_dl_job_t;

static void sd_dl_task(void *arg)
{
    sd_dl_job_t *job = (sd_dl_job_t *)arg;
    char msg[400];
    size_t total = 0;
    bool ok = false;
    bool from_psram = job->stack_in_psram;

    FILE *file = fopen(job->path, "wb");
    if (!file) {
        snprintf(msg, sizeof(msg), "sd_download=error:open failed %s", job->path);
        reply_state(msg);
        free(job);
        if (from_psram) vTaskDeleteWithCaps(NULL); else vTaskDelete(NULL);
        return;
    }

    esp_http_client_config_t cfg = {0};
    cfg.url = job->url;
    cfg.timeout_ms = 120000;
    cfg.keep_alive_enable = false;
    cfg.buffer_size = 4096;
    // 挂载证书 bundle，HTTPS 请求才能校验服务器证书
    cfg.crt_bundle_attach = esp_crt_bundle_attach;

    esp_http_client_handle_t client = esp_http_client_init(&cfg);
    int http_status = -1;
    esp_err_t open_err = ESP_FAIL;
    if (client) {
        open_err = esp_http_client_open(client, 0);
        if (open_err == ESP_OK) {
            esp_http_client_fetch_headers(client);
            http_status = esp_http_client_get_status_code(client);
            if (http_status == 200) {
                char *buf = malloc(4096);
                if (buf) {
                    ok = true;
                    while (1) {
                        int n = esp_http_client_read(client, buf, 4096);
                        if (n < 0) { ok = false; break; }
                        if (n == 0) break;
                        if (fwrite(buf, 1, (size_t)n, file) != (size_t)n) { ok = false; break; }
                        total += (size_t)n;
                    }
                    free(buf);
                }
            }
            esp_http_client_close(client);
        }
        esp_http_client_cleanup(client);
    }

    if (fclose(file) != 0) ok = false;
    if (ok) {
        snprintf(msg, sizeof(msg), "sd_download=ok;path=%s;bytes=%u",
                 job->path, (unsigned)total);
    } else {
        unlink(job->path);
        snprintf(msg, sizeof(msg), "sd_download=error:st=%d;open=%s;n=%u;url=%s",
                 http_status, esp_err_to_name(open_err), (unsigned)total, job->url);
    }
    ESP_LOGI(TAG, "%s", msg);
    reply_state(msg);
    free(job);
    if (from_psram) vTaskDeleteWithCaps(NULL); else vTaskDelete(NULL);
}

static esp_err_t cmd_sd_download(cJSON *json)
{
    if (!storage_ready()) {
        reply_state("sd_download=unmounted");
        return ESP_OK;
    }
    cJSON *req = cJSON_Parse(cmd_data_string(json));
    if (!req) {
        reply_state("sd_download=error:invalid request json");
        return ESP_OK;
    }
    cJSON *u = cJSON_GetObjectItem(req, "url");
    cJSON *p = cJSON_GetObjectItem(req, "path");
    const char *url_ptr = (u && cJSON_IsString(u)) ? u->valuestring : "";
    const char *path_in = (p && cJSON_IsString(p)) ? p->valuestring : "";

    char path[192];
    char url_in[320];
    snprintf(url_in, sizeof(url_in), "%s", url_ptr);
    bool path_ok = path_in[0] && resolve_sd_path(path_in, path, sizeof(path));
    cJSON_Delete(req);   /* url_in/path 已拷贝，之后不再引用 cJSON 内存 */
    if (!url_in[0] || !path_ok) {
        reply_state("sd_download=error:invalid path or url");
        return ESP_OK;
    }

    char parent[192];
    snprintf(parent, sizeof(parent), "%s", path);
    char *slash = strrchr(parent, '/');
    if (slash && slash != parent) {
        *slash = '\0';
        mkdir(parent, 0777);
    }

    sd_dl_job_t *job = calloc(1, sizeof(*job));
    if (!job) {
        reply_state("sd_download=error:no memory");
        return ESP_OK;
    }
    snprintf(job->path, sizeof(job->path), "%s", path);
    if (url_in[0] == '/') {
        extern const char *websocket_get_http_base(void);
        const char *base = websocket_get_http_base();
        if (!base || !base[0]) {
            free(job);
            reply_state("sd_download=error:no server base");
            return ESP_OK;
        }
        snprintf(job->url, sizeof(job->url), "%s%s", base, url_in);
    } else {
        snprintf(job->url, sizeof(job->url), "%s", url_in);
    }

    if (xTaskCreate(sd_dl_task, "sd_dl", 6144, job, 4, NULL) != pdPASS) {
        /* 内部 RAM 紧张时把任务栈放到 PSRAM —— 但只在 SD 卡上安全：
           SD 走 SDMMC/SPI 外设，写文件不关 flash cache；而内置 SPIFFS 就在
           flash 上，写它时 cache 被关闭，PSRAM 栈会让
           esp_task_stack_is_sane_cache_disabled() 直接断言（rst:0xc 无限重启，
           memfix31/32 已踩过两次）。没卡时宁可报错，也不能把任务扔进 PSRAM。 */
        if (!sdcard_is_mounted()) {
            free(job);
            reply_state("sd_download=error:no internal ram for spiffs write");
            return ESP_OK;
        }
        job->stack_in_psram = true;
        if (xTaskCreateWithCaps(sd_dl_task, "sd_dl", 8192, job, 4, NULL,
                                MALLOC_CAP_SPIRAM) != pdPASS) {
            free(job);
            reply_state("sd_download=error:task create failed");
        }
    }
    return ESP_OK;
}

/* 递归删除（只服务于卸载应用目录，深度有限）。
   路径已由 resolve_sd_path 限制在当前存储根下并拒绝 ".."，这里再挡一层根目录。

   不能靠 stat 判断"是不是目录"：SPIFFS 没有目录对象，stat("/spiffs/apps/x")
   只会返回 ENOENT，而里面其实有文件。所以先试 unlink，失败了再按目录枚举——
   对 FATFS 是 EISDIR，对 SPIFFS 是 ENOENT，两种都能落到目录分支。
   同理收尾的 rmdir 在 SPIFFS 上是 ENOTSUP，不能当成失败。 */
static esp_err_t sd_delete_path(const char *path, int depth)
{
    if (depth > 4) return ESP_ERR_INVALID_STATE;

    if (unlink(path) == 0) return ESP_OK;   /* 文件 */

    DIR *dir = opendir(path);
    if (!dir) return ESP_ERR_NOT_FOUND;

    char child[256];
    esp_err_t ret = ESP_OK;
    struct dirent *ent;
    while ((ent = readdir(dir)) != NULL) {
        if (!strcmp(ent->d_name, ".") || !strcmp(ent->d_name, "..")) continue;
        int n = snprintf(child, sizeof(child), "%s/%s", path, ent->d_name);
        if (n <= 0 || n >= (int)sizeof(child)) {
            ret = ESP_ERR_INVALID_SIZE;
            continue;
        }
        esp_err_t r = sd_delete_path(child, depth + 1);
        if (r != ESP_OK && r != ESP_ERR_NOT_FOUND) ret = r;
    }
    closedir(dir);

    if (rmdir(path) != 0 && errno != ENOTSUP) {
        ESP_LOGW(TAG, "rmdir 失败: %s (%s)", path, strerror(errno));
        ret = ESP_FAIL;
    }
    return ret;
}

static esp_err_t cmd_sd_delete(cJSON *json)
{
    if (!storage_ready()) {
        reply_state("sd_delete=unmounted");
        return ESP_OK;
    }

    char path[192];
    if (!resolve_sd_path(cmd_data_string(json), path, sizeof(path))) {
        reply_state("sd_delete=error:invalid path");
        return ESP_OK;
    }

    /* 根目录保护：误删整张卡没有恢复手段 */
    size_t plen = strlen(path);
    while (plen > 1 && path[plen - 1] == '/') path[--plen] = '\0';
    if (!strcmp(path, "/sdcard") || !strcmp(path, "/spiffs")) {
        reply_state("sd_delete=error:refuse root");
        return ESP_OK;
    }

    /* 判断存不存在：
       - FATFS：stat 对文件和目录都成功，直接判类型
       - SPIFFS：目录不是对象，stat 必然失败；而且 SPIFFS_opendir 完全忽略路径、
         总是返回成功（按前缀枚举），所以"能 opendir"不代表存在，
         必须看前缀下有没有实际条目，否则删一个不存在的应用也会报 ok。 */
    bool is_dir = false;
    struct stat st;
    if (stat(path, &st) == 0) {
        is_dir = S_ISDIR(st.st_mode);
    } else {
        if (unlink(path) == 0) {
            snprintf(s_reply_buf, sizeof(s_reply_buf), "sd_delete=ok;path=%s;type=file", path);
            ESP_LOGI(TAG, "已删除 %s（文件）", path);
            reply_state(s_reply_buf);
            return ESP_OK;
        }
        DIR *dir = opendir(path);
        if (!dir) {
            reply_state("sd_delete=error:not found");
            return ESP_OK;
        }
        bool any = false;
        struct dirent *ent;
        while ((ent = readdir(dir)) != NULL) {
            if (!strcmp(ent->d_name, ".") || !strcmp(ent->d_name, "..")) continue;
            any = true;
            break;
        }
        closedir(dir);
        if (!any) {
            reply_state("sd_delete=error:not found");
            return ESP_OK;
        }
        is_dir = true;
    }

    esp_err_t del_ret;
    if (is_dir) {
        del_ret = sd_delete_path(path, 0);
    } else {
        /* stat 命中的普通文件（FATFS 上走这条；SPIFFS 文件已在上面 unlink 掉了） */
        del_ret = (unlink(path) == 0) ? ESP_OK : ESP_FAIL;
    }

    if (del_ret == ESP_OK) {
        snprintf(s_reply_buf, sizeof(s_reply_buf), "sd_delete=ok;path=%s;type=%s",
                 path, is_dir ? "dir" : "file");
        ESP_LOGI(TAG, "已删除 %s（%s）", path, is_dir ? "目录" : "文件");
    } else {
        snprintf(s_reply_buf, sizeof(s_reply_buf), "sd_delete=error:%s", strerror(errno));
        ESP_LOGW(TAG, "删除失败 %s: %s", path, strerror(errno));
    }
    reply_state(s_reply_buf);
    return ESP_OK;
}

void register_sd_commands(void)
{
    extern void command_registry_add(command_entry_t *entry);

    static command_entry_t cmd_sd_list_entry = {
        .type = "instruct", .command_id = "sd_list",
        .handler = cmd_sd_list, .description = "列出 SD 卡目录内容",
        .cap = CMD_CAP_READONLY, .data_kind = CMD_DATA_STRING
    };
    static command_entry_t cmd_sd_read_entry = {
        .type = "instruct", .command_id = "sd_read",
        .handler = cmd_sd_read, .description = "读取 SD 卡文本文件",
        .cap = CMD_CAP_READONLY, .data_kind = CMD_DATA_STRING
    };
    /* 【sd_write 原先是漏标的，"漏标 = 常规"让它对任何脚本开放。
       它能覆盖 /sdcard 下任意文件——包括 AI 现场做的应用脚本本身，
       等于给了脚本一个改自己/改别人的写入口。改为可信档。 */
    static command_entry_t cmd_sd_write_entry = {
        .type = "instruct", .command_id = "sd_write",
        .handler = cmd_sd_write, .description = "写入 SD 卡文本文件",
        .cap = CMD_CAP_TRUSTED, .data_kind = CMD_DATA_JSON,
        .resource = CMD_RES_STORAGE
    };
    /* sd_download 同理：能从远端拉文件落盘，且占带宽 */
    static command_entry_t cmd_sd_download_entry = {
        .type = "instruct", .command_id = "sd_download",
        .handler = cmd_sd_download, .description = "从服务器下载文件到 SD 卡",
        .cap = CMD_CAP_TRUSTED, .data_kind = CMD_DATA_JSON,
        .resource = CMD_RES_STORAGE
    };
    static command_entry_t cmd_sd_delete_entry = {
        .type = "instruct", .command_id = "sd_delete",
        .handler = cmd_sd_delete, .description = "删除 SD 卡文件或目录（递归）",
        .cap = CMD_CAP_TRUSTED, .data_kind = CMD_DATA_STRING,
        .resource = CMD_RES_STORAGE
    };
    command_registry_add(&cmd_sd_list_entry);
    command_registry_add(&cmd_sd_read_entry);
    command_registry_add(&cmd_sd_write_entry);
    command_registry_add(&cmd_sd_download_entry);
    command_registry_add(&cmd_sd_delete_entry);
}
