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
 * 所有路径都限制在 /sdcard 下，拒绝 ".."。
 */
#include "command_registry.h"
#include "sdcard.h"
#include "esp_log.h"
#include "esp_http_client.h"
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

/** 归一化路径：限制在 /sdcard 下，拒绝 .. 穿越；空串视为根目录 */
static bool resolve_sd_path(const char *in, char *out, size_t out_size)
{
    if (!in || !in[0]) in = "/";
    if (strstr(in, "..")) return false;

    if (strncmp(in, "/sdcard", 7) == 0) {
        snprintf(out, out_size, "%s", in);
    } else if (in[0] == '/') {
        snprintf(out, out_size, "/sdcard%s", in);
    } else {
        snprintf(out, out_size, "/sdcard/%s", in);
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
    if (!sdcard_is_mounted()) {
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
    char items[2048];
    size_t items_len = 0;
    int count = 0;
    struct dirent *ent;
    while ((ent = readdir(dir)) != NULL) {
        if (!strcmp(ent->d_name, ".") || !strcmp(ent->d_name, "..")) continue;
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
    if (!sdcard_is_mounted()) {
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
    if (!sdcard_is_mounted()) {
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
    if (!sdcard_is_mounted()) {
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
        /* 内部 RAM 紧张时把任务栈放到 PSRAM */
        job->stack_in_psram = true;
        if (xTaskCreateWithCaps(sd_dl_task, "sd_dl", 8192, job, 4, NULL,
                                MALLOC_CAP_SPIRAM) != pdPASS) {
            free(job);
            reply_state("sd_download=error:task create failed");
        }
    }
    return ESP_OK;
}

void register_sd_commands(void)
{
    extern void command_registry_add(command_entry_t *entry);

    static command_entry_t cmd_sd_list_entry = {
        .type = "instruct", .command_id = "sd_list",
        .handler = cmd_sd_list, .description = "列出 SD 卡目录内容"
    };
    static command_entry_t cmd_sd_read_entry = {
        .type = "instruct", .command_id = "sd_read",
        .handler = cmd_sd_read, .description = "读取 SD 卡文本文件"
    };
    static command_entry_t cmd_sd_write_entry = {
        .type = "instruct", .command_id = "sd_write",
        .handler = cmd_sd_write, .description = "写入 SD 卡文本文件"
    };
    static command_entry_t cmd_sd_download_entry = {
        .type = "instruct", .command_id = "sd_download",
        .handler = cmd_sd_download, .description = "从服务器下载文件到 SD 卡"
    };
    command_registry_add(&cmd_sd_list_entry);
    command_registry_add(&cmd_sd_read_entry);
    command_registry_add(&cmd_sd_write_entry);
    command_registry_add(&cmd_sd_download_entry);
}
