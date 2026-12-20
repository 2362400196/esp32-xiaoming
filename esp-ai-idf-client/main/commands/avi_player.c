/**
 * avi_player.c - SD 卡 AVI（MJPEG 视频 + PCM 音频）本地播放
 *
 * 与 video_commands.c 的关系：
 *   - .vvp 是「逐帧 JPEG 文本包 + 独立 MP3」的项目私有格式，走 video_play；
 *   - .avi 是网上现成的封装格式，走本文件新增的 video_play_avi，互不干扰：
 *     不碰 video_play / 网络边下边播的任何代码，独立文件、独立指令、独立任务。
 *
 * 播放链路（全部复用现有实现）：
 *   1. 解析 RIFF/AVI：hdrl → avih / strl(strh+strf) 取编码与音频参数；
 *   2. movi 里按顺序取视频块（00dc/00db，JPEG）和音频块（01wb，PCM）；
 *      idx1 存在则用索引直接定位块，没有就把 movi 顺序扫一遍自建索引；
 *   3. 视频块交给 eeui_port_video_direct_frame（JPEG 解码 + RGB565 直推屏，
 *      播放期间挂起 LVGL 重绘，结束整屏重画）；
 *   4. 音频块按 16kHz/16bit/单声道 PCM 写 audio_video_write_pcm（spk_task 直通 I2S）；
 *   5. 音频是唯一主时钟：played = 已喂 PCM − 未播出 PCM，再用 video_clock 那套
 *      单调时钟平滑（落后 80ms 追、超前 150ms 等），视频按 PTS 上屏、落后就丢帧。
 *
 * 只支持 MJPEG + 16kHz 单声道 16bit PCM：H.264/MP3 等编码直接给出中文报错，
 * 不做静默降级（用户要求"明确报错，不要静默失败"）。
 *
 * 指令：
 *   video_play_avi  data = {"path":"/sdcard/video/demo.avi"}
 *   （兼容 {"video":"..."} 键名）
 * 回执：
 *   video_play_avi=started
 *   video_play_avi=done:frames=N,dropped=N,fps=x.y,avsync=+Nms
 *   video_play_avi=error:<中文原因>
 * B 键（或长按 B）退出。
 */
#include "cJSON.h"
#include "board_compat.h"
#include "config.h"
#include "eeui_port.h"
#include "game_mode.h"
#include "keys.h"
#include "power_manager.h"
#include "sdcard.h"
#include "commands/command_registry.h"
#include "esp_freertos_hooks.h"
#include "esp_heap_caps.h"
#include "esp_log.h"
#include "esp_timer.h"
#include "freertos/FreeRTOS.h"
#include "freertos/idf_additions.h"
#include "freertos/task.h"

#include <errno.h>
#include <fcntl.h>
#include <stdbool.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <unistd.h>

static const char *TAG = "avi";

#define AVI_PATH_MAX        192
#define AVI_JPEG_MAX        (64 * 1024)   /* 240x240 q5 实测 6~15KB；留足余量 */
#define AVI_AUDIO_READ_MAX  (8 * 1024)    /* 单次从卡上读的音频片 */
#define AVI_AUDIO_WRITE_MAX 512           /* 单次写 spk 流：小块才不会被丢 */
#define AVI_MAX_ENTRIES     200000        /* 索引条目上限（约 3 小时 15fps 片源） */

#define AVI_PREBUFFER_MS    700
#define AVI_AUDIO_AHEAD_MS  700
#define AVI_TICK_MS         10   /* FreeRTOS tick 默认 100Hz，小于 10ms 会退化成 0 tick */
#define AVI_END_DRAIN_MS    300
#define AVI_AUDIO_END_GRACE_MS 4000

/* ==================== 小工具 ==================== */
#define AVI_FCC(a, b, c, d) \
    ((uint32_t)(a) | ((uint32_t)(b) << 8) | ((uint32_t)(c) << 16) | ((uint32_t)(d) << 24))

static const uint32_t FCC_RIFF = AVI_FCC('R', 'I', 'F', 'F');
static const uint32_t FCC_AVI  = AVI_FCC('A', 'V', 'I', ' ');
static const uint32_t FCC_LIST = AVI_FCC('L', 'I', 'S', 'T');
static const uint32_t FCC_hdrl = AVI_FCC('h', 'd', 'r', 'l');
static const uint32_t FCC_strl = AVI_FCC('s', 't', 'r', 'l');
static const uint32_t FCC_movi = AVI_FCC('m', 'o', 'v', 'i');
static const uint32_t FCC_idx1 = AVI_FCC('i', 'd', 'x', '1');
static const uint32_t FCC_avih = AVI_FCC('a', 'v', 'i', 'h');
static const uint32_t FCC_strh = AVI_FCC('s', 't', 'r', 'h');
static const uint32_t FCC_strf = AVI_FCC('s', 't', 'r', 'f');

static uint16_t rd_u16(const uint8_t *p)
{
    return (uint16_t)((uint16_t)p[0] | ((uint16_t)p[1] << 8));
}

static uint32_t rd_u32(const uint8_t *p)
{
    return (uint32_t)p[0] | ((uint32_t)p[1] << 8) | ((uint32_t)p[2] << 16) |
           ((uint32_t)p[3] << 24);
}

/* fourcc 转可读文本：可打印 ASCII 原样输出，否则 0xXXXXXXXX */
static void fcc_text(uint32_t v, char *out, size_t outlen)
{
    char c[4] = {(char)(v & 0xFF), (char)((v >> 8) & 0xFF),
                 (char)((v >> 16) & 0xFF), (char)((v >> 24) & 0xFF)};
    for (int i = 0; i < 4; i++) {
        if (c[i] < 0x20 || c[i] > 0x7E) {
            snprintf(out, outlen, "0x%08X", (unsigned)v);
            return;
        }
    }
    snprintf(out, outlen, "%.4s", c);
}

static bool io_read_at(int fd, uint32_t off, void *buf, size_t n)
{
    if (lseek(fd, (off_t)off, SEEK_SET) < 0) return false;
    uint8_t *p = (uint8_t *)buf;
    size_t got = 0;
    while (got < n) {
        ssize_t r = read(fd, p + got, n - got);
        if (r <= 0) return false;
        got += (size_t)r;
    }
    return true;
}

typedef struct {
    uint32_t id;        /* fourcc（小端 u32） */
    uint32_t size;      /* 数据区大小 */
    uint32_t hdr_off;   /* 4CC 所在文件偏移 */
    uint32_t next;      /* 下一个块头偏移（已按偶数字节对齐） */
} avi_chunk_hdr_t;

static bool io_chunk_hdr(int fd, uint32_t pos, uint32_t limit, avi_chunk_hdr_t *h)
{
    uint8_t b[8];
    if (pos + 8 > limit) return false;
    if (!io_read_at(fd, pos, b, 8)) return false;
    h->id = rd_u32(b);
    h->size = rd_u32(b + 4);
    h->hdr_off = pos;
    uint64_t next = (uint64_t)pos + 8 + h->size + (h->size & 1u);
    h->next = (next > limit) ? limit : (uint32_t)next;
    return true;
}

/* ==================== 头部解析 ==================== */
typedef struct {
    uint32_t period_us;    /* 视频帧间隔（avih.dwMicroSecPerFrame 或 strh 推算） */
    uint32_t total_frames; /* avih 里声明的帧数（仅参考） */
    uint32_t width, height;
    int vid_stream;        /* hdrl 里第几个 strl（-1 = 没有） */
    int aud_stream;
    bool vid_is_mjpeg;
    char vid_tag[12];      /* 实际视频编码，报错用 */
    uint16_t aud_format;
    uint16_t aud_channels;
    uint16_t aud_bits;
    uint32_t aud_rate;
} avi_info_t;

static bool fcc_is_mjpeg(uint32_t v)
{
    return v == AVI_FCC('M', 'J', 'P', 'G') || v == AVI_FCC('m', 'j', 'p', 'g') ||
           v == AVI_FCC('J', 'P', 'E', 'G') || v == AVI_FCC('j', 'p', 'e', 'g') ||
           v == AVI_FCC('d', 'm', 'b', '1') || v == AVI_FCC('A', 'V', 'R', 'N') ||
           v == AVI_FCC('M', 'J', 'G', '0');
}

static void avi_parse_strl(int fd, uint32_t start, uint32_t end, int stream_no,
                           avi_info_t *info)
{
    uint32_t pos = start;
    uint32_t type = 0;
    uint32_t handler = 0;
    uint32_t scale = 0, rate = 0;
    uint8_t strf[40];
    uint32_t strf_len = 0;
    bool is_vids = false, is_auds = false;

    memset(strf, 0, sizeof(strf));
    while (pos + 8 <= end) {
        avi_chunk_hdr_t h;
        if (!io_chunk_hdr(fd, pos, end, &h)) break;
        if (h.id == FCC_strh && h.size >= 28) {
            uint8_t b[32];
            uint32_t want = h.size < sizeof(b) ? h.size : (uint32_t)sizeof(b);
            if (io_read_at(fd, h.hdr_off + 8, b, want)) {
                type = rd_u32(b);
                handler = rd_u32(b + 4);
                scale = rd_u32(b + 20);
                rate = rd_u32(b + 24);
                is_vids = (type == AVI_FCC('v', 'i', 'd', 's'));
                is_auds = (type == AVI_FCC('a', 'u', 'd', 's'));
            }
        } else if (h.id == FCC_strf && h.size >= 16) {
            strf_len = h.size;
            if (strf_len > sizeof(strf)) strf_len = sizeof(strf);
            if (!io_read_at(fd, h.hdr_off + 8, strf, strf_len)) strf_len = 0;
        }
        if (h.next <= pos) break;
        pos = h.next;
    }

    if (is_vids && info->vid_stream < 0) {
        /* 编码判定：strh.fccHandler 优先，其次 BITMAPINFOHEADER.biCompression */
        uint32_t comp = (strf_len >= 20) ? rd_u32(strf + 16) : 0;
        info->vid_stream = stream_no;
        info->vid_is_mjpeg = fcc_is_mjpeg(handler) || fcc_is_mjpeg(comp);
        if (fcc_is_mjpeg(handler)) fcc_text(handler, info->vid_tag, sizeof(info->vid_tag));
        else if (fcc_is_mjpeg(comp)) fcc_text(comp, info->vid_tag, sizeof(info->vid_tag));
        else if (handler) fcc_text(handler, info->vid_tag, sizeof(info->vid_tag));
        else if (comp) fcc_text(comp, info->vid_tag, sizeof(info->vid_tag));
        else snprintf(info->vid_tag, sizeof(info->vid_tag), "未知");
        if (info->period_us == 0 && scale > 0 && rate > 0) {
            info->period_us = (uint32_t)((uint64_t)1000000ULL * scale / rate);
        }
    } else if (is_auds && info->aud_stream < 0) {
        info->aud_stream = stream_no;
        info->aud_format = (strf_len >= 2) ? rd_u16(strf) : 0;
        info->aud_channels = (strf_len >= 4) ? rd_u16(strf + 2) : 0;
        info->aud_rate = (strf_len >= 8) ? rd_u32(strf + 4) : 0;
        info->aud_bits = (strf_len >= 16) ? rd_u16(strf + 14) : 0;
    }
}

static void avi_parse_hdrl(int fd, uint32_t start, uint32_t end, avi_info_t *info)
{
    uint32_t pos = start;
    int stream_no = 0;

    while (pos + 8 <= end) {
        avi_chunk_hdr_t h;
        if (!io_chunk_hdr(fd, pos, end, &h)) break;
        if (h.id == FCC_avih && h.size >= 40) {
            uint8_t b[40];
            if (io_read_at(fd, h.hdr_off + 8, b, sizeof(b))) {
                info->period_us = rd_u32(b);
                info->total_frames = rd_u32(b + 16);
                info->width = rd_u32(b + 32);
                info->height = rd_u32(b + 36);
            }
        } else if (h.id == FCC_LIST) {
            uint8_t t[4];
            if (io_read_at(fd, h.hdr_off + 8, t, sizeof(t)) && rd_u32(t) == FCC_strl) {
                avi_parse_strl(fd, h.hdr_off + 12, h.hdr_off + 8 + h.size, stream_no, info);
                stream_no++;
            }
        }
        if (h.next <= pos) break;
        pos = h.next;
    }
}

/* 解析 RIFF/AVI 顶层结构；返回 0 成功，-1 失败（err 里是中文原因） */
static int avi_parse(int fd, uint32_t fsize, avi_info_t *info,
                     uint32_t *movi_fourcc, uint32_t *movi_start, uint32_t *movi_end,
                     uint32_t *idx1_off, uint32_t *idx1_count,
                     char *err, size_t errlen)
{
    uint8_t hdr[12];
    memset(info, 0, sizeof(*info));
    info->vid_stream = -1;
    info->aud_stream = -1;

    if (fsize < 12 || !io_read_at(fd, 0, hdr, sizeof(hdr)) || rd_u32(hdr) != FCC_RIFF ||
        rd_u32(hdr + 8) != FCC_AVI) {
        snprintf(err, errlen, "AVI 播放错误：不是合法的 AVI（缺 RIFF/AVI 头）");
        return -1;
    }
    uint32_t riff_end = rd_u32(hdr + 4) + 8;
    uint32_t limit = (riff_end <= fsize) ? riff_end : fsize;
    if (limit < 12) limit = fsize;

    bool got_movi = false;
    *movi_fourcc = 0;
    *movi_start = 0;
    *movi_end = 0;
    *idx1_off = 0;
    *idx1_count = 0;

    uint32_t pos = 12;
    while (pos + 8 <= limit) {
        avi_chunk_hdr_t h;
        if (!io_chunk_hdr(fd, pos, limit, &h)) break;
        if (h.id == FCC_LIST) {
            uint8_t t[4];
            if (io_read_at(fd, h.hdr_off + 8, t, sizeof(t))) {
                uint32_t type = rd_u32(t);
                if (type == FCC_hdrl) {
                    avi_parse_hdrl(fd, h.hdr_off + 12, h.hdr_off + 8 + h.size, info);
                } else if (type == FCC_movi && !got_movi) {
                    got_movi = true;
                    *movi_fourcc = h.hdr_off + 8;   /* 'movi' 4CC 的位置（idx1 偏移基准） */
                    *movi_start = h.hdr_off + 12;   /* 第一个块头 */
                    uint32_t e = h.hdr_off + 8 + h.size;
                    *movi_end = (e > fsize) ? fsize : e;
                }
            }
        } else if (h.id == FCC_idx1) {
            *idx1_off = h.hdr_off + 8;
            *idx1_count = h.size / 16;
        }
        if (h.next <= pos) break;
        pos = h.next;
    }

    if (!got_movi) {
        snprintf(err, errlen, "AVI 播放错误：找不到 movi 数据块");
        return -1;
    }
    if (info->period_us == 0) info->period_us = 100000;   /* 缺帧率时按 10fps 兜底 */
    return 0;
}

/* ==================== 块索引 ==================== */
/* kind: 1 = 视频（JPEG），2 = 音频（PCM）；off 是块头（4CC）偏移，
   idx1 模式是相对 movi 4CC 的偏移，扫描模式是文件绝对偏移，由 base 统一。 */
typedef struct {
    uint32_t off;
    uint32_t size;
    uint8_t kind;
} avi_entry_t;

static uint8_t avi_chunk_kind(uint32_t id, const avi_info_t *info)
{
    /* 流号在块 id 的前两个 ASCII 数字里：'00dc' / '01wb' */
    int a = (int)(id & 0xFF) - '0';
    int b = (int)((id >> 8) & 0xFF) - '0';
    if (a < 0 || a > 9 || b < 0 || b > 9) return 0;
    int stream = a * 10 + b;
    int c = (int)((id >> 16) & 0xFF);
    int d = (int)((id >> 24) & 0xFF);

    if (stream == info->vid_stream && c == 'd' && (d == 'c' || d == 'b')) return 1;
    if (stream == info->aud_stream && c == 'w' && d == 'b') return 2;
    return 0;
}

/* 用 idx1 建索引：偏移相对 movi 4CC；部分封装写成相对 movi 数据区，
   这里读第一个块的 4CC 校验一下，自动挪 4 字节。 */
static int avi_build_index_idx1(int fd, const avi_info_t *info, uint32_t idx1_off,
                                uint32_t idx1_count, uint32_t movi_fourcc,
                                uint32_t movi_start, uint32_t movi_end, uint32_t fsize,
                                avi_entry_t **out_idx, uint32_t *out_n, uint32_t *out_base)
{
    if (idx1_count == 0 || idx1_count > AVI_MAX_ENTRIES) return -2;
    avi_entry_t *idx = (avi_entry_t *)heap_caps_malloc(
        (size_t)idx1_count * sizeof(avi_entry_t), MALLOC_CAP_SPIRAM | MALLOC_CAP_8BIT);
    if (!idx) return -1;

    enum { BATCH = 128 };
    uint8_t raw[BATCH * 16];
    uint32_t n = 0;
    uint32_t total_raw = idx1_count;

    for (uint32_t i = 0; i < total_raw; ) {
        uint32_t cnt = total_raw - i;
        if (cnt > BATCH) cnt = BATCH;
        if (!io_read_at(fd, idx1_off + i * 16, raw, (size_t)cnt * 16)) {
            free(idx);
            return -1;
        }
        for (uint32_t k = 0; k < cnt; k++) {
            const uint8_t *p = raw + k * 16;
            uint32_t id = rd_u32(p);
            uint32_t off = rd_u32(p + 8);
            uint32_t size = rd_u32(p + 12);
            uint8_t kind = avi_chunk_kind(id, info);
            if (kind == 0 || size == 0 || size > 1024 * 1024) continue;
            /* 偏移必须落在 movi 区内（基准可能有 4 字节差，宽松校验） */
            if (off > (movi_end - movi_start) + 8) continue;
            if ((uint64_t)movi_start + off + 8 + size > (uint64_t)fsize + 8) continue;
            idx[n].off = off;
            idx[n].size = size;
            idx[n].kind = kind;
            n++;
        }
        i += cnt;
    }

    if (n == 0) {
        free(idx);
        return -3;
    }

    /* 校验 idx1 偏移基准：movi 4CC 处 vs movi 数据区起点 */
    uint32_t base = 0;
    uint8_t hb[8];
    bool found = false;
    const uint32_t cand[2] = {movi_fourcc, movi_start};
    for (int c = 0; c < 2 && !found; c++) {
        if (!io_read_at(fd, cand[c] + idx[0].off, hb, sizeof(hb))) continue;
        if (avi_chunk_kind(rd_u32(hb), info) == idx[0].kind) {
            base = cand[c];
            found = true;
        }
    }
    if (!found) {
        ESP_LOGW(TAG, "idx1 偏移校验失败，按 movi 4CC 基准继续");
        base = movi_fourcc;
    }

    *out_idx = idx;
    *out_n = n;
    *out_base = base;
    return 0;
}

/* 没有 idx1：先扫一遍块头数出条目数，再分配、再填一遍（只读 8 字节块头） */
static int avi_build_index_scan(int fd, const avi_info_t *info,
                                uint32_t movi_start, uint32_t movi_end,
                                avi_entry_t **out_idx, uint32_t *out_n)
{
    uint32_t count = 0;
    for (int pass = 0; pass < 2; pass++) {
        avi_entry_t *idx = (pass == 1) ? *out_idx : NULL;
        uint32_t n = 0;
        uint32_t pos = movi_start;
        while (pos + 8 <= movi_end) {
            avi_chunk_hdr_t h;
            if (!io_chunk_hdr(fd, pos, movi_end, &h)) break;
            if (h.id == FCC_LIST) {
                /* 'LIST rec ' 分组：块在组内部，跳进组头继续扫 */
                pos += 12;
                continue;
            }
            uint8_t kind = avi_chunk_kind(h.id, info);
            if (kind && h.size > 0) {
                if (pass == 0) {
                    count++;
                    if (count > AVI_MAX_ENTRIES) return -2;
                } else if (n < count) {
                    idx[n].off = h.hdr_off;
                    idx[n].size = h.size;
                    idx[n].kind = kind;
                    n++;
                }
            }
            if (h.next <= pos) break;
            pos = h.next;
        }
        if (pass == 0) {
            if (count == 0) return -3;
            idx = (avi_entry_t *)heap_caps_malloc(
                (size_t)count * sizeof(avi_entry_t), MALLOC_CAP_SPIRAM | MALLOC_CAP_8BIT);
            if (!idx) return -1;
            *out_idx = idx;
            *out_n = count;
        }
    }
    return 0;
}

/* ==================== 播放器 ==================== */
typedef struct {
    int fd;
    uint32_t fsize;
    avi_info_t info;
    avi_entry_t *idx;
    uint32_t n;
    uint32_t base;      /* 索引偏移基准（扫描模式为 0） */
    uint32_t vi, ai;    /* 视频/音频索引游标 */
    int64_t pcm_fed;    /* 已写入 spk 流的 PCM 字节 */
    uint32_t vid_ord;   /* 下一个要上屏的视频帧序号（0 基） */
    uint32_t total_vid;
    bool audio_eof, video_eof;
} avi_player_t;

typedef struct {
    char path[AVI_PATH_MAX];
    uint32_t gen;
    bool stats;      /* 调试/验收用：每秒把统计回执发回服务端 */
} avi_ctx_t;

static volatile bool s_avi_running = false;
static volatile bool s_avi_stop = false;
static volatile uint32_t s_avi_gen = 0;

extern void lua_commands_stop(void);

static void avi_reply(const char *data)
{
    extern esp_err_t websocket_send_text(const char *text);

    if (!data) return;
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

static bool avi_path_ok(const char *p)
{
    return p && strncmp(p, "/sdcard/", 8) == 0 && strlen(p) < AVI_PATH_MAX;
}

/* ==================== CPU 空闲率观测（与 video_commands 同一套办法） ==================== */
static volatile uint32_t s_idle_ticks[2] = {0, 0};
static bool IRAM_ATTR avi_idle_hook_core0(void) { s_idle_ticks[0]++; return true; }
static bool IRAM_ATTR avi_idle_hook_core1(void) { s_idle_ticks[1]++; return true; }

static void avi_cpu_stats_init(void)
{
    static bool inited = false;
    if (inited) return;
    inited = true;
    if (esp_register_freertos_idle_hook_for_cpu(avi_idle_hook_core0, 0) != ESP_OK) {
        ESP_LOGW(TAG, "core0 空闲钩子注册失败，CPU 占用不统计");
    }
    if (esp_register_freertos_idle_hook_for_cpu(avi_idle_hook_core1, 1) != ESP_OK) {
        ESP_LOGW(TAG, "core1 空闲钩子注册失败，CPU 占用不统计");
    }
}

static int avi_cpu_idle_pct(int core, uint32_t prev_ticks, int64_t elapsed_ms)
{
    if (elapsed_ms <= 0) return 0;
    uint32_t now = s_idle_ticks[core & 1];
    int64_t d = (int64_t)(now - prev_ticks);
    int pct = (int)(d * 100 / elapsed_ms);
    if (pct > 100) pct = 100;
    if (pct < 0) pct = 0;
    return pct;
}

/* ==================== 视频时间轴（复用 video_commands 的音频主时钟平滑） ====================
   直接用「已喂 − 未播出」会因 spk_task 整块取数出现锯齿（66ms 一跳），
   30fps 片源会变成"停 66ms 连推两帧"。这里仍以音频位置为唯一真相，但用单调
   时钟自己走时间轴，只做漂移校正：超前 150ms 等音频、落后 80ms 追音频。 */
typedef struct {
    bool inited;
    int64_t vt_us;
    int64_t last_us;
} avi_clock_t;

static int avi_clock_ms(avi_clock_t *c, int played_ms)
{
    int64_t now = esp_timer_get_time();
    int64_t audio_us = (int64_t)played_ms * 1000;
    if (!c->inited) {
        c->inited = true;
        c->vt_us = audio_us;
        c->last_us = now;
        return played_ms;
    }
    int64_t dt = now - c->last_us;
    c->last_us = now;
    if (dt > 0) c->vt_us += dt;
    if (audio_us > c->vt_us + 80000) {
        c->vt_us = audio_us;
    } else if (audio_us < c->vt_us - 150000) {
        c->vt_us = audio_us;
    }
    return (int)(c->vt_us / 1000);
}

/* 取下一个指定类型的块（跳过另一种），返回 false 表示该类已取完 */
static bool avi_next_of(avi_player_t *p, uint32_t *cursor, uint8_t kind, avi_entry_t *out)
{
    while (*cursor < p->n) {
        avi_entry_t e = p->idx[(*cursor)++];
        if (e.kind == kind) {
            *out = e;
            return true;
        }
    }
    return false;
}

/* 把音频块按 512B 小块写进 spk 流（大块写会被 100ms 阻塞后丢弃剩余部分） */
static bool avi_write_audio(avi_player_t *p, const uint8_t *buf, uint32_t len)
{
    for (uint32_t off = 0; off < len;) {
        uint32_t piece = len - off;
        if (piece > AVI_AUDIO_WRITE_MAX) piece = AVI_AUDIO_WRITE_MAX;
        if (audio_video_write_pcm(buf + off, piece) != ESP_OK) return false;
        p->pcm_fed += (int64_t)piece;
        off += piece;
    }
    return true;
}

/* 补音频：保持约 ahead_ms 的"已送未播"余量（写入会阻塞，天然反压） */
static void avi_feed_audio(avi_player_t *p, int ahead_ms, uint8_t *buf, uint32_t cap)
{
    while (!p->audio_eof && audio_video_buffered_ms() < ahead_ms) {
        avi_entry_t e;
        if (!avi_next_of(p, &p->ai, 2, &e)) {
            p->audio_eof = true;
            return;
        }
        uint32_t off = 0;
        while (off < e.size) {
            uint32_t chunk = e.size - off;
            if (chunk > cap) chunk = cap;
            chunk &= ~1u;                       /* 16bit 样本对齐 */
            if (chunk == 0) break;
            if (!io_read_at(p->fd, p->base + e.off + 8 + off, buf, chunk)) {
                p->audio_eof = true;
                return;
            }
            if (!avi_write_audio(p, buf, chunk)) {
                p->audio_eof = true;
                return;
            }
            off += chunk;
        }
    }
}

/* 读一帧视频并上屏；返回 false 表示读/解码失败（已记日志，不致命） */
static bool avi_show_frame(avi_player_t *p, avi_entry_t *e, uint8_t *jpeg,
                           bool direct_ok, int *decode_us, int *wait_us)
{
    if (e->size > AVI_JPEG_MAX) {
        ESP_LOGW(TAG, "视频块过大（%u 字节），跳过", (unsigned)e->size);
        return false;
    }
    if (!io_read_at(p->fd, p->base + e->off + 8, jpeg, e->size)) {
        ESP_LOGW(TAG, "读视频块失败（off=%u size=%u）", (unsigned)e->off,
                 (unsigned)e->size);
        return false;
    }
    if (direct_ok) {
        return eeui_port_video_direct_frame(jpeg, e->size, decode_us, wait_us) == ESP_OK;
    }
    return eeui_port_video_frame(jpeg, e->size) == ESP_OK;
}

/* 播放主流程。返回时 out 里是给服务端/前端的回执文本。 */
static void avi_play_run(avi_ctx_t *ctx, char *out, size_t outlen)
{
    avi_player_t p;
    memset(&p, 0, sizeof(p));
    p.fd = -1;

    uint8_t *jpeg = NULL;
    uint8_t *abuf = NULL;
    bool audio_ok = false;
    bool direct_ok = false;
    bool display_ok = false;
    char err[160] = "";
    uint32_t shown = 0, dropped = 0, bad = 0;
    uint32_t movi_fourcc = 0, movi_start = 0, movi_end = 0;
    uint32_t idx1_off = 0, idx1_count = 0;

    out[0] = '\0';
    p.fd = open(ctx->path, O_RDONLY);
    if (p.fd < 0) {
        snprintf(out, outlen, "AVI 播放错误：打不开文件（%s）", ctx->path);
        goto cleanup;
    }
    off_t sz = lseek(p.fd, 0, SEEK_END);
    if (sz <= 0) {
        snprintf(out, outlen, "AVI 播放错误：文件为空或不可读");
        goto cleanup;
    }
    p.fsize = (uint32_t)sz;

    if (avi_parse(p.fd, p.fsize, &p.info, &movi_fourcc, &movi_start, &movi_end,
                  &idx1_off, &idx1_count, err, sizeof(err)) != 0) {
        snprintf(out, outlen, "%s", err);
        goto cleanup;
    }

    /* ---- 编码/参数校验：不支持就明确报中文错，绝不静默失败 ---- */
    if (p.info.vid_stream < 0) {
        snprintf(out, outlen, "AVI 编码不支持：需要 MJPEG + PCM（没有视频轨）");
        goto cleanup;
    }
    if (!p.info.vid_is_mjpeg) {
        snprintf(out, outlen, "AVI 编码不支持：需要 MJPEG + PCM（视频编码 %s）",
                 p.info.vid_tag);
        goto cleanup;
    }
    if (p.info.aud_stream < 0) {
        snprintf(out, outlen, "AVI 编码不支持：需要 MJPEG + PCM（没有音轨）");
        goto cleanup;
    }
    if (p.info.aud_format != 1 && p.info.aud_format != 0xFFFE) {
        char tag[16];
        if (p.info.aud_format == 0x55) snprintf(tag, sizeof(tag), "MP3");
        else if (p.info.aud_format == 0x2000) snprintf(tag, sizeof(tag), "AC3");
        else snprintf(tag, sizeof(tag), "0x%04X", p.info.aud_format);
        snprintf(out, outlen, "AVI 编码不支持：需要 MJPEG + PCM（音频编码 %s）", tag);
        goto cleanup;
    }
    if (p.info.aud_rate != SPK_SAMPLE_RATE || p.info.aud_channels != 1 ||
        p.info.aud_bits != 16) {
        snprintf(out, outlen,
                 "AVI 音频需 16kHz 单声道 16bit PCM（当前 %uHz/%uch/%ubit）",
                 (unsigned)p.info.aud_rate, (unsigned)p.info.aud_channels,
                 (unsigned)p.info.aud_bits);
        goto cleanup;
    }

    /* 分辨率不能超过视频画布：直推路径按整帧 draw_bitmap，超了会解码失败。
       画布默认等于屏幕；2.8 寸 240x320 板型开了视频旋屏，画布是 320x240 横向，
       320x240 的 AVI 正好铺满，240x320 的竖帧反而会被等比缩到中间。 */
    int scr_w = 0, scr_h = 0;
    eeui_port_video_canvas_size(&scr_w, &scr_h);
    if (scr_w <= 0 || scr_h <= 0) {
        snprintf(out, outlen, "AVI 播放错误：当前板型没有屏幕，无法播放");
        goto cleanup;
    }
    if (p.info.width > (uint32_t)scr_w || p.info.height > (uint32_t)scr_h) {
        snprintf(out, outlen, "AVI 分辨率 %ux%u 超过屏幕 %dx%d（请转成 %dx%d）",
                 (unsigned)p.info.width, (unsigned)p.info.height, scr_w, scr_h, scr_w, scr_h);
        goto cleanup;
    }

    /* ---- 建块索引：idx1 优先，没有就顺序扫 movi ---- */
    int iret;
    if (idx1_count > 0) {
        iret = avi_build_index_idx1(p.fd, &p.info, idx1_off, idx1_count, movi_fourcc,
                                    movi_start, movi_end, p.fsize, &p.idx, &p.n, &p.base);
        if (iret == -2) {
            snprintf(out, outlen, "AVI 播放错误：idx1 索引过大（%u 条，上限 %d）",
                     (unsigned)idx1_count, AVI_MAX_ENTRIES);
            goto cleanup;
        }
        if (iret == -1) {
            snprintf(out, outlen, "AVI 播放错误：索引内存不足");
            goto cleanup;
        }
        if (iret == -3) {
            snprintf(out, outlen, "AVI 播放错误：idx1 里没有可播放的块");
            goto cleanup;
        }
        ESP_LOGI(TAG, "idx1: %u 条（视频/音频匹配 %u 条），偏移基准 %u",
                 (unsigned)idx1_count, (unsigned)p.n, (unsigned)p.base);
    } else {
        iret = avi_build_index_scan(p.fd, &p.info, movi_start, movi_end, &p.idx, &p.n);
        if (iret == -2) {
            snprintf(out, outlen, "AVI 播放错误：块数超过上限 %d，请转成更短/更低帧率的片源",
                     AVI_MAX_ENTRIES);
            goto cleanup;
        }
        if (iret == -1) {
            snprintf(out, outlen, "AVI 播放错误：索引内存不足");
            goto cleanup;
        }
        if (iret == -3) {
            snprintf(out, outlen, "AVI 播放错误：movi 里没有 00dc/01wb 块");
            goto cleanup;
        }
        p.base = 0;   /* 扫描得到的是绝对偏移 */
        ESP_LOGI(TAG, "无 idx1，顺序扫描建立索引：%u 条", (unsigned)p.n);
    }
    for (uint32_t i = 0; i < p.n; i++) {
        if (p.idx[i].kind == 1) p.total_vid++;
    }
    if (p.total_vid == 0) {
        snprintf(out, outlen, "AVI 播放错误：没有视频块（00dc）");
        goto cleanup;
    }
    if (p.info.period_us < 1000 || p.info.period_us > 1000000) {
        ESP_LOGW(TAG, "帧间隔异常 %u us，按 100ms 处理", (unsigned)p.info.period_us);
        p.info.period_us = 100000;
    }

    /* ---- 缓冲 ---- */
    jpeg = (uint8_t *)heap_caps_malloc(AVI_JPEG_MAX, MALLOC_CAP_SPIRAM | MALLOC_CAP_8BIT);
    abuf = (uint8_t *)heap_caps_malloc(AVI_AUDIO_READ_MAX, MALLOC_CAP_SPIRAM | MALLOC_CAP_8BIT);
    if (!jpeg || !abuf) {
        snprintf(out, outlen, "AVI 播放错误：内存不足（JPEG/音频缓冲）");
        goto cleanup;
    }

    ESP_LOGI(TAG, "AVI: %ux%u %ufps %s + %uHz/%uch/%ubit PCM | 视频块 %u | 文件 %uKB",
             (unsigned)p.info.width, (unsigned)p.info.height,
             (unsigned)(1000000 / p.info.period_us), p.info.vid_tag,
             (unsigned)p.info.aud_rate, (unsigned)p.info.aud_channels,
             (unsigned)p.info.aud_bits, (unsigned)p.total_vid, (unsigned)(p.fsize / 1024));

    /* ---- 显示：优先直推（挂起 LVGL，结束整屏重画），失败回退 lv_image ---- */
    if (eeui_port_video_direct_begin() == ESP_OK) {
        direct_ok = true;
        display_ok = true;
    } else {
        ESP_LOGW(TAG, "直推模式不可用，回退 lv_image 路径");
        if (eeui_port_video_begin() == ESP_OK) display_ok = true;
    }
    if (!display_ok) {
        snprintf(out, outlen, "AVI 播放错误：显示初始化失败");
        goto cleanup;
    }

    if (audio_video_start() != ESP_OK) {
        audio_video_stop();
        snprintf(out, outlen, "AVI 播放错误：音频通道启动失败");
        goto cleanup;
    }
    audio_ok = true;

    uint32_t gen = ctx->gen;
    keys_set_game_mode(true);
    keys_flush_events();
    power_manager_notify_user_activity();
    avi_cpu_stats_init();

    avi_feed_audio(&p, AVI_PREBUFFER_MS, abuf, AVI_AUDIO_READ_MAX);
    ESP_LOGI(TAG, "起播: 预缓冲 %dms", audio_video_buffered_ms());

    const int bytes_per_ms = (SPK_SAMPLE_RATE / 1000) * (int)sizeof(int16_t);
    avi_clock_t clk = {};
    int64_t t_start_us = esp_timer_get_time();
    int64_t t_stat0 = t_start_us;
    int64_t last_activity = t_start_us / 1000;
    int64_t last_shown_us = t_start_us;
    int64_t last_shown_pts_ms = 0;
    int64_t t_video_done_us = 0;   /* 最后一帧上屏的时刻，统计视频段 fps 用 */
    int stat_frames = 0, stat_drop = 0;
    int64_t sum_dec_us = 0, sum_wait_us = 0;
    uint32_t stat_idle0 = s_idle_ticks[0], stat_idle1 = s_idle_ticks[1];
    uint32_t base_idle0 = stat_idle0, base_idle1 = stat_idle1;
    bool key_exit = false;

    while (!s_avi_stop && gen == s_avi_gen) {
        avi_feed_audio(&p, AVI_AUDIO_AHEAD_MS, abuf, AVI_AUDIO_READ_MAX);

        int stream_bytes = (int)audio_video_stream_bytes();
        int buffered_ms = audio_video_buffered_ms();
        int played_ms = (int)(p.pcm_fed / bytes_per_ms) - buffered_ms;
        /* 收尾：音频已全部送完且流缓冲空了，只剩 TX DMA 里最后 ~180ms。
           此时 played 会被 SPK_DMA_DEPTH_MS 卡住不再前进，片尾几帧（PTS 接近
           总时长）就永远"不到期"，只能等 4s 兜底规则收场——把时钟直接推到
           音频末尾，让最后几帧正常上屏后立刻结束。 */
        if (p.audio_eof && stream_bytes == 0) {
            int tail_ms = (int)(p.pcm_fed / bytes_per_ms);
            if (played_ms < tail_ms) played_ms = tail_ms;
        }
        if (played_ms < 0) played_ms = 0;
        int now_ms = avi_clock_ms(&clk, played_ms);

        /* 这一时刻应该显示到第几帧（0 基）；落后超过 1 帧的直接丢弃 */
        uint32_t due = (now_ms > 0)
                           ? (uint32_t)((int64_t)now_ms * 1000 / (int64_t)p.info.period_us)
                           : 0;
        while (!p.video_eof && p.vid_ord + 1 < due) {
            avi_entry_t e;
            if (!avi_next_of(&p, &p.vi, 1, &e)) {
                p.video_eof = true;
                break;
            }
            p.vid_ord++;
            dropped++;
            stat_drop++;
        }
        if (!p.video_eof && p.vid_ord <= due) {
            avi_entry_t e;
            if (!avi_next_of(&p, &p.vi, 1, &e)) {
                p.video_eof = true;
            } else {
                int du = 0, wu = 0;
                if (avi_show_frame(&p, &e, jpeg, direct_ok, &du, &wu)) {
                    shown++;
                    stat_frames++;
                    sum_dec_us += du;
                    sum_wait_us += wu;
                    last_shown_us = esp_timer_get_time();
                    last_shown_pts_ms = (int64_t)p.vid_ord * p.info.period_us / 1000;
                } else {
                    bad++;
                }
                p.vid_ord++;
            }
        }
        /* 帧号用完就算视频播完，别等下一次 avi_next_of 探空（音频时钟可能已停） */
        if (!p.video_eof && p.vid_ord >= p.total_vid) p.video_eof = true;
        if (p.video_eof && t_video_done_us == 0) t_video_done_us = esp_timer_get_time();

        char k = keys_poll_event();
        if (k == 'b' || k == 'l') {
            ESP_LOGI(TAG, "按键退出");
            key_exit = true;
            break;
        }

        int64_t now = esp_timer_get_time() / 1000;
        if (now - last_activity > 2000) {
            power_manager_notify_user_activity();
            last_activity = now;
        }

        /* 每秒一条统计：实收 fps / 丢帧 / 解码耗时 / 音画偏差 / CPU 空闲率 */
        int64_t stat_now = esp_timer_get_time();
        if (stat_now - t_stat0 >= 1000000) {
            int64_t dms = stat_now - t_stat0;
            int fps_x10 = dms > 0 ? (int)((int64_t)stat_frames * 10000000 / dms) : 0;
            int sync_ms = (int)(last_shown_pts_ms - now_ms);
            int idle0 = avi_cpu_idle_pct(0, stat_idle0, dms / 1000);
            int idle1 = avi_cpu_idle_pct(1, stat_idle1, dms / 1000);
            ESP_LOGI(TAG,
                     "AVI统计(%s): %d 帧/%dms = %d.%d fps | 丢 %d | 解码均 %dms"
                     " | DMA等待均 %dms | 音画偏差 %+dms | buffered %dms"
                     " | 空闲 core0 %d%% core1 %d%% | 内部堆 %uB PSRAM %uB",
                     direct_ok ? "直推" : "lv_image", stat_frames, (int)(dms / 1000),
                     fps_x10 / 10, fps_x10 % 10, stat_drop,
                     stat_frames ? (int)(sum_dec_us / 1000 / stat_frames) : 0,
                     stat_frames ? (int)(sum_wait_us / 1000 / stat_frames) : 0, sync_ms,
                     buffered_ms, idle0, idle1,
                     (unsigned)heap_caps_get_free_size(MALLOC_CAP_INTERNAL),
                     (unsigned)heap_caps_get_free_size(MALLOC_CAP_SPIRAM));
            /* 画面 OSD：本秒帧率/丢帧直接喂给直推路径（SD 路径只统计"丢"） */
            eeui_port_video_osd_feed(fps_x10, 0,
                                     (uint32_t)(stat_drop < 0 ? 0 : stat_drop));
            if (ctx->stats) {
                char line[220];
                snprintf(line, sizeof(line),
                         "video_play_avi=stat:t=%dms,fps=%d.%d,frames=%u/%u,played=%d,"
                         "fed=%d,buf=%d,avsync=%+dms,cpu0=%d%%,cpu1=%d%%",
                         (int)((stat_now - t_start_us) / 1000), fps_x10 / 10, fps_x10 % 10,
                         (unsigned)shown, (unsigned)p.total_vid, played_ms,
                         (int)(p.pcm_fed / bytes_per_ms), buffered_ms, sync_ms,
                         100 - idle0, 100 - idle1);
                avi_reply(line);
            }
            stat_idle0 = s_idle_ticks[0];
            stat_idle1 = s_idle_ticks[1];
            t_stat0 = stat_now;
            stat_frames = 0;
            stat_drop = 0;
            sum_dec_us = 0;
            sum_wait_us = 0;
        }

        if (p.video_eof && p.audio_eof && audio_video_stream_bytes() == 0) {
            vTaskDelay(pdMS_TO_TICKS(AVI_END_DRAIN_MS));
            break;
        }
        /* 兜底：音轨已完、画面却长时间没有新帧（片源音轨比画面短），不能死等 */
        if (p.audio_eof && esp_timer_get_time() - last_shown_us > AVI_AUDIO_END_GRACE_MS * 1000LL) {
            ESP_LOGW(TAG, "音轨已完且 %d 秒无新帧，收尾", AVI_AUDIO_END_GRACE_MS / 1000);
            break;
        }

        vTaskDelay(pdMS_TO_TICKS(AVI_TICK_MS));
    }

    {
        int64_t total_us = esp_timer_get_time() - t_start_us;
        /* 平均 fps 只按"视频段"算（最后一帧上屏为止），不把片尾音频 drain 算进去 */
        int64_t video_us = (t_video_done_us > t_start_us) ? (t_video_done_us - t_start_us)
                                                          : total_us;
        int fps_x10 = video_us > 0 ? (int)((int64_t)shown * 10000000 / video_us) : 0;
        int sync_ms = (int)(last_shown_pts_ms - (p.pcm_fed / bytes_per_ms -
                                                 audio_video_buffered_ms()));
        int idle0 = avi_cpu_idle_pct(0, base_idle0, total_us / 1000);
        int idle1 = avi_cpu_idle_pct(1, base_idle1, total_us / 1000);
        ESP_LOGI(TAG,
                 "AVI 播放结束: %u/%u 帧，丢 %u，坏帧 %u，视频段 %dms（本次循环 %dms），"
                 "平均 %d.%d fps，音画偏差 %+dms，CPU 占用 core0 %d%% core1 %d%%%s",
                 (unsigned)shown, (unsigned)p.total_vid, (unsigned)dropped, (unsigned)bad,
                 (int)(video_us / 1000), (int)(total_us / 1000), fps_x10 / 10,
                 fps_x10 % 10, sync_ms, 100 - idle0, 100 - idle1,
                 key_exit ? "（按键退出）" : "");
        snprintf(out, outlen,
                 "video_play_avi=done:frames=%u/%u,dropped=%u,fps=%d.%d,avsync=%+dms,"
                 "cpu0=%d%%,cpu1=%d%%%s",
                 (unsigned)shown, (unsigned)p.total_vid, (unsigned)dropped,
                 fps_x10 / 10, fps_x10 % 10, sync_ms, 100 - idle0, 100 - idle1,
                 key_exit ? ",exit=key" : "");
    }

cleanup:
    keys_set_game_mode(false);
    keys_flush_events();
    power_manager_notify_user_activity();
    if (audio_ok) audio_video_stop();
    if (display_ok && eeui_port_video_active()) eeui_port_video_end();
    if (p.idx) free(p.idx);
    if (jpeg) free(jpeg);
    if (abuf) free(abuf);
    if (p.fd >= 0) close(p.fd);
}

static void avi_task(void *arg)
{
    avi_ctx_t *ctx = (avi_ctx_t *)arg;
    char reply[256];
    s_avi_running = true;
    power_manager_notify_user_activity();

    ESP_LOGI(TAG, "开始播放 AVI: %s", ctx->path);
    /* 和 .vvp 播放一样：先退干净游戏/Lua，避免抢按键、抢屏幕 */
    game_mode_exit();
    lua_commands_stop();
    vTaskDelay(pdMS_TO_TICKS(120));

    avi_play_run(ctx, reply, sizeof(reply));
    if (reply[0]) {
        /* 报错也要落到串口日志：现场不看服务端回执时同样能定位"编码不支持" */
        if (strncmp(reply, "video_play_avi=done", 19) == 0) {
            ESP_LOGI(TAG, "%s", reply);
        } else {
            ESP_LOGE(TAG, "%s", reply);
        }
        avi_reply(reply);
    }

    free(ctx);
    s_avi_running = false;
    vTaskDelete(NULL);
}

/* ==================== 指令 ==================== */
static esp_err_t cmd_video_play_avi(cJSON *json)
{
    if (!sdcard_is_mounted()) {
        avi_reply("AVI 播放错误：SD 卡未挂载");
        return ESP_OK;
    }
    /* data 是字符串形式的 JSON（与 video_play 一致）；也兼容已经是对象的报文 */
    cJSON *req = json;
    cJSON *data = cJSON_GetObjectItem(json, "data");
    if (data && cJSON_IsString(data)) {
        req = cJSON_Parse(data->valuestring);
        if (!req) {
            avi_reply("AVI 播放错误：参数不是合法 JSON");
            return ESP_OK;
        }
    }
    const char *path = cJSON_GetStringValue(cJSON_GetObjectItem(req, "path"));
    if (!path) path = cJSON_GetStringValue(cJSON_GetObjectItem(req, "video"));
    cJSON *js = cJSON_GetObjectItem(req, "stats");
    bool want_stats = js && cJSON_IsTrue(js);
    bool ok = avi_path_ok(path);
    if (!ok) {
        ESP_LOGE(TAG, "参数不合法: path=%s", path ? path : "(null)");
        if (req != json) cJSON_Delete(req);
        avi_reply("AVI 播放错误：路径无效（需要 /sdcard/ 下的 .avi）");
        return ESP_OK;
    }

    /* 与 .vvp / 网络推流互斥：不允许同时占屏、占音频 */
    if (video_net_is_active()) {
        if (req != json) cJSON_Delete(req);
        avi_reply("AVI 播放错误：正在网络推流播放，先停掉再播");
        return ESP_OK;
    }
    if (eeui_port_video_active() && !s_avi_running) {
        if (req != json) cJSON_Delete(req);
        avi_reply("AVI 播放错误：已有视频在播放，先停掉再播");
        return ESP_OK;
    }

    if (s_avi_running) {
        s_avi_stop = true;
        for (int i = 0; i < 250 && s_avi_running; i++) {
            vTaskDelay(pdMS_TO_TICKS(20));
        }
    }
    s_avi_stop = false;
    s_avi_gen++;

    avi_ctx_t *ctx = (avi_ctx_t *)calloc(1, sizeof(*ctx));
    if (!ctx) {
        if (req != json) cJSON_Delete(req);
        avi_reply("AVI 播放错误：内存不足");
        return ESP_OK;
    }
    snprintf(ctx->path, sizeof(ctx->path), "%s", path);
    ctx->gen = s_avi_gen;
    ctx->stats = want_stats;
    if (req != json) cJSON_Delete(req);

    s_avi_running = true;   /* 先占位，避免连续两条指令并发起两个任务 */
    BaseType_t ret = xTaskCreatePinnedToCoreWithCaps(
        avi_task, "avi_task", 16384, ctx, 6, NULL, BOARD_TASK_CORE_1,
        BOARD_STACK_CAPS_AUDIO);
    if (ret != pdPASS) {
        s_avi_running = false;
        free(ctx);
        avi_reply("AVI 播放错误：创建播放任务失败");
        return ESP_OK;
    }
    avi_reply("video_play_avi=started");
    return ESP_OK;
}

void register_avi_commands(void)
{
    static command_entry_t entry = {
        .type = "instruct",
        .command_id = "video_play_avi",
        .handler = cmd_video_play_avi,
        .description = "播放 SD 卡上的 AVI（MJPEG 视频 + 16kHz PCM 音频）",
        .cap = CMD_CAP_TRUSTED,
        .data_kind = CMD_DATA_JSON,
        .resource = CMD_RES_DISPLAY,
    };
    command_registry_add(&entry);
}
