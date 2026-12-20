/**
 * video_commands.c - 本地带音轨视频播放（firmware 版）
 *
 * 设计目标：不经过 Lua、不经过网络、不拉起音乐全屏 UI。
 *   1. 从 SD 一次性读入 .vvp 帧包（JPEG base64 文本）和 .mp3.b64 音轨；
 *   2. 把 MP3 一次性解码成 PCM（16kHz/16bit/mono，与 ES8311 链路一致）；
 *   3. PCM 走 audio_video_* 直通 spk_task 写 I2S，以"已送入 - 未播出"作为
 *      音频主时钟；视频帧跟着这个时钟走：落后就跳帧，领先就保持上一帧；
 *   4. 显示复用 eeui_port_video_* 的持久 lv_image + 三缓冲，避免每帧建对象。
 *
 * 指令：
 *   video_play  data = {"video":"/sdcard/video/current.vvp",
 *                       "audio":"/sdcard/video/current.mp3.b64"}
 *   video_stop  data = 无
 * 回执：
 *   video_play=started / video_play=done:frames=N / video_play=error:...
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
#include "esp_heap_caps.h"
#include "esp_rom_crc.h"
#include "esp_wifi.h"
#include "esp_log.h"
#include "esp_timer.h"
#include "esp_freertos_hooks.h"
#include "freertos/FreeRTOS.h"
#include "freertos/idf_additions.h"
#include "freertos/task.h"
#include "mp3_decoder_wrapper.h"

#include <stdbool.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

static const char *TAG = "video";

#define VIDEO_PATH_MAX 192
#define VIDEO_JPEG_MAX (32 * 1024)
#define VIDEO_PCM_MAX  (6 * 1024 * 1024)
/* 每次写 1KB（=16ms 音频）。不能写 8KB：audio_video_write_pcm 在流缓冲满时
   最多阻塞 100ms 并丢掉剩下的数据，大片写会把视频循环整段卡住——实测 30fps
   片源因此只跑到 15fps，且音轨有断口。小片写把单次阻塞压到 ~30ms 以内。 */
#define VIDEO_FEED_CHUNK (1 * 1024)
#define VIDEO_SYNC_PERIOD_MS 10
#define VIDEO_PREBUFFER_MS 900
#define VIDEO_REFILL_MS 600
#define VIDEO_END_DRAIN_MS 320

typedef struct {
    char video_path[VIDEO_PATH_MAX];
    char audio_path[VIDEO_PATH_MAX];
    uint32_t gen;
    bool direct;      // true=绕开 LVGL 直推帧；false=老的 lv_image 路径（对照用）
    int bench;        // >0：脱离音频时钟，按最大速度重复推送 N 遍（量硬件上限）
    bool stream;      // true=强制按 SD 流式播放（小片源也能验这条路径）
} video_play_ctx_t;

static volatile bool s_video_running = false;
static volatile bool s_video_stop = false;
static volatile uint32_t s_video_gen = 0;

extern void lua_commands_stop(void);

// #region debug-point bypass-probe
/* 推流期旁路探测：每 2 秒对服务器 IP:端口做一次 1.5 秒超时的 TCP connect。
   静默发生时：
     - connect 成功 → 设备到服务器这条路是通的，问题在 WS 读侧（应用层）；
     - connect 超时 → 路已经断了（空口/AP/家宽/NAT），设备侧无需再改。
   跑在独立低优先级任务里，不碰播放主循环。 */
#include "lwip/sockets.h"
#include "lwip/netdb.h"
#include "sys/select.h"
#include "fcntl.h"

extern char g_ws_host[64];
extern int g_ws_port;

static volatile bool s_probe_stop = false;
/* 最近一次旁路探测结果（true = 不通）。视频静默判定拿它当第二重证据：
   只有"3 秒没帧 + 到服务器的 TCP 也连不上"才走快路拆 WiFi，避免服务端自己
   停流/换画质时被误判成空口假死。 */
static volatile bool s_probe_last_fail = false;

static void net_probe_task(void *arg)
{
    (void)arg;
    int ok = 0, fail = 0;
    while (!s_probe_stop) {
        vTaskDelay(pdMS_TO_TICKS(2000));
        if (s_probe_stop) break;
        if (g_ws_host[0] == '\0' || g_ws_port <= 0) continue;
        struct addrinfo hints = {0};
        hints.ai_family = AF_INET;
        hints.ai_socktype = SOCK_STREAM;
        struct addrinfo *res = NULL;
        if (getaddrinfo(g_ws_host, NULL, &hints, &res) != 0 || res == NULL) {
            ESP_LOGW(TAG, "旁路探测: 解析 %s 失败", g_ws_host);
            continue;
        }
        struct sockaddr_in sa = *(struct sockaddr_in *)res->ai_addr;
        sa.sin_port = htons((uint16_t)g_ws_port);
        freeaddrinfo(res);

        int fd = socket(AF_INET, SOCK_STREAM, IPPROTO_TCP);
        if (fd < 0) continue;
        int flags = fcntl(fd, F_GETFL, 0);
        fcntl(fd, F_SETFL, flags | O_NONBLOCK);
        int64_t t0 = esp_timer_get_time();
        int r = connect(fd, (struct sockaddr *)&sa, sizeof(sa));
        if (r != 0 && errno == EINPROGRESS) {
            fd_set wf;
            FD_ZERO(&wf);
            FD_SET(fd, &wf);
            struct timeval tv = { .tv_sec = 1, .tv_usec = 500000 };
            r = select(fd + 1, NULL, &wf, NULL, &tv);
            if (r > 0) {
                int err = 0;
                socklen_t el = sizeof(err);
                getsockopt(fd, SOL_SOCKET, SO_ERROR, &err, &el);
                r = (err == 0) ? 0 : -1;
            } else {
                r = -1;   // 超时
            }
        }
        int ms = (int)((esp_timer_get_time() - t0) / 1000);
        close(fd);
        if (r == 0) ok++; else fail++;
        s_probe_last_fail = (r != 0);
        ESP_LOGW(TAG, "旁路探测: %s %dms (ok %d / fail %d)",
                 r == 0 ? "通" : "不通", ms, ok, fail);
    }
    vTaskDelete(NULL);
}
// #endregion/* 静默断流时主动重建 WS（定义在 websocket.c） */
extern void websocket_force_reconnect(void);
extern bool websocket_is_connected(void);

static void video_reply(const char *data)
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

static bool path_ok(const char *p)
{
    return p && strncmp(p, "/sdcard/", 8) == 0 && strlen(p) < VIDEO_PATH_MAX;
}

/* ==================== CPU 空闲率观测 ====================
   项目没开 CONFIG_FREERTOS_GENERATE_RUN_TIME_STATS，量不了每任务占用；
   但每个核的 idle 任务每 tick 会走一次 idle hook，1 tick = 1ms，
   所以 "空闲 tick 数 / 经过毫秒数" 就是该核的空闲率，直播视频时能直接看出
   1080p 解码/推屏把哪个核吃满了。 */
static volatile uint32_t s_idle_ticks[2] = {0, 0};
static bool IRAM_ATTR idle_hook_core0(void) { s_idle_ticks[0]++; return true; }
static bool IRAM_ATTR idle_hook_core1(void) { s_idle_ticks[1]++; return true; }

static void cpu_idle_stats_init(void)
{
    static bool inited = false;
    if (inited) return;
    inited = true;
    esp_register_freertos_idle_hook_for_cpu(idle_hook_core0, 0);
    esp_register_freertos_idle_hook_for_cpu(idle_hook_core1, 1);
}

static int cpu_idle_pct(int core, uint32_t prev_ticks, int64_t elapsed_ms)
{
    if (elapsed_ms <= 0) return 0;
    uint32_t now = s_idle_ticks[core & 1];
    int64_t d = (int64_t)(now - prev_ticks);
    int pct = (int)(d * 100 / elapsed_ms);
    if (pct > 100) pct = 100;
    if (pct < 0) pct = 0;
    return pct;
}

/* ==================== 视频时间轴（音频主时钟 + 平滑） ====================
   原来直接用 played_ms 推帧：
       played_ms = 已喂 PCM − 未播出 PCM
   spk_task 是按 4608 字节（144ms）整块从流缓冲取的，所以"未播出"是锯齿状的，
   played_ms 会 66ms 一跳。6fps 片源看不出来，30fps 就变成"每 66ms 连推两帧、
   中间停 66ms"，实测只跑出 15fps（日志：target +30/s 但只入场 15 次、跳过 14 帧）。
   这里改成：用单调时钟自己走时间轴，只把音频位置当基准做漂移校正
   （超前 80ms / 落后 150ms 就拉回）。音频依旧是唯一真相，但帧的节奏平稳。 */
typedef struct {
    bool inited;
    int64_t vt_us;     // 平滑后的视频时间轴（µs）
    int64_t last_us;   // 上次调用时刻（µs）
} video_clock_t;

static int video_clock_ms(video_clock_t *c, int played_ms)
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
        c->vt_us = audio_us;          // 明显落后（比如音频卡了一下）：追上去
    } else if (audio_us < c->vt_us - 150000) {
        c->vt_us = audio_us;          // 明显超前：等音频
    }
    return (int)(c->vt_us / 1000);
}

/* 一次性读文件到 PSRAM，末尾补 '\0'（文本解析用）。
   cap 用调用方给的上限：整集片源的 .vvp 几十 MB，绝不能整包读进来。 */
static char *read_file_psram_cap(const char *path, size_t *out_len, long cap)
{
    FILE *f = fopen(path, "rb");
    if (!f) {
        ESP_LOGE(TAG, "打开失败: %s", path);
        return NULL;
    }
    if (fseek(f, 0, SEEK_END) != 0) {
        fclose(f);
        return NULL;
    }
    long sz = ftell(f);
    if (sz <= 0 || sz > cap) {
        ESP_LOGE(TAG, "文件大小异常: %s %ld (上限 %ld)", path, sz, cap);
        fclose(f);
        return NULL;
    }
    rewind(f);
    char *buf = (char *)heap_caps_malloc((size_t)sz + 1, MALLOC_CAP_SPIRAM | MALLOC_CAP_8BIT);
    if (!buf) {
        ESP_LOGE(TAG, "PSRAM 分配失败: %ld", sz);
        fclose(f);
        return NULL;
    }
    size_t got = fread(buf, 1, (size_t)sz, f);
    fclose(f);
    if (got != (size_t)sz) {
        ESP_LOGE(TAG, "读取不完整: %s %u/%ld", path, (unsigned)got, sz);
        free(buf);
        return NULL;
    }
    buf[sz] = '\0';
    *out_len = (size_t)sz;
    return buf;
}

static char *read_file_psram(const char *path, size_t *out_len)
{
    return read_file_psram_cap(path, out_len, (long)VIDEO_PCM_MAX);
}

static int b64_val(unsigned char c)
{
    if (c >= 'A' && c <= 'Z') return c - 'A';
    if (c >= 'a' && c <= 'z') return c - 'a' + 26;
    if (c >= '0' && c <= '9') return c - '0' + 52;
    if (c == '+') return 62;
    if (c == '/') return 63;
    return -1;
}

/* 标准 base64 解码，自动跳过空白；返回输出字节数，-1 表示缓冲不够。 */
static int b64_decode(const char *src, int len, uint8_t *dst, int cap)
{
    int out = 0;
    int val = 0;
    int bits = -8;
    for (int i = 0; i < len; i++) {
        unsigned char c = (unsigned char)src[i];
        if (c == '=') break;
        int v = b64_val(c);
        if (v < 0) continue;   /* 空白/换行 */
        val = (val << 6) | v;
        bits += 6;
        if (bits >= 0) {
            if (out >= cap) return -1;
            dst[out++] = (uint8_t)((val >> bits) & 0xFF);
            bits -= 8;
        }
    }
    return out;
}

/* 把整段 MP3 解码成 PCM。返回 PSRAM 缓冲（调用方 free），失败返回 NULL。 */
static uint8_t *decode_mp3_all(const uint8_t *mp3, int mp3_len, int *out_bytes)
{
    *out_bytes = 0;
    size_t cap = (size_t)mp3_len * 10 + 32768;
    if (cap > VIDEO_PCM_MAX) cap = VIDEO_PCM_MAX;
    uint8_t *pcm = (uint8_t *)heap_caps_malloc(cap, MALLOC_CAP_SPIRAM | MALLOC_CAP_8BIT);
    if (!pcm) {
        ESP_LOGE(TAG, "PCM 缓冲分配失败 (%u)", (unsigned)cap);
        return NULL;
    }

    mp3_decoder_handle_t dec = mp3_decoder_init();
    if (!dec) {
        ESP_LOGE(TAG, "MP3 解码器初始化失败");
        free(pcm);
        return NULL;
    }

    short frame[2304];
    uint8_t *ptr = (uint8_t *)mp3;
    int left = mp3_len;
    int out = 0;
    int frames = 0;

    while (left > 0) {
        int off = mp3_decoder_find_sync(ptr, left);
        if (off < 0) break;
        ptr += off;
        left -= off;
        if (left < 4) break;

        uint8_t *dec_ptr = ptr;
        int dec_left = left;
        int out_samps = 0;
        int ret = mp3_decoder_decode_frame(dec, &dec_ptr, &dec_left, frame, &out_samps);
        if (ret != 0 || out_samps <= 0) {
            /* 坏帧：跳一个字节重新找同步，避免死循环 */
            ptr++;
            left--;
            continue;
        }
        ptr = dec_ptr;
        left = dec_left;

        mp3_decoder_info_t info;
        mp3_decoder_get_info(dec, &info);
        if (frames == 0) {
            ESP_LOGI(TAG, "音轨: %dHz %dch %dkbps", info.sample_rate, info.channels,
                     info.bitrate / 1000);
            if (info.sample_rate != SPK_SAMPLE_RATE || info.channels < 1 || info.channels > 2) {
                ESP_LOGE(TAG, "音轨格式不支持：需要 %dHz 单声道/立体声", SPK_SAMPLE_RATE);
                break;
            }
        }
        frames++;

        if (info.channels == 1) {
            int bytes = out_samps * (int)sizeof(short);
            if (out + bytes > (int)cap) {
                ESP_LOGW(TAG, "PCM 缓冲写满，截断");
                break;
            }
            memcpy(pcm + out, frame, (size_t)bytes);
            out += bytes;
        } else {
            int pairs = out_samps / 2;
            for (int i = 0; i < pairs; i++) {
                if (out + (int)sizeof(short) > (int)cap) break;
                int32_t l = frame[i * 2];
                int32_t r = frame[i * 2 + 1];
                int16_t m = (int16_t)((l + r) >> 1);
                memcpy(pcm + out, &m, sizeof(m));
                out += (int)sizeof(m);
            }
        }
    }

    mp3_decoder_free(dec);
    if (out <= 0) {
        free(pcm);
        return NULL;
    }
    *out_bytes = out;
    ESP_LOGI(TAG, "音轨解码完成: %d bytes / %dms / %d 帧",
             out, (int)((int64_t)out * 1000 / (SPK_SAMPLE_RATE * 2)), frames);
    return pcm;
}

/* 在内存文本里取下一行（就地写 '\0'），返回 NULL 表示结束。 */
static char *next_line(char **cursor, char *end)
{
    char *p = *cursor;
    if (p >= end) return NULL;
    char *nl = (char *)memchr(p, '\n', (size_t)(end - p));
    if (nl) {
        *nl = '\0';
        *cursor = nl + 1;
    } else {
        *cursor = end;
    }
    size_t n = strlen(p);
    if (n > 0 && p[n - 1] == '\r') p[n - 1] = '\0';
    return p;
}

static int parse_kv_int(const char *line, const char *key, int def)
{
    if (!line || strncmp(line, key, strlen(key)) != 0) return def;
    const char *eq = strchr(line, '=');
    return eq ? atoi(eq + 1) : def;
}

// ==================== SD 流式播放（整集长片） ====================
/* 老的整包路径把 .vvp 全文和整条 PCM 都塞进 PSRAM，上限 6MB / 6MB：
   10 分钟 15fps 的片子光帧包就 ~56MB、PCM 38MB，根本放不下。
   流式路径改为：
     - 帧：.vvp 按行顺序读（一行一帧），跳帧就是多读几行，RAM 只占一帧；
     - 音频：mp3.b64 整段读进 PSRAM（32kbps≈3MB/10min）后**边放边解**，
       每次只解出 600ms 左右的 PCM 喂给 spk_task，不再预解整条；
     - 主时钟与整包路径完全一致：played = 已喂 PCM 毫秒 − 未播出毫秒。
   这样任意长度的片源都能播（SD 有多大就能放多久），代价是播放期间要持续读卡。 */
#define STREAM_LINE_MAX (40 * 1024)          // 单帧 base64 行上限（240x240 q6 实测 ~6KB）
#define STREAM_AUDIO_TEXT_MAX (24L * 1024 * 1024)  // mp3.b64 文本上限（≈18MB MP3 ≈ 75 分钟）

typedef struct {
    FILE *vf;
    char *line;                // PSRAM 行缓冲（一帧 base64）
    uint8_t *mp3;              // 整条 MP3 字节
    int mp3_len;
    int mp3_pos;               // 已解到哪个字节
    mp3_decoder_handle_t dec;
    int channels;
    int64_t pcm_fed;           // 已写入 spk 流的 PCM 字节
    int64_t pcm_decoded;       // 已解出的 PCM 字节
    uint8_t *scratch;          // 立体声→单声道转换缓冲
} stream_ctx_t;

/* 从文件读一行到 buf（去掉行尾 \n\r）。超长行（>cap）被整行丢弃并返回 -1。 */
static int stream_read_line(FILE *f, char *buf, int cap)
{
    if (!fgets(buf, cap, f)) return -1;
    int n = (int)strlen(buf);
    if (n == cap - 1 && buf[n - 1] != '\n') {
        int c;
        while ((c = fgetc(f)) != EOF && c != '\n') { }
        return -1;
    }
    while (n > 0 && (buf[n - 1] == '\n' || buf[n - 1] == '\r')) buf[--n] = '\0';
    return n;
}

/* 按需解出 PCM 喂给 spk 流，直到"已喂 - 已播"接近 ahead_ms。 */
static void stream_audio_feed(stream_ctx_t *st, int ahead_ms)
{
    const int bytes_per_ms = (SPK_SAMPLE_RATE / 1000) * (int)sizeof(int16_t);
    short frame[2304];
    int guard = 0;
    while (guard++ < 400) {
        if (st->mp3_pos >= st->mp3_len) return;           // 音轨已喂完
        int played_ms = (int)(st->pcm_fed / bytes_per_ms) - audio_video_buffered_ms();
        int ahead = (int)(st->pcm_fed / bytes_per_ms) - played_ms;
        if (ahead >= ahead_ms) return;

        int off = mp3_decoder_find_sync(st->mp3 + st->mp3_pos, st->mp3_len - st->mp3_pos);
        if (off < 0) { st->mp3_pos = st->mp3_len; return; }
        st->mp3_pos += off;

        uint8_t *ptr = st->mp3 + st->mp3_pos;
        int left = st->mp3_len - st->mp3_pos;
        /* 整条 MP3 已在内存里，没有"等下次再补数据"这回事。尾部不足一帧时也要
           继续尝试：解不出来就按坏帧一个字节一个字节往前挪，直到文件尾。
           否则会白扔音轨结尾（实测 8KB 的小测试片丢了 ~600ms，画面跟着
           音频时钟一起冻住不走了）。 */
        int out_samps = 0;
        if (mp3_decoder_decode_frame(st->dec, &ptr, &left, frame, &out_samps) != 0 ||
            out_samps <= 0) {
            st->mp3_pos++;                                // 坏帧：挪一个字节重新找同步
            continue;
        }
        st->mp3_pos = (int)(ptr - st->mp3);
        if (st->mp3_pos >= st->mp3_len) return;

        /* 注意：一帧 PCM 一旦解出来就必须整帧写完——中途"够了就 return"会把
           这帧剩下的样本丢掉（mp3_pos 已经越过这个 MP3 帧，补不回来），
           实测 2 秒的片子会丢 ~700ms 音轨，时钟也随之少算，画面卡住不再前进。 */
        if (st->channels <= 1) {
            size_t bytes = (size_t)out_samps * sizeof(short);
            for (size_t off = 0; off < bytes; ) {
                size_t chunk = bytes - off;
                if (chunk > 512) chunk = 512;   // 512B=16ms：小块写才不会被丢
                if (audio_video_write_pcm((const uint8_t *)frame + off, chunk) != ESP_OK) return;
                off += chunk;
                st->pcm_fed += (int64_t)chunk;
                st->pcm_decoded += (int64_t)chunk;
            }
        } else {
            int pairs = out_samps / 2;
            int out = 0;
            for (int i = 0; i < pairs; i++) {
                int32_t l = frame[i * 2];
                int32_t r = frame[i * 2 + 1];
                int16_t m = (int16_t)((l + r) >> 1);
                memcpy(st->scratch + out, &m, sizeof(m));
                out += (int)sizeof(m);
            }
            for (int off = 0; off < out; ) {
                int chunk = out - off;
                if (chunk > 512) chunk = 512;
                if (audio_video_write_pcm(st->scratch + off, (size_t)chunk) != ESP_OK) return;
                off += chunk;
                st->pcm_fed += chunk;
                st->pcm_decoded += chunk;
            }
        }
    }
}

/* 流式播放主流程。返回后由调用方统一回执/清理。err 存错误描述。 */
static void video_stream_run(video_play_ctx_t *ctx, char *err, size_t errlen, int *shown_out)
{
    stream_ctx_t st = {};
    uint8_t *jpeg = NULL;
    char *ab64 = NULL;
    size_t alen = 0;
    bool audio_ok = false;
    bool direct_ok = false;
    int fps = 0, count = 0, frame_no = 1, shown = 0;
    esp_err_t ret;

    if (ctx->direct) {
        ret = eeui_port_video_direct_begin();
        if (ret == ESP_OK) {
            direct_ok = true;
        } else {
            ESP_LOGW(TAG, "流式: 直推模式不可用 (%d)，回退 LVGL 路径", (int)ret);
        }
    }
    if (!direct_ok) {
        ret = eeui_port_video_begin();
        if (ret != ESP_OK) {
            snprintf(err, errlen, "video_play=error:display %d", ret);
            return;
        }
    }

    // 音轨：整段文本读进 PSRAM，再转成 MP3 字节（不预解 PCM）
    ab64 = read_file_psram_cap(ctx->audio_path, &alen, STREAM_AUDIO_TEXT_MAX);
    if (!ab64) {
        snprintf(err, errlen, "video_play=error:no audio");
        goto done;
    }
    {
        int cap = (int)(alen / 4 * 3 + 4);
        st.mp3 = (uint8_t *)heap_caps_malloc((size_t)cap, MALLOC_CAP_SPIRAM | MALLOC_CAP_8BIT);
        st.scratch = (uint8_t *)heap_caps_malloc(4608, MALLOC_CAP_SPIRAM | MALLOC_CAP_8BIT);
        if (!st.mp3 || !st.scratch) {
            snprintf(err, errlen, "video_play=error:no mem");
            goto done;
        }
        st.mp3_len = b64_decode(ab64, (int)alen, st.mp3, cap);
        free(ab64);
        ab64 = NULL;
        if (st.mp3_len <= 0) {
            snprintf(err, errlen, "video_play=error:bad audio b64");
            goto done;
        }
    }
    st.dec = mp3_decoder_init();
    if (!st.dec) {
        snprintf(err, errlen, "video_play=error:audio dec");
        goto done;
    }
    {
        mp3_decoder_info_t info = {};
        if (st.mp3_len > 4) {
            uint8_t *p = st.mp3;
            int left = st.mp3_len;
            int o = 0;
            short tmp[2304];
            int off = mp3_decoder_find_sync(p, left);
            if (off >= 0) {
                p += off; left -= off;
                if (mp3_decoder_decode_frame(st.dec, &p, &left, tmp, &o) == 0 && o > 0) {
                    mp3_decoder_get_info(st.dec, &info);
                }
            }
        }
        st.channels = info.channels > 0 ? info.channels : 1;
        ESP_LOGI(TAG, "流式音轨: %dHz %dch %dkbps / %dKB mp3",
                 info.sample_rate, info.channels, info.bitrate / 1000, st.mp3_len / 1024);
        if (info.sample_rate != SPK_SAMPLE_RATE) {
            ESP_LOGW(TAG, "流式音轨采样率 %d != %d，声音可能异常", info.sample_rate,
                     SPK_SAMPLE_RATE);
        }
    }

    // 帧包：顺序读头 + 逐行取帧
    st.vf = fopen(ctx->video_path, "rb");
    if (!st.vf) {
        snprintf(err, errlen, "video_play=error:no video");
        goto done;
    }
    st.line = (char *)heap_caps_malloc(STREAM_LINE_MAX, MALLOC_CAP_SPIRAM | MALLOC_CAP_8BIT);
    jpeg = (uint8_t *)heap_caps_malloc(VIDEO_JPEG_MAX, MALLOC_CAP_SPIRAM | MALLOC_CAP_8BIT);
    if (!st.line || !jpeg) {
        snprintf(err, errlen, "video_play=error:no mem");
        goto done;
    }
    if (stream_read_line(st.vf, st.line, STREAM_LINE_MAX) < 0 || strcmp(st.line, "VV01") != 0) {
        snprintf(err, errlen, "video_play=error:bad bundle");
        goto done;
    }
    if (stream_read_line(st.vf, st.line, STREAM_LINE_MAX) < 0) {
        snprintf(err, errlen, "video_play=error:bad header");
        goto done;
    }
    fps = parse_kv_int(st.line, "fps=", 0);
    if (stream_read_line(st.vf, st.line, STREAM_LINE_MAX) < 0) {
        snprintf(err, errlen, "video_play=error:bad header");
        goto done;
    }
    count = parse_kv_int(st.line, "count=", 0);
    if (fps < 1 || fps > 60 || count < 1) {
        snprintf(err, errlen, "video_play=error:bad header");
        goto done;
    }
    (void)stream_read_line(st.vf, st.line, STREAM_LINE_MAX);   // say= 行

    if (audio_video_start() != ESP_OK) {
        audio_video_stop();
        snprintf(err, errlen, "video_play=error:audio");
        goto done;
    }
    audio_ok = true;
    keys_set_game_mode(true);
    keys_flush_events();
    power_manager_notify_user_activity();

    stream_audio_feed(&st, VIDEO_PREBUFFER_MS);
    ESP_LOGI(TAG, "流式起播: fps=%d count=%d mp3=%dKB 帧包=%s",
             fps, count, st.mp3_len / 1024, ctx->video_path);

    const int bytes_per_ms = (SPK_SAMPLE_RATE / 1000) * (int)sizeof(int16_t);
    int64_t last_activity = esp_timer_get_time() / 1000;
    int64_t sum_dec = 0, sum_wait = 0;
    int stat_frames = 0;
    int64_t stat_t0 = esp_timer_get_time();
    uint32_t stat_idle0 = s_idle_ticks[0], stat_idle1 = s_idle_ticks[1];
    int64_t start_us = stat_t0;
    int64_t last_shown_us = stat_t0;
    video_clock_t clk = {};

    while (!s_video_stop && ctx->gen == s_video_gen) {
        stream_audio_feed(&st, VIDEO_REFILL_MS);

        int buffered_ms = audio_video_buffered_ms();
        int fed_ms = (int)(st.pcm_fed / bytes_per_ms);
        int played_ms = fed_ms - buffered_ms;
        if (played_ms < 0) played_ms = 0;
        int clk_ms = video_clock_ms(&clk, played_ms);   // #region debug-point sd-clock
        int target = (int)((int64_t)clk_ms * fps / 1000) + 1;
        if (target > count) target = count;

        if (target >= frame_no) {
            while (frame_no < target) {
                if (stream_read_line(st.vf, st.line, STREAM_LINE_MAX) < 0) {
                    frame_no = count + 1;
                    break;
                }
                frame_no++;
            }
            if (frame_no <= count) {
                if (stream_read_line(st.vf, st.line, STREAM_LINE_MAX) < 0) break;
                const char *b = strchr(st.line, ',');
                b = b ? b + 1 : st.line;
                int jlen = b64_decode(b, (int)strlen(b), jpeg, VIDEO_JPEG_MAX);
                int du = 0, wu = 0;
                bool ok = false;
                if (jlen > 0) {
                    if (direct_ok) {
                        ok = (eeui_port_video_direct_frame(jpeg, (size_t)jlen, &du, &wu) == ESP_OK);
                    } else {
                        ok = (eeui_port_video_frame(jpeg, (size_t)jlen) == ESP_OK);
                    }
                }
                if (ok) {
                    shown++;
                    sum_dec += du;
                    sum_wait += wu;
                    stat_frames++;
                    last_shown_us = esp_timer_get_time();
                }
                frame_no++;
            }
        }

        char k = keys_poll_event();
        if (k == 'b' || k == 'l') {
            ESP_LOGI(TAG, "按键退出");
            break;
        }
        int64_t now = esp_timer_get_time() / 1000;
        if (now - last_activity > 2000) {
            power_manager_notify_user_activity();
            last_activity = now;
        }

        int64_t stat_now = esp_timer_get_time();
        if (stat_now - stat_t0 >= 1000000) {
            int64_t dms = stat_now - stat_t0;
            int fps_x10 = dms > 0 ? (int)((int64_t)stat_frames * 10000000 / dms) : 0;
            ESP_LOGI(TAG, "流式统计(%s): %d 帧/%dms = %d.%d fps | 解码均 %dms | DMA等待均 %dms"
                          " | 空闲 core0 %d%% core1 %d%% | buffered %dms | 内部堆 %uB"
                          // #region debug-point sd-clock
                          " | fed %dms played %dms clk %dms target %d 帧号 %d 丢KB %u"
                          // #endregion
                          ,
                     direct_ok ? "直推" : "lv_image", stat_frames, (int)(dms / 1000),
                     fps_x10 / 10, fps_x10 % 10,
                     stat_frames ? (int)(sum_dec / 1000 / stat_frames) : 0,
                     stat_frames ? (int)(sum_wait / 1000 / stat_frames) : 0,
                     cpu_idle_pct(0, stat_idle0, dms / 1000),
                     cpu_idle_pct(1, stat_idle1, dms / 1000),
                     buffered_ms, (unsigned)heap_caps_get_free_size(MALLOC_CAP_INTERNAL),
                     // #region debug-point sd-clock
                     (int)(st.pcm_fed / bytes_per_ms), played_ms, clk_ms, target,
                     frame_no, (unsigned)(audio_video_pcm_drop_bytes() / 1024));
                     // #endregion
            stat_idle0 = s_idle_ticks[0];
            stat_idle1 = s_idle_ticks[1];
            stat_t0 = stat_now;
            stat_frames = 0;
            sum_dec = 0;
            sum_wait = 0;
        }

        bool audio_done = (st.mp3_pos >= st.mp3_len);
        if (audio_done) {
            if (frame_no > count) {
                vTaskDelay(pdMS_TO_TICKS(VIDEO_END_DRAIN_MS));
                break;
            }
            /* 兜底：音轨已经解完、画面却 4 秒没有新帧（音轨比画面短），
               不能死等，否则设备会一直卡在视频模式里。 */
            if (esp_timer_get_time() - last_shown_us > 4000000) {
                ESP_LOGW(TAG, "流式: 音轨已完且 4 秒无新帧，收尾");
                break;
            }
        }
        vTaskDelay(pdMS_TO_TICKS(VIDEO_SYNC_PERIOD_MS));
    }

    {
        int64_t total_ms = (esp_timer_get_time() - start_us) / 1000;
        ESP_LOGI(TAG, "流式播放结束: frames=%d/%d 用时 %dms 平均 %d.%d fps", shown, count,
                 (int)total_ms,
                 total_ms > 0 ? (int)((int64_t)shown * 10000 / total_ms) / 10 : 0,
                 total_ms > 0 ? (int)((int64_t)shown * 10000 / total_ms) % 10 : 0);
        snprintf(err, errlen, "video_play=done:frames=%d/%d", shown, count);
    }

done:
    if (audio_ok) audio_video_stop();
    if (st.vf) fclose(st.vf);
    if (st.dec) mp3_decoder_free(st.dec);
    if (ab64) free(ab64);
    if (st.mp3) free(st.mp3);
    if (st.scratch) free(st.scratch);
    if (st.line) free(st.line);
    if (jpeg) free(jpeg);
    if (eeui_port_video_active()) eeui_port_video_end();
    if (shown_out) *shown_out = shown;
}

static void video_task(void *arg)
{
    video_play_ctx_t *ctx = (video_play_ctx_t *)arg;
    char *vtext = NULL, *ab64 = NULL;
    uint8_t *mp3 = NULL, *pcm = NULL, *jpeg = NULL;
    size_t vlen = 0, alen = 0;
    int mp3_len = 0, pcm_bytes = 0;
    int fps = 0, count = 0, shown = 0;
    bool audio_ok = false;
    char err[96] = "";

    s_video_running = true;
    power_manager_notify_user_activity();
    cpu_idle_stats_init();
    ESP_LOGI(TAG, "开始播放: video=%s audio=%s", ctx->video_path, ctx->audio_path);
    // 游戏/Lua 先退干净，避免它继续建对象、抢按键
    game_mode_exit();
    lua_commands_stop();
    vTaskDelay(pdMS_TO_TICKS(120));

    /* 整集片源（.vvp 几十 MB）不可能整包读进 PSRAM：超过上限或显式要求时，
       改走 SD 流式播放（逐行读帧 + 增量解音轨）。 */
    if (ctx->bench <= 0) {
        long vsize = 0;
        FILE *tf = fopen(ctx->video_path, "rb");
        if (tf) {
            if (fseek(tf, 0, SEEK_END) == 0) vsize = ftell(tf);
            fclose(tf);
        }
        if (ctx->stream || vsize > (long)VIDEO_PCM_MAX) {
            ESP_LOGI(TAG, "走 SD 流式播放：帧包 %ld KB（整包上限 %d KB）", vsize / 1024,
                     VIDEO_PCM_MAX / 1024);
            video_stream_run(ctx, err, sizeof(err), &shown);
            keys_set_game_mode(false);
            keys_flush_events();
            power_manager_notify_user_activity();
            goto cleanup;
        }
    }

    vtext = read_file_psram(ctx->video_path, &vlen);
    if (!vtext) {
        snprintf(err, sizeof(err), "video_play=error:no video");
        goto cleanup;
    }
    // bench 模式不播声音（只量画面链路），省掉音轨读取/解码
    if (ctx->bench <= 0) {
    ab64 = read_file_psram(ctx->audio_path, &alen);
    if (!ab64) {
        snprintf(err, sizeof(err), "video_play=error:no audio");
        goto cleanup;
    }

    // 音频 base64 -> MP3 -> PCM
    int mp3_cap = (int)(alen / 4 * 3 + 4);
    mp3 = (uint8_t *)heap_caps_malloc((size_t)mp3_cap, MALLOC_CAP_SPIRAM | MALLOC_CAP_8BIT);
    if (!mp3) {
        snprintf(err, sizeof(err), "video_play=error:no mem");
        goto cleanup;
    }
    mp3_len = b64_decode(ab64, (int)alen, mp3, mp3_cap);
    free(ab64);
    ab64 = NULL;
    if (mp3_len <= 0) {
        snprintf(err, sizeof(err), "video_play=error:bad audio b64");
        goto cleanup;
    }
    pcm = decode_mp3_all(mp3, mp3_len, &pcm_bytes);
    free(mp3);
    mp3 = NULL;
    if (!pcm || pcm_bytes <= 0) {
        snprintf(err, sizeof(err), "video_play=error:decode audio");
        goto cleanup;
    }
    }

    // 解析帧包头：VV01 / fps=N / count=N / say=...（可选）
    char *cursor = vtext;
    char *end = vtext + vlen;
    char *line = next_line(&cursor, end);
    if (!line || strcmp(line, "VV01") != 0) {
        snprintf(err, sizeof(err), "video_play=error:bad bundle");
        goto cleanup;
    }
    fps = parse_kv_int(next_line(&cursor, end), "fps=", 0);
    count = parse_kv_int(next_line(&cursor, end), "count=", 0);
    if (fps < 1 || fps > 60 || count < 1) {
        snprintf(err, sizeof(err), "video_play=error:bad header");
        goto cleanup;
    }
    // 第 4 行是服务端固定写入的 say= 旁白占位行（固件有自己的音轨，忽略）。
    // 注意：不要把非 say 行回退成第一帧——上一行末尾的 '\n' 已被就地改成
    // '\0'，回退会让下一次取行把两帧粘在一起。旧格式包会丢第一帧，可接受。
    (void)next_line(&cursor, end);

    jpeg = (uint8_t *)heap_caps_malloc(VIDEO_JPEG_MAX, MALLOC_CAP_SPIRAM | MALLOC_CAP_8BIT);
    if (!jpeg) {
        snprintf(err, sizeof(err), "video_play=error:no mem");
        goto cleanup;
    }

    // 显示层 + 音频 PCM 通道
    bool direct_ok = false;
    esp_err_t ret = ESP_ERR_INVALID_STATE;
    if (ctx->direct) {
        ret = eeui_port_video_direct_begin();
        if (ret == ESP_OK) {
            direct_ok = true;
        } else {
            ESP_LOGW(TAG, "直推模式不可用 (%d)，回退 LVGL lv_image 路径", (int)ret);
        }
    }
    if (!direct_ok) {
        ret = eeui_port_video_begin();
        if (ret != ESP_OK) {
            snprintf(err, sizeof(err), "video_play=error:display %d", ret);
            goto cleanup;
        }
    }
    if (ctx->bench > 0) {
        /* 基准测试：脱离音频主时钟，按最大速度把整段帧反复推送 N 遍，
           用来量"b64 解码 + JPEG 解码 + 推屏"这条链路的硬件上限。
           正式播放仍以音频为唯一主时钟（见下面的 played_ms 逻辑）。 */
        char **ptrs = (char **)heap_caps_malloc((size_t)count * sizeof(char *),
                                                MALLOC_CAP_SPIRAM | MALLOC_CAP_8BIT);
        int nframe = 0;
        if (ptrs) {
            char *c = cursor;
            char *ln;
            while (nframe < count && (ln = next_line(&c, end)) != NULL) {
                const char *b = strchr(ln, ',');
                ptrs[nframe++] = (char *)(b ? b + 1 : ln);
            }
        }
        if (nframe <= 0) {
            free(ptrs);
            snprintf(err, sizeof(err), "video_play=error:bench parse");
            goto cleanup;
        }

        int total = 0;
        int64_t sum_dec_us = 0, sum_wait_us = 0;
        uint32_t idle0_0 = s_idle_ticks[0], idle1_0 = s_idle_ticks[1];
        int64_t bt0 = esp_timer_get_time();
        for (int p = 0; p < ctx->bench && !s_video_stop && ctx->gen == s_video_gen; p++) {
            for (int i = 0; i < nframe; i++) {
                int jlen = b64_decode(ptrs[i], (int)strlen(ptrs[i]), jpeg, VIDEO_JPEG_MAX);
                if (jlen > 0) {
                    int du = 0, wu = 0;
                    bool ok;
                    if (direct_ok) {
                        ok = (eeui_port_video_direct_frame(jpeg, (size_t)jlen, &du, &wu) == ESP_OK);
                    } else {
                        ok = (eeui_port_video_frame(jpeg, (size_t)jlen) == ESP_OK);
                    }
                    if (ok) {
                        total++;
                        shown++;
                        sum_dec_us += du;
                        sum_wait_us += wu;
                    }
                }
                if ((total & 0x0F) == 0) {
                    char k = keys_poll_event();
                    if (k == 'b' || k == 'l') s_video_stop = true;
                }
                if (s_video_stop || ctx->gen != s_video_gen) break;
            }
        }
        int64_t bdt = esp_timer_get_time() - bt0;
        int fps_x10 = (bdt > 0 && total > 0) ? (int)((int64_t)total * 10000000 / bdt) : 0;
        ESP_LOGI(TAG, "bench(%s): %d 帧 / %d 遍 / %dms = %d.%d fps | 解码均 %dms | DMA等待均 %dms"
                      " | 空闲率 core0 %d%% core1 %d%% | 内部堆 %uB PSRAM %uB",
                 direct_ok ? "直推" : "lv_image", total, ctx->bench, (int)(bdt / 1000),
                 fps_x10 / 10, fps_x10 % 10,
                 total ? (int)(sum_dec_us / 1000 / total) : 0,
                 total ? (int)(sum_wait_us / 1000 / total) : 0,
                 cpu_idle_pct(0, idle0_0, bdt / 1000),
                 cpu_idle_pct(1, idle1_0, bdt / 1000),
                 (unsigned)heap_caps_get_free_size(MALLOC_CAP_INTERNAL),
                 (unsigned)heap_caps_get_free_size(MALLOC_CAP_SPIRAM));
        free(ptrs);
        snprintf(err, sizeof(err), "video_play=done:bench frames=%d fps=%d.%d",
                 total, fps_x10 / 10, fps_x10 % 10);
        goto cleanup;
    }

    if (audio_video_start() != ESP_OK) {
        audio_video_stop();
        snprintf(err, sizeof(err), "video_play=error:audio");
        eeui_port_video_end();
        goto cleanup;
    }
    audio_ok = true;
    keys_set_game_mode(true);
    keys_flush_events();
    power_manager_notify_user_activity();

    // 预灌音频，尽快把 I2S DMA 和流缓冲填满
    int64_t fed = 0;
    while (fed < pcm_bytes && audio_video_buffered_ms() < VIDEO_PREBUFFER_MS) {
        size_t want = (size_t)(pcm_bytes - fed);
        if (want > VIDEO_FEED_CHUNK) want = VIDEO_FEED_CHUNK;
        if (audio_video_write_pcm(pcm + fed, want) != ESP_OK) break;
        fed += (int64_t)want;
    }

    ESP_LOGI(TAG, "起播: fps=%d count=%d pcm=%dms prefeed=%dms",
             fps, count, (int)((int64_t)pcm_bytes * 1000 / (SPK_SAMPLE_RATE * 2)),
             (int)(fed * 1000 / (SPK_SAMPLE_RATE * 2)));

    int frame_no = 1;              // 下一个要显示的帧（1 基）
    int64_t last_activity = esp_timer_get_time() / 1000;
    int64_t sum_dec_us = 0, sum_wait_us = 0;
    int64_t sum_feed_us = 0, sum_frame_us = 0;
    int stat_iter = 0;
    int stat_max_iter_us = 0;
    int stat_slow_iter = 0;
    int stat_target0 = 1;
    int stat_attempt = 0;
    int stat_skip = 0;
    int stat_frames = 0;
    int64_t stat_t0 = esp_timer_get_time();
    uint32_t stat_idle0 = s_idle_ticks[0], stat_idle1 = s_idle_ticks[1];
    video_clock_t clk = {};

    while (!s_video_stop && ctx->gen == s_video_gen) {
        int64_t t_iter0 = esp_timer_get_time();
        int buffered_ms = audio_video_buffered_ms();
        int fed_ms = (int)(fed * 1000 / (SPK_SAMPLE_RATE * 2));
        int played_ms = fed_ms - buffered_ms;
        if (played_ms < 0) played_ms = 0;

        int target = (int)((int64_t)video_clock_ms(&clk, played_ms) * fps / 1000) + 1;
        if (target > count) target = count;

        if (target >= frame_no) {
            stat_attempt++;
            // 落后：不渲染中间帧，只把行游标快速推过去
            while (frame_no < target) {
                if (!next_line(&cursor, end)) {
                    frame_no = count + 1;
                    break;
                }
                frame_no++;
                stat_skip++;
            }
            if (frame_no <= count) {
                char *frame_line = next_line(&cursor, end);
                if (!frame_line) break;
                const char *b64 = strchr(frame_line, ',');
                b64 = b64 ? b64 + 1 : frame_line;
                int jlen = b64_decode(b64, (int)strlen(b64), jpeg, VIDEO_JPEG_MAX);
                int du = 0, wu = 0;
                bool ok = false;
                if (jlen > 0) {
                    if (direct_ok) {
                        ok = (eeui_port_video_direct_frame(jpeg, (size_t)jlen, &du, &wu) == ESP_OK);
                    } else {
                        ok = (eeui_port_video_frame(jpeg, (size_t)jlen) == ESP_OK);
                    }
                }
                if (ok) {
                    shown++;
                    frame_no++;
                    sum_dec_us += du;
                    sum_wait_us += wu;
                    stat_frames++;
                } else {
                    // 坏帧不阻塞整段播放，跳过
                    frame_no++;
                }
            }
        }

        // 音频补料：保持约 0.6s 余量（小片循环写，见 VIDEO_FEED_CHUNK 说明）
        int64_t t_feed0 = esp_timer_get_time();
        while (fed < pcm_bytes && audio_video_buffered_ms() < VIDEO_REFILL_MS) {
            size_t want = (size_t)(pcm_bytes - fed);
            if (want > VIDEO_FEED_CHUNK) want = VIDEO_FEED_CHUNK;
            if (audio_video_write_pcm(pcm + fed, want) != ESP_OK) break;
            fed += (int64_t)want;
        }
        sum_feed_us += esp_timer_get_time() - t_feed0;
        stat_iter++;
        sum_frame_us += (t_feed0 - t_iter0);

        char k = keys_poll_event();
        if (k == 'b' || k == 'l') {
            ESP_LOGI(TAG, "按键退出");
            break;
        }

        int64_t now = esp_timer_get_time() / 1000;
        if (now - last_activity > 2000) {
            power_manager_notify_user_activity();
            last_activity = now;
        }

        if (fed >= pcm_bytes && audio_video_stream_bytes() == 0) {
            // 流已送完，I2S DMA 里还有最后一段，等它播完再收尾
            vTaskDelay(pdMS_TO_TICKS(VIDEO_END_DRAIN_MS));
            break;
        }

        /* 每秒一条播放统计：实际帧率 + 解码/DMA 等待均值 + 剩余内存。
           一眼能看出瓶颈在解码、SPI 带宽还是内存碎片。 */
        int64_t stat_now = esp_timer_get_time();
        if (stat_now - stat_t0 >= 1000000) {
            int df = stat_frames;
            int64_t dms = stat_now - stat_t0;
            int render_fps_x10 = dms > 0 ? (int)((int64_t)df * 10000000 / dms) : 0;
            ESP_LOGI(TAG, "播放统计(%s): %d 帧/%dms = %d.%d fps | 解码均 %dms | DMA等待均 %dms"
                          " | 迭代 %d/s 分段: 帧 %dms 喂音频 %dms 其它 %dms"
                          " | target +%d 入场 %d 跳过 %d 最大迭代 %dms 慢迭代 %d"
                          " | 空闲 core0 %d%% core1 %d%% | 内部堆 %uB PSRAM %uB | buffered %dms",
                     direct_ok ? "直推" : "lv_image", df, (int)(dms / 1000),
                     render_fps_x10 / 10, render_fps_x10 % 10,
                     df ? (int)(sum_dec_us / 1000 / df) : 0,
                     df ? (int)(sum_wait_us / 1000 / df) : 0,
                     stat_iter,
                     stat_iter ? (int)((dms * 1000 - sum_feed_us - (dms * 1000 - sum_feed_us - sum_frame_us)) / 1000 / stat_iter) : 0,
                     stat_iter ? (int)(sum_feed_us / 1000 / stat_iter) : 0,
                     stat_iter ? (int)((dms * 1000 - sum_feed_us - sum_frame_us) / 1000 / stat_iter) : 0,
                     target - stat_target0, stat_attempt, stat_skip,
                     (int)(stat_max_iter_us / 1000), stat_slow_iter,
                     cpu_idle_pct(0, stat_idle0, dms / 1000),
                     cpu_idle_pct(1, stat_idle1, dms / 1000),
                     (unsigned)heap_caps_get_free_size(MALLOC_CAP_INTERNAL),
                     (unsigned)heap_caps_get_free_size(MALLOC_CAP_SPIRAM),
                     buffered_ms);
            stat_target0 = target;
            stat_attempt = 0;
            stat_skip = 0;
            stat_max_iter_us = 0;
            stat_slow_iter = 0;
            stat_idle0 = s_idle_ticks[0];
            stat_idle1 = s_idle_ticks[1];
            stat_iter = 0;
            sum_feed_us = 0;
            sum_frame_us = 0;
            stat_t0 = stat_now;
            stat_frames = 0;
            sum_dec_us = 0;
            sum_wait_us = 0;
        }

        vTaskDelay(pdMS_TO_TICKS(VIDEO_SYNC_PERIOD_MS));
    }

    ESP_LOGI(TAG, "播放结束: frames=%d/%d fed=%d/%d",
             shown, count, (int)fed, pcm_bytes);
    snprintf(err, sizeof(err), "video_play=done:frames=%d/%d", shown, count);

cleanup:
    if (audio_ok) {
        audio_video_stop();
    }
    if (eeui_port_video_active()) {
        eeui_port_video_end();
    }
    keys_set_game_mode(false);
    keys_flush_events();
    power_manager_notify_user_activity();

    if (vtext) free(vtext);
    if (ab64) free(ab64);
    if (mp3) free(mp3);
    if (pcm) free(pcm);
    if (jpeg) free(jpeg);
    if (err[0]) video_reply(err);
    free(ctx);
    s_video_running = false;
    vTaskDelete(NULL);
}

// ==================== 网络边下边播（WS 推流） ====================
/* 不走 SD：服务端把 ebook/ 里现成的 .vvp 帧包按帧、.mp3.b64 按块，经同一条
   WebSocket 实时推下来，固件收到就地解码直推屏 / 边解 MP3 边喂 I2S。

   二进制消息复用现有 6 字节头（session_id 4 + status 2），再各自带子头：
     "2000" + "00" + [seq:u16LE][total:u16LE][fps:u8][flags:u8] + JPEG
     "2001" + "00" + MP3 原始字节（最后一条 status="03" 表示音轨结束）

   弱网策略（对应"来不及就跳帧、音频优先、耗尽暂停不播花"）：
     - 收帧进 8 槽环形：满了丢**新**帧（消费侧只认最新满足时钟的帧），
       延迟不会累积；
     - 消费侧一次取"seq <= 音频时钟帧号"的最新一帧，中间的帧直接丢（跳帧）；
     - 音频只有攒够整 MP3 帧才解码，缓冲空就**不喂**：I2S 自动补静音，
       音频主时钟停走，画面定格等待，不会出现快放/花音；
     - 断流超过 NET_STALL_LIMIT_MS 才收尾，短抖动只当暂停。 */
/* 环深度 24 帧（20fps 时 1.2s）。原来只有 8 帧（0.4s），而 WS 是突发到达的：
   一次读多帧就会把环塞满、丢掉新帧；丢帧造成 seq 断号后，设备要等媒体时钟走到
   已收到的那一帧才上屏，于是上屏帧率被压到 12~15fps，环又更满——正反馈实测把
   20fps 片源锁在 12fps（服务端 3000 帧全推完、丢 0）。加深到 24 帧吸收突发。 */
/* 帧槽深度 = 直播延迟上限（深度 / 帧率）。64 槽实测把延迟拉到 8 秒（服务端
   每次起播会预读 45 帧），24 槽在 8fps 下约 3 秒、15fps 下约 1.6 秒；环满
   丢最旧是安全的（消费者先拷进私有缓冲再解码，见 net_take_and_show）。 */
#define NET_FRAME_SLOTS 24
#define NET_FRAME_MAX (20 * 1024)
#define NET_AUDIO_RING (64 * 1024)
#define NET_MP3_FRAME_MAX 2048
#define NET_PREBUFFER_BYTES 6000        // 起播前攒 ~1.5s 音频（32kbps≈4KB/s）
#define NET_PREBUFFER_TIMEOUT_MS 8000
#define NET_FEED_AHEAD_MS 600
#define NET_STALL_LIMIT_MS 12000
#define NET_TICK_MS 10
/* 断线续推：链路一断不立刻收尾，而是把时间轴钉住、音频停喂，等 Service 端
   在新通道上从"设备当前 seq"接着推。窗口内恢复就无缝续播（不重起画面、
   不丢秒），窗口用尽才按断链收尾。
   实测空口假死时设备要 15~20 秒才重新关联+握手回来，服务端那边的等待预算是
   "7 秒判静默 + 20 秒等新通道"≈27 秒；窗口必须覆盖住设备的恢复时间，否则
   刚连上就收尾（实测差 1 秒）。 */
#define NET_LINK_PAUSE_MS 300
#define NET_RESUME_WINDOW_MS 25000
/* 静默断流：WS 还报"已连接"但 3 秒收不到任何帧，就当链路已死主动重连 */
#define NET_SILENT_STALL_MS 3000
/* 推流期应用层心跳门限（ms）。判死链要快，但不能和服务端起播/重启时的正常
   空档混淆：6s 会和服务端 ffmpeg 起播耗时打架，形成"connect→8s→disconnect"
   的重连风暴（服务器日志实测成串出现），10s 只比它宽松一档。
   续推等待（paused）期间改回默认 45s——那时服务端本来就该没数据。 */
#define NET_KEEPALIVE_MS 10000

typedef struct {
    uint16_t seq;
    uint16_t len;
    uint8_t data[NET_FRAME_MAX];
} net_slot_t;

/* 帧槽：生产者 = WebSocket 事件任务，消费者 = 视频任务。
   生产者只写 head 槽，消费者只读 tail..head-1，索引更新都在临界区里发布，
   因此不需要大段加锁（memcpy 不进临界区）。 */
static net_slot_t *s_net_slots = NULL;
static volatile uint32_t s_net_head = 0;
static volatile uint32_t s_net_tail = 0;
static volatile bool s_net_active = false;
static volatile bool s_net_video_eof = false;
static volatile bool s_net_audio_eof = false;
static volatile uint32_t s_net_fps = 0;
static volatile uint32_t s_net_total = 0;
static volatile uint32_t s_net_vdrop = 0;
static volatile uint32_t s_net_adrop = 0;
/* 收帧总数（含被环丢掉的）：续推时用它判断"服务端又有帧进来了" */
static volatile uint32_t s_net_rx = 0;
/* 收到的 2000 视频消息条数（含被判坏丢掉的）：与 s_net_rx 一起看，
   能区分"WS 根本没送上来"和"送上来了但被闸掉"。 */
static volatile uint32_t s_net_rx_msgs = 0;
extern volatile uint32_t g_ws_event_cnt;   // websocket.c：WS 事件回调累计次数
/* 逐字节对账：本场只打前 N 帧，服务端侧打同 seq 的 len+crc32，
   两边一比就能定位是 WS 收包/拼装坏了，还是拷贝进槽坏了。 */
static int s_net_crc_logged = 0;
/* 最后一次真正上屏的 seq */
static volatile uint32_t s_net_last_seq = 0;
/* 续推等待中：服务端已经问过续推起点（被动等待时由 video_net_resume 指令置位） */
static volatile bool s_net_armed = false;
static volatile uint32_t s_net_armed_seq = 0;
/* 音频时钟偏移（字节）：断线续推后重新建立"已喂字节 ↔ 媒体时间"的映射，
   否则服务端从 seq 处重发的音频会被当成"接着原来的字节数"算，时间轴会跳。 */
static volatile int64_t s_net_clock_off = 0;

/* 帧槽负载的读写互斥（生产者 = WebSocket 事件任务，消费者 = 视频任务）。
   没有它，环满时生产者会往"消费者正在解码的那个物理槽"里 memcpy 新帧：
   环 24 槽时 head 与 tail 相差正好 24 → head%24 == tail%24，消费者刚把
   tail 推进一格，深 23 不触发丢最旧，生产者直接写同一槽——屏幕上就是
   整屏彩色噪点/块状撕裂（SD 本地播放不经过这条环，所以从不花屏）。 */
static SemaphoreHandle_t s_net_slot_lock = NULL;
/* 消费者私有取帧缓冲：在锁内把 JPEG 拷出来，解码在锁外做，槽位可立即复用 */
static uint8_t *s_net_jpg = NULL;
static volatile uint32_t s_net_slot_races = 0;   // 诊断：环满且槽位与在解码槽相同
static volatile uint32_t s_net_force_align = 0;  // 环满但仍无帧到达 target：强制对齐到最旧帧

/* 音频：MP3 线性字节流的环形缓冲 */
static uint8_t *s_net_ring = NULL;
static volatile size_t s_net_a_head = 0;   // 绝对写计数
static volatile size_t s_net_a_tail = 0;   // 绝对读计数
static mp3_decoder_handle_t s_net_dec = NULL;
static uint8_t *s_net_mp3 = NULL;          // 一整帧 MP3（环形绕回时先拷出来）
static uint8_t *s_net_pcm_tmp = NULL;      // 立体声→单声道转换缓冲
static int s_net_channels = 1;
static int s_net_info_frames = 0;
static int s_net_bad_bytes = 0;
static int64_t s_net_pcm_fed = 0;
/* 音频泵是否已经停了。audio_video_write_pcm 失败（流缓冲满/播放未启动）时
   原来直接 return，整条会话再也没人喂音频：音乐停在那一刻，视频主时钟跟着
   冻住，画面定格、target 不再前进，而断流判定要求"视频也空"所以永远不触发
   （实测整集只上屏 525 帧就卡死）。现在重试+置位，主循环看到就按断流收尾。 */
static volatile bool s_net_apump_dead = false;
/* 断线续推等待中：主循环钉住时间轴、音频任务停喂，等服务端在新通道续推 */
static volatile bool s_net_paused = false;
static portMUX_TYPE s_net_mux = portMUX_INITIALIZER_UNLOCKED;

bool video_net_is_active(void)
{
    return s_net_active;
}

/* 由 MP3 帧头算整帧字节数（含 4 字节头）；helix 只解 Layer III，其余返回 0。 */
static int net_mp3_frame_len(const uint8_t *h)
{
    static const int kbps_v1[16] = {0, 32, 40, 48, 56, 64, 80, 96,
                                    112, 128, 160, 192, 224, 256, 320, 0};
    static const int kbps_v2[16] = {0, 8, 16, 24, 32, 40, 48, 56,
                                    64, 80, 96, 112, 128, 144, 160, 0};
    static const int hz[4] = {44100, 48000, 32000, 0};

    if (!h || h[0] != 0xFF || (h[1] & 0xE0) != 0xE0) return 0;
    int ver = (h[1] >> 3) & 0x03;     // 0=MPEG2.5 1=保留 2=MPEG2 3=MPEG1
    int layer = (h[1] >> 1) & 0x03;   // 1=LayerIII
    int br = (h[2] >> 4) & 0x0F;
    int sr = (h[2] >> 2) & 0x03;
    int pad = (h[2] >> 1) & 0x01;
    if (ver == 1 || layer != 1 || br == 0 || br == 15 || sr == 3) return 0;
    int k = (ver == 3) ? kbps_v1[br] : kbps_v2[br];
    int rate = hz[sr];
    if (ver == 2) rate /= 2;
    else if (ver == 0) rate /= 4;
    if (k <= 0 || rate <= 0) return 0;
    int len = ((ver == 3) ? 144000 : 72000) * k / rate + pad;
    return (len > 0 && len < NET_MP3_FRAME_MAX) ? len : 0;
}

bool video_net_push_frame(const uint8_t *data, size_t len)
{
    s_net_rx_msgs++;
    if (!s_net_active || !s_net_slots || !s_net_slot_lock || !data || len < 6) return false;
    uint32_t seq = (uint32_t)data[0] | ((uint32_t)data[1] << 8);
    uint32_t total = (uint32_t)data[2] | ((uint32_t)data[3] << 8);
    uint32_t fps = data[4];
    uint8_t flags = data[5];
    const uint8_t *jpeg = data + 6;
    size_t jlen = len - 6;
    if (jlen == 0 || jlen > NET_FRAME_MAX) return false;
    /* 帧完整性闸：链路在中途断开时，WS 层可能把被截断的负载交上来，硬解/软解
       仍会"成功"返回——但下半屏是彩色噪点块（实拍就是整屏花屏、边缘还剩正常
       碎块）。只接受以 SOI(FFD8) 开头、EOI(FFD9) 结尾的完整 JPEG。 */
    if (jlen < 4 || jpeg[0] != 0xFF || jpeg[1] != 0xD8 ||
        jpeg[jlen - 2] != 0xFF || jpeg[jlen - 1] != 0xD9) {
        s_net_bad_bytes++;
        return false;
    }

    const bool trace = (s_net_crc_logged < 20);
    uint32_t crc_rx = 0;
    if (trace) crc_rx = esp_rom_crc32_le(0, jpeg, (uint32_t)jlen);

    uint32_t head = s_net_head;
    s_net_rx++;
    /* 整段生产过程（丢最旧 → 写槽 → 发布 head）必须与消费者"取帧+拷贝"互斥，
       否则消费者正在读的槽会被这里覆盖成新帧（半帧解码 = 花屏）。 */
    xSemaphoreTake(s_net_slot_lock, portMAX_DELAY);
    if (head - s_net_tail >= NET_FRAME_SLOTS) {
        /* 环形满：丢**最旧**的帧，把槽位让给刚到的这一帧。
           原来"满就丢新帧"会把环永久钉在最早的一批帧上：音频主时钟只要比
           片源慢一点点（直播实测慢 8%），环就一直是 24/24 满，画面永远停在
           7 秒前那批帧上，新帧全被扔掉——看着就是"定时定格、设备第 N 帧不动"。
           实测：环 24 帧但 seq 跨度 45，每秒丢 5 帧、上屏只剩 4fps。
           丢最旧帧之后环里始终是最新的 NET_FRAME_SLOTS 帧，延迟有上界，
           解码端拿到的永远是最新画面。 */
        uint32_t drop = (head - s_net_tail) - NET_FRAME_SLOTS + 1;
        taskENTER_CRITICAL(&s_net_mux);
        s_net_tail += drop;
        taskEXIT_CRITICAL(&s_net_mux);
        s_net_vdrop += drop;
    }
    net_slot_t *slot = &s_net_slots[head % NET_FRAME_SLOTS];
    slot->seq = (uint16_t)seq;
    slot->len = (uint16_t)jlen;
    memcpy(slot->data, jpeg, jlen);

    taskENTER_CRITICAL(&s_net_mux);   // 先写数据再发布 head
    if (fps) s_net_fps = fps;
    if (total) s_net_total = total;
    /* 直播（total=0）没有"最后一帧"语义：服务端偶尔会把某一帧的末帧标志置上，
       一旦置位就再没人清，设备会在环排空的瞬间整场退出（实测上屏 1 帧就结束）。 */
    if ((flags & 0x01) && total) s_net_video_eof = true;
    s_net_head = head + 1;
    taskEXIT_CRITICAL(&s_net_mux);
    if (trace) {
        s_net_crc_logged++;
        uint32_t crc_slot = esp_rom_crc32_le(0, slot->data, (uint32_t)slot->len);
        ESP_LOGW(TAG, "对账 seq=%u len=%d 收包 crc=%08x 入槽 crc=%08x %s | 首4=%02x%02x%02x%02x 尾4=%02x%02x%02x%02x",
                 (unsigned)seq, (int)jlen, (unsigned)crc_rx, (unsigned)crc_slot,
                 crc_rx == crc_slot ? "一致" : "不一致",
                 jpeg[0], jpeg[1], jpeg[2], jpeg[3],
                 jpeg[jlen - 4], jpeg[jlen - 3], jpeg[jlen - 2], jpeg[jlen - 1]);
    }
    xSemaphoreGive(s_net_slot_lock);
    return true;
}

bool video_net_push_audio(const uint8_t *data, size_t len, bool eof)
{
    if (!s_net_active) return false;
    if (eof) s_net_audio_eof = true;
    if (!s_net_ring || !data || len == 0) return false;

    size_t head = s_net_a_head;
    size_t tail = s_net_a_tail;
    if (NET_AUDIO_RING - (head - tail) < len) {
        s_net_adrop += (uint32_t)len;   // 收得比播得快（不该发生）：丢块自保
        return false;
    }
    size_t pos = head % NET_AUDIO_RING;
    size_t first = NET_AUDIO_RING - pos;
    if (first > len) first = len;
    memcpy(s_net_ring + pos, data, first);
    if (len > first) memcpy(s_net_ring, data + first, len - first);

    taskENTER_CRITICAL(&s_net_mux);
    s_net_a_head = head + len;
    taskEXIT_CRITICAL(&s_net_mux);
    return true;
}

static size_t net_a_avail(void)
{
    return s_net_a_head - s_net_a_tail;
}

/* 从环形缓冲头部拷 n 字节到 dst（不移动 tail）。返回实际拷贝字节数。 */
static int net_a_peek(uint8_t *dst, int n)
{
    size_t head = s_net_a_head;
    size_t tail = s_net_a_tail;
    size_t avail = head - tail;
    if ((size_t)n > avail) n = (int)avail;
    if (n <= 0) return 0;
    size_t pos = tail % NET_AUDIO_RING;
    size_t first = NET_AUDIO_RING - pos;
    if (first > (size_t)n) first = (size_t)n;
    memcpy(dst, s_net_ring + pos, first);
    if ((size_t)n > first) memcpy(dst + first, s_net_ring, (size_t)n - first);
    return n;
}

static void net_a_skip(size_t n)
{
    size_t tail = s_net_a_tail;
    size_t avail = s_net_a_head - tail;
    if (n > avail) n = avail;
    if (n == 0) return;
    taskENTER_CRITICAL(&s_net_mux);
    s_net_a_tail = tail + n;
    taskEXIT_CRITICAL(&s_net_mux);
}

/* 往 spk 流写 PCM：失败重试 3 次（每次 5ms），仍失败就把音频泵标记为死。
   返回 false 表示音频泵已死，调用方应立即结束本次喂音。 */
static bool net_pcm_write(const uint8_t *p, size_t n)
{
    for (int i = 0; i < 3; i++) {
        esp_err_t ret = audio_video_write_pcm(p, n);
        if (ret == ESP_OK) return true;
        if (i == 0) ESP_LOGW(TAG, "音频泵: 写 PCM 失败 ret=%d（%u 字节），重试",
                             (int)ret, (unsigned)n);
        vTaskDelay(pdMS_TO_TICKS(5));
    }
    s_net_apump_dead = true;
    ESP_LOGE(TAG, "音频泵退出: 写 PCM 连续失败（已喂 %lldms），按断流收尾",
             (long long)(s_net_pcm_fed * 1000 / (SPK_SAMPLE_RATE * 2)));
    return false;
}

/* 从网络环形缓冲里取整 MP3 帧解码喂给 spk 流，直到"已喂 − 已播"接近 ahead_ms。
   只有整帧到齐才解码：宁可等，也不把半帧喂给解码器（会花音）。 */
static void net_audio_feed(int ahead_ms)
{
    if (s_net_apump_dead) return;
    if (s_net_paused) return;   // 断线续推等待：音频停喂，时间轴钉住
    const int bytes_per_ms = (SPK_SAMPLE_RATE / 1000) * (int)sizeof(int16_t);
    short frame[2304];
    int guard = 0;

    while (guard++ < 200) {
        int fed_ms = (int)(s_net_pcm_fed / bytes_per_ms);
        int played_ms = fed_ms - audio_video_buffered_ms();
        if (played_ms < 0) played_ms = 0;
        if (fed_ms - played_ms >= ahead_ms) return;

        size_t avail = net_a_avail();
        if (avail < 4) return;

        uint8_t hdr[8];
        int probe = (int)(avail < sizeof(hdr) ? avail : sizeof(hdr));
        net_a_peek(hdr, probe);
        int off = mp3_decoder_find_sync(hdr, probe);
        if (off < 0) {
            /* 这一窗没有同步字：整窗丢弃，只留最后 3 字节（同步字可能跨窗） */
            if (probe > 3) net_a_skip((size_t)(probe - 3));
            return;
        }
        if (off > 0) {
            net_a_skip((size_t)off);
            avail -= (size_t)off;
        }
        if (avail < 4) return;

        net_a_peek(hdr, 4);
        int flen = net_mp3_frame_len(hdr);
        if (flen <= 0) {
            net_a_skip(1);           // 假同步：挪一个字节重新找
            s_net_bad_bytes++;
            continue;
        }
        if (avail < (size_t)flen) return;   // 整帧还没到齐：等下一块

        net_a_peek(s_net_mp3, flen);
        uint8_t *p = s_net_mp3;
        int left = flen;
        int out_samps = 0;
        if (mp3_decoder_decode_frame(s_net_dec, &p, &left, frame, &out_samps) != 0 ||
            out_samps <= 0) {
            net_a_skip(1);
            s_net_bad_bytes++;
            continue;
        }
        net_a_skip((size_t)flen);

        /* 声道数只有解出第一帧才知道：立体声要自己混成单声道，否则会当成
           双倍速的单声道播出去。采样率只做一次提示，不中断播放。 */
        if (s_net_info_frames == 0) {
            mp3_decoder_info_t info = {};
            mp3_decoder_get_info(s_net_dec, &info);
            s_net_channels = info.channels > 0 ? info.channels : 1;
            ESP_LOGI(TAG, "网络音轨: %dHz %dch %dkbps", info.sample_rate, info.channels,
                     info.bitrate / 1000);
            if (info.sample_rate != SPK_SAMPLE_RATE) {
                ESP_LOGW(TAG, "网络音轨采样率 %d != %d，声音可能偏快/偏慢", info.sample_rate,
                         SPK_SAMPLE_RATE);
            }
        }
        s_net_info_frames++;

        if (s_net_channels <= 1) {
            size_t bytes = (size_t)out_samps * sizeof(short);
            for (size_t o = 0; o < bytes; ) {
                size_t chunk = bytes - o;
                if (chunk > 512) chunk = 512;   // 512B=16ms：小片写才不会被丢
                if (!net_pcm_write((const uint8_t *)frame + o, chunk)) return;
                o += chunk;
                s_net_pcm_fed += (int64_t)chunk;
            }
        } else {
            int pairs = out_samps / 2;
            int out = 0;
            for (int i = 0; i < pairs; i++) {
                int32_t l = frame[i * 2];
                int32_t r = frame[i * 2 + 1];
                int16_t m = (int16_t)((l + r) >> 1);
                memcpy(s_net_pcm_tmp + out, &m, sizeof(m));
                out += (int)sizeof(m);
            }
            for (int o = 0; o < out; ) {
                int chunk = out - o;
                if (chunk > 512) chunk = 512;
                if (!net_pcm_write(s_net_pcm_tmp + o, (size_t)chunk)) return;
                o += chunk;
                s_net_pcm_fed += chunk;
            }
        }
    }
}

/* 取"seq <= target 的最新一帧"直接解码推屏，并丢掉更早的帧（跳帧）。
   返回被消费的帧数（0 表示当前没有可上屏的帧）；*shown 置位表示真的画上去了。 */
static int net_take_and_show(uint32_t target, bool direct_ok, bool *shown, int *du, int *wu)
{
    if (!s_net_slots || !s_net_jpg || !s_net_slot_lock) return 0;

    int eaten = 0;
    int jlen = 0;
    uint32_t lseq = 0;
    *shown = false;
    *du = 0;
    *wu = 0;

    /* 取帧 + 拷贝到私有缓冲在锁内完成，解码在锁外：
       原来直接拿 slot->data 去解码，环正好满时（head-tail == 槽位数）
       head%N == tail%N，生产者会在解码的这 30~40ms 里把同一槽覆盖成新帧，
       解出来就是半张新半张旧的彩色噪点块。SD 播放走的是整包读文件、不经过
       这条环，所以只有网络路径花屏。 */
    xSemaphoreTake(s_net_slot_lock, portMAX_DELAY);
    uint32_t head = s_net_head;
    uint32_t tail = s_net_tail;
    if (head != tail) {
        int64_t pick = -1;
        int64_t best = (int64_t)1 << 40;
        /* 取"离 target 最近"的那一帧，而不是"最后一个 <= target 的帧"。
           原来的取法在**生产 > 消费**时会出事：服务端按 15fps 送、设备上屏上限
           ~13.5fps（解码 29ms + 推屏 44ms = 73ms/帧），24 槽环被灌满后，每个
           <= target 的帧都被新帧顶到队头之外，消费者只能一路显示 24 帧之前的
           画面——2026-12-20 实测音画差按 -30~-45ms/s 线性变负、每 15~20 秒被
           "强制对齐"跳回 0（-800ms 锯齿），而 跳帧 一直是 0。
           取最近帧后偏差被钳在 ±1 帧（±67ms@15fps），旧帧按"跳帧"丢弃。 */
        for (uint32_t i = tail; i < head; i++) {
            net_slot_t *s = &s_net_slots[i % NET_FRAME_SLOTS];
            int64_t d = (int64_t)s->seq - (int64_t)target;
            int64_t ad = d < 0 ? -d : d;
            if (ad < best) {
                best = ad;
                pick = (int64_t)i;
            }
        }
        /* 全是"还没到时间"的帧（源端跑到时间轴前面）时，上面挑到的是最近的新帧，
           直接显示它，画面跟住音频位置、不会定格；诊断计数照旧。 */
        if (pick >= 0 && head - tail >= NET_FRAME_SLOTS) {
            s_net_force_align++;
        }
        if (pick >= 0) {
            net_slot_t *slot = &s_net_slots[(uint32_t)pick % NET_FRAME_SLOTS];
            eaten = (int)(pick - (int64_t)tail) + 1;
            lseq = slot->seq;
            jlen = slot->len;
            if (head - tail >= NET_FRAME_SLOTS) s_net_slot_races++;   // 诊断：曾经的覆盖风险场景
            if (jlen > 0 && jlen <= NET_FRAME_MAX) {
                memcpy(s_net_jpg, slot->data, (size_t)jlen);
            } else {
                jlen = 0;
            }
            s_net_tail = (uint32_t)pick + 1;
        }
    }
    xSemaphoreGive(s_net_slot_lock);
    if (eaten == 0) return 0;

    s_net_last_seq = lseq;
    if (jlen > 0) {
        if (direct_ok) {
            *shown = (eeui_port_video_direct_frame(s_net_jpg, (size_t)jlen, du, wu) == ESP_OK);
        } else {
            *shown = (eeui_port_video_frame(s_net_jpg, (size_t)jlen) == ESP_OK);
        }
    }
    return eaten;
}

typedef struct {
    uint32_t fps;
    uint32_t count;
    uint32_t gen;     // 与 s_video_gen 比对：video_stop/新的起播都会让它失效
    bool direct;
} net_play_ctx_t;

/* 续推起点：环里第一个还没上屏的 seq；环空时取"下一帧"。
   这是设备端唯一有权威的续推位置——服务端只知道自己发到哪，不知道设备
   解码/上屏到哪，弱网下两者可能差好几帧。 */
static uint32_t net_next_seq(void)
{
    uint32_t head = s_net_head;
    uint32_t tail = s_net_tail;
    if (s_net_slots && head != tail) {
        return s_net_slots[tail % NET_FRAME_SLOTS].seq;
    }
    return s_net_last_seq + 1;
}

/* 当前"媒体时间轴"对应的帧号（已喂音频 − 未播出） */
static int net_played_ms(void)
{
    const int bpm = (SPK_SAMPLE_RATE / 1000) * (int)sizeof(int16_t);
    int fed_ms = (int)((s_net_pcm_fed + s_net_clock_off) / bpm);
    int played = fed_ms - audio_video_buffered_ms();
    return played > 0 ? played : 0;
}

static bool net_buffers_alloc(void)
{
    if (s_net_slots) return true;
    s_net_slots = (net_slot_t *)heap_caps_calloc(NET_FRAME_SLOTS, sizeof(net_slot_t),
                                                 MALLOC_CAP_SPIRAM | MALLOC_CAP_8BIT);
    s_net_ring = (uint8_t *)heap_caps_malloc(NET_AUDIO_RING, MALLOC_CAP_SPIRAM | MALLOC_CAP_8BIT);
    s_net_mp3 = (uint8_t *)heap_caps_malloc(NET_MP3_FRAME_MAX, MALLOC_CAP_SPIRAM | MALLOC_CAP_8BIT);
    s_net_pcm_tmp = (uint8_t *)heap_caps_malloc(4608, MALLOC_CAP_SPIRAM | MALLOC_CAP_8BIT);
    s_net_jpg = (uint8_t *)heap_caps_malloc(NET_FRAME_MAX, MALLOC_CAP_SPIRAM | MALLOC_CAP_8BIT);
    if (!s_net_slot_lock) s_net_slot_lock = xSemaphoreCreateMutex();
    if (!s_net_slots || !s_net_ring || !s_net_mp3 || !s_net_pcm_tmp || !s_net_jpg ||
        !s_net_slot_lock) {
        ESP_LOGE(TAG, "网络播放缓冲分配失败（PSRAM 不足）");
        if (s_net_slots) { free(s_net_slots); s_net_slots = NULL; }
        if (s_net_ring) { free(s_net_ring); s_net_ring = NULL; }
        if (s_net_mp3) { free(s_net_mp3); s_net_mp3 = NULL; }
        if (s_net_pcm_tmp) { free(s_net_pcm_tmp); s_net_pcm_tmp = NULL; }
        if (s_net_jpg) { free(s_net_jpg); s_net_jpg = NULL; }
        return false;
    }
    return true;
}

/* 网络播放主流程。 */
static volatile bool s_net_audio_run = false;
static volatile bool s_net_audio_alive = false;

/* 音频喂 PCM 单独一个任务，钉 core0。
   原来它在视频循环里每 10ms 调一次：MP3 解码 + audio_video_write_pcm 在流
   缓冲满时最多阻塞 100ms，等于把"解码下一帧/推屏"整段拖住——实测 15fps 的
   片源只跑到 10fps（解码才 21ms/帧，时间全耗在等音频写入上）。
   拆开之后：core0 管收包+喂音频，core1 只管 JPEG 解码和推屏，互不阻塞。 */
static void net_audio_task(void *arg)
{
    net_play_ctx_t *c = (net_play_ctx_t *)arg;
    s_net_audio_alive = true;
    while (s_net_audio_run && !s_video_stop && c->gen == s_video_gen) {
        net_audio_feed(NET_FEED_AHEAD_MS);
        vTaskDelay(pdMS_TO_TICKS(10));
    }
    s_net_audio_alive = false;
    vTaskDelete(NULL);
}

/* 视频消费（取帧→解码→推屏）单独一个任务。
   原来它和统计/按键/省电通知挤在同一个 10ms 循环里：只要单帧推屏耗时长，
   整个循环就掉到 8Hz，环里帧持续溢出（实测 15fps 片源上屏 7.9、丢帧 495）。
   拆出来之后消费不受主循环其它工作影响，主循环只负责算目标帧号和统计。 */
static volatile bool s_net_vrun = false;
static volatile uint32_t s_net_vtarget = 0;
static volatile bool s_net_vdirect = false;
static volatile int s_net_vshown = 0, s_net_veaten = 0, s_net_vlate = 0;
static volatile int64_t s_net_vdec = 0, s_net_vwait = 0, s_net_vall = 0;
/* 诊断：消费任务被调用次数 / 其中取到帧的次数（区分"没帧可取"和"任务没被调度"） */
static volatile uint32_t s_net_vcalls = 0, s_net_vfetch = 0;

static void net_video_task(void *arg)
{
    (void)arg;
    while (s_net_vrun && !s_video_stop) {
        bool shown_now = false;
        int du = 0, wu = 0;
        int64_t t0 = esp_timer_get_time();
        int eaten = net_take_and_show((uint32_t)s_net_vtarget, s_net_vdirect,
                                      &shown_now, &du, &wu);
        s_net_vcalls++;
        int64_t dt = esp_timer_get_time() - t0;
        if (eaten > 0) {
            s_net_vfetch++;
            s_net_veaten += eaten;
            s_net_vlate += eaten - 1;
            if (shown_now) {
                s_net_vshown++;
                s_net_vdec += du;
                s_net_vwait += wu;
                s_net_vall += dt;
            }
        } else {
            vTaskDelay(pdMS_TO_TICKS(4));   // 还没到点：短睡，别空转烧 CPU
        }
    }
    s_net_vrun = false;
    vTaskDelete(NULL);
}

static void video_net_run(net_play_ctx_t *c, char *err, size_t errlen)
{
    bool direct_ok = false;
    bool audio_ok = false;
    int shown = 0, eaten_total = 0, late_total = 0;
    int resume_count = 0;              // 断线续推成功次数（收尾日志要用）
    int64_t resume_wait_sum_ms = 0;    // 累计等待时长
    esp_err_t ret;

    // 清场：上一段的声音/显示/脚本先退干净
    if (eeui_port_video_active()) eeui_port_video_end();
    if (c->direct) {
        ret = eeui_port_video_direct_begin();
        if (ret == ESP_OK) {
            direct_ok = true;
        } else {
            ESP_LOGW(TAG, "网络播放: 直推模式不可用 (%d)，回退 LVGL 路径", (int)ret);
        }
    }
    if (!direct_ok) {
        ret = eeui_port_video_begin();
        if (ret != ESP_OK) {
            snprintf(err, errlen, "video_net=error:display %d", ret);
            return;
        }
    }

    s_net_dec = mp3_decoder_init();
    if (!s_net_dec) {
        snprintf(err, errlen, "video_net=error:audio dec");
        goto done;
    }
    s_net_channels = 1;
    s_net_info_frames = 0;
    s_net_bad_bytes = 0;
    s_net_pcm_fed = 0;
    s_net_apump_dead = false;

    if (audio_video_start() != ESP_OK) {
        audio_video_stop();
        snprintf(err, errlen, "video_net=error:audio");
        goto done;
    }
    audio_ok = true;
    keys_set_game_mode(true);
    keys_flush_events();
    power_manager_notify_user_activity();

    /* 弱信号下省电模式（MIN_MODEM）把吞吐压到一半以下，播放期间先关掉；
       结束（含异常）时恢复待机模式，不改变长期行为。 */
    extern void wifi_set_power_save(bool enable);
    wifi_set_power_save(false);
    {   /* #region debug-point ps-probe */
        wifi_ps_type_t ps = WIFI_PS_MIN_MODEM;
        esp_wifi_get_ps(&ps);
        ESP_LOGW(TAG, "推流开始: ps=%d(%s) rssi %d", (int)ps,
                 ps == WIFI_PS_NONE ? "NONE" : "非NONE!", wifi_get_rssi());
    }
    // #endregion
    // #region debug-point bypass-probe
    s_probe_stop = false;
    s_probe_last_fail = false;
    if (xTaskCreate(net_probe_task, "net_probe", 3072, NULL, 2, NULL) != pdPASS) {
        ESP_LOGW(TAG, "旁路探测任务创建失败");
    }
    // #endregion
    /* 推流期把应用层心跳门限收到 10s：WS"假在线"（双向静默、连接标志还是真）
       时不用等 network_timeout 读超时，10s 就判死链重连并由续推接管。
       同时 WS 库的 PING/PONG 探活（2s 一探、3s 等 PONG）也在同一时间窗兜底。
       原来定的 6s 太紧：服务端 ffmpeg 起播/容器重启后几秒内没帧可发，
       设备就每 8 秒（6s 门限 + ~2s 重连）踢一次链路，直播间形成重连风暴
       （服务器日志：connect → 8s → disconnect，连续成串）。 */
    websocket_set_keepalive_timeout_ms(NET_KEEPALIVE_MS);

    // 预缓冲：至少攒 1.5s 音频再起播，避免开头就断流
    int waited = 0;
    while (!s_video_stop && c->gen == s_video_gen) {
        if (net_a_avail() >= NET_PREBUFFER_BYTES) break;
        if (s_net_audio_eof && net_a_avail() == 0) break;         // 无音轨片源
        if (s_net_video_eof && (s_net_head - s_net_tail) > 0 &&
            net_a_avail() >= 1024) break;
        if (waited >= NET_PREBUFFER_TIMEOUT_MS) break;
        vTaskDelay(pdMS_TO_TICKS(20));
        waited += 20;
    }
    ESP_LOGI(TAG, "网络起播: fps=%u count=%u 预缓冲 %dms 音频 %uB 帧 %u/%u",
             (unsigned)s_net_fps, (unsigned)s_net_total, waited,
             (unsigned)net_a_avail(), (unsigned)(s_net_head - s_net_tail),
             (unsigned)NET_FRAME_SLOTS);

    const int bytes_per_ms = (SPK_SAMPLE_RATE / 1000) * (int)sizeof(int16_t);
    int64_t t_start = esp_timer_get_time();
    int64_t t_av0 = t_start;   // 音画对账日志的 5 秒节拍
    int64_t last_activity = t_start / 1000;
    int64_t stat_t0 = t_start;
    int stat_shown = 0, stat_late = 0;
    uint32_t stat_calls = 0, stat_fetch = 0, stat_vdrop = 0;
    int64_t sum_dec = 0, sum_wait = 0, sum_all = 0;
    uint32_t stat_idle0 = s_idle_ticks[0], stat_idle1 = s_idle_ticks[1];
    int stall_ms = 0;
    int link_lost_ms = 0;
    video_clock_t clk = {};
    /* 断线续推状态 */
    bool paused = false;
    int64_t pause_since_ms = 0;
    int paused_total_ms = 0;
    int pause_clock_ms = 0;
    uint32_t pause_rx = 0;
    int last_clock_ms = 0;
    /* 播放停滞看门狗：音频时钟不走 = 画面永远推不动（环再满也没用）。
       实测弱网下服务端反复超时/续推时会出现"环 24 帧、0 fps、target 不动"
       静默卡死，干等几分钟才被整机兜底重启，必须自己收尾。 */
    int best_clock_ms = -1;
    int64_t last_progress_ms = esp_timer_get_time() / 1000;
    /* 静默断流检测：链路上行/下行会"假在线"——WS 不报错，但数据完全不来了
       （实测 13~70 秒时随机出现，要等 network_timeout 15 秒才报 read(-1)）。
       这里 3 秒没收到任何帧就主动重建 WS，交给续推接着播。 */
    uint32_t last_rx_cnt = 0;
    int64_t last_rx_ms = esp_timer_get_time() / 1000;

    /* 视频消费独立任务（core1，优先级高于本循环），本任务只算目标帧号 */
    s_net_vrun = true;
    s_net_vshown = 0; s_net_veaten = 0; s_net_vlate = 0;
    s_net_vdec = 0; s_net_vwait = 0; s_net_vall = 0;
    s_net_vcalls = 0; s_net_vfetch = 0;
    bool vtask = true;
    if (xTaskCreatePinnedToCoreWithCaps(net_video_task, "net_video", 6144, NULL, 7, NULL, 1,
                                        BOARD_STACK_CAPS_AUDIO) != pdPASS) {
        vtask = false;
        s_net_vrun = false;
        ESP_LOGW(TAG, "视频消费任务创建失败，退回主循环内消费");
    }
    s_net_audio_run = true;
    s_net_audio_alive = false;
    if (xTaskCreatePinnedToCoreWithCaps(net_audio_task, "net_audio", 6144, c, 6, NULL, 0,
                                        BOARD_STACK_CAPS_AUDIO) != pdPASS) {
        ESP_LOGW(TAG, "音频喂数据任务创建失败，退回主循环内喂");
    }

    while (!s_video_stop && c->gen == s_video_gen) {
        /* 音频喂数据已挪到 net_audio_task（core0），这里只做解码+推屏 */

        int fps = (int)s_net_fps;
        if (fps < 1) fps = (int)c->fps;
        if (fps < 1) fps = 8;

        /* ---------------- 断线续推状态机 ----------------
           链路一断不急收尾：先把媒体时间轴钉住、音频停喂，等服务端在新通道
           上问一次"播到哪"（video_net_resume）再从那个 seq 接着推。窗口内
           恢复就原地续播——显示不拆、LVGL 不恢复、画面不重起。 */
        int64_t now_link_ms = esp_timer_get_time() / 1000;
        bool link_up = websocket_is_connected();
        if (link_up) link_lost_ms = 0;
        else link_lost_ms += NET_TICK_MS;

        if (s_net_rx != last_rx_cnt) {
            last_rx_cnt = s_net_rx;
            last_rx_ms = now_link_ms;
        }

        if (!paused && link_up && !s_net_video_eof && link_lost_ms == 0 &&
            now_link_ms - last_rx_ms >= (s_net_total == 0 ? 8000 : NET_SILENT_STALL_MS)) {
            /* WS 还"在线"但一段时间没收到任何帧：链路实际已死（实测 13~70 秒随机
               出现，要靠 15 秒读超时才报错，期间画面/音频全停）。点播主动重建
               连接走续推；直播没有续推语义，只收尾。
               直播门限放宽到 8 秒：服务端换画质/换码率会重拉 ffmpeg，
               实测起播和切档各有 3~5 秒完全不出帧，3 秒门限会把正常切档
               当成断流（实测起播 1 帧后就被判死退出）。 */
            if (s_net_total == 0) {
                /* 直播（总帧数为 0）没有"续推"这回事：服务端断流后不会补帧，
                   再空等 15 秒续推窗口只会变成"画面卡住、然后自己退出"。
                   直接收尾并报清楚原因，让上层决定是否重开一路直播。 */
                ESP_LOGW(TAG, "网络播放(直播): %lldms 无数据，直播不支持续推，直接收尾"
                              "（收帧 %u / 2000 消息 %u / WS 事件 %u）",
                         (long long)(now_link_ms - last_rx_ms),
                         (unsigned)s_net_rx, (unsigned)s_net_rx_msgs,
                         (unsigned)g_ws_event_cnt);
                snprintf(err, errlen, "video_net=error:link:live");
                break;
            }
            paused = true;
            pause_since_ms = now_link_ms;
            pause_clock_ms = last_clock_ms;
            pause_rx = s_net_rx;
            s_net_paused = true;
            /* 画面定格等续推：先抹掉右上角 OSD，别让旧帧率数字挂在屏上 */
            eeui_port_video_osd_clear();
            /* 等续推期间 heartbeat 门限恢复默认(45s)：这时服务端本来就该没数据，
               用 10s 门限会把"正在等续推"的正常空档当成死链，反复踢链路。 */
            websocket_set_keepalive_timeout_ms(0);
            ESP_LOGW(TAG, "网络播放: %lldms 无数据，主动重连走续推（已播 %d 帧 seq %u）",
                     (long long)(now_link_ms - last_rx_ms), shown, (unsigned)s_net_last_seq);
            /* 快路：旁路探测刚刚也不通 → 确认是空口数据通路假死，直接拆 WiFi 重新
               关联。实测静默本身只持续 13~60 秒，而"两次 TLS 握手失败"要白等 7 秒，
               重新关联后 3~9 秒通路就恢复；快路把这段等待省掉。
               探测仍通（服务端自己停流/换画质）时只重建 WS，不动 WiFi。 */
            if (s_probe_last_fail) {
                websocket_force_wifi_reassoc("视频 3s 无帧 + 旁路探测不通");
            }
            websocket_force_reconnect();
        }

        if (!paused && link_lost_ms >= NET_LINK_PAUSE_MS) {
            if (s_net_total == 0) {
                /* 直播断链：立刻收尾，别耗 15 秒续推窗口（直播没有续推语义）。 */
                ESP_LOGW(TAG, "网络播放(直播): 链路中断，直播不支持续推，直接收尾（已播 %d 帧 seq %u）",
                         shown, (unsigned)s_net_last_seq);
                snprintf(err, errlen, "video_net=error:link:live");
                break;
            }
            paused = true;
            pause_since_ms = now_link_ms;
            pause_clock_ms = last_clock_ms;
            pause_rx = s_net_rx;
            s_net_paused = true;          // 音频任务（core0）立即停喂
            eeui_port_video_osd_clear();  // 定格期间不挂旧帧率
            websocket_set_keepalive_timeout_ms(0);   // 等续推期间放宽心跳门限
            ESP_LOGW(TAG, "网络播放: 链路中断，暂停等待续推（窗口 %dms，已播 %d 帧 seq %u）",
                     NET_RESUME_WINDOW_MS, shown, (unsigned)s_net_last_seq);
        }
        if (paused && s_net_rx != pause_rx) {
            /* 服务端已在新通道上续推：按 seq 重建"音频字节 ↔ 媒体时间"映射 */
            int64_t waited_ms = now_link_ms - pause_since_ms;
            uint32_t at = s_net_armed ? s_net_armed_seq : net_next_seq();
            if (s_net_armed) {
                int64_t a_ms = (int64_t)at * 1000 / fps;
                s_net_clock_off = a_ms * bytes_per_ms - s_net_pcm_fed;
                s_net_armed = false;
            }
            /* 断链前收下的音频与服务端续推点不连续（服务端从 seq 对应位置
               重发），旧的全部丢掉，避免"先播旧的一秒再跳回去"。 */
            taskENTER_CRITICAL(&s_net_mux);
            s_net_a_head = 0;
            s_net_a_tail = 0;
            taskEXIT_CRITICAL(&s_net_mux);
            paused = false;
            s_net_paused = false;
            paused_total_ms += (int)waited_ms;
            resume_count++;
            resume_wait_sum_ms += waited_ms;
            /* 停滞看门狗基线必须跟着续推点重置：暂停期间音频本来就停喂，
               last_progress_ms 还停在断链前那一秒，恢复后立刻就被判成
               "音频时钟 N 秒未前进"直接收尾——实测续推恢复只活了 3ms。 */
            best_clock_ms = -1;
            last_progress_ms = now_link_ms;
            websocket_set_keepalive_timeout_ms(NET_KEEPALIVE_MS);   // 恢复推流期门限
            ESP_LOGW(TAG, "网络播放: 续推恢复，等待 %lldms，时间轴对齐到 seq %u"
                          "（时钟偏移 %lld 字节，累计等待 %lldms）",
                     (long long)waited_ms, (unsigned)at,
                     (long long)s_net_clock_off, (long long)resume_wait_sum_ms);
        }
        if (paused) {
            /* 等待期间：画面定格、音频停喂，只等续推帧或用户退出 */
            if (now_link_ms - pause_since_ms > NET_RESUME_WINDOW_MS) {
                ESP_LOGW(TAG, "网络播放: 断链 %lldms 未恢复，收尾（已播 %d 帧 seq %u）",
                         (long long)(now_link_ms - pause_since_ms), shown,
                         (unsigned)s_net_last_seq);
                snprintf(err, errlen, "video_net=error:link");
                break;
            }
            char kp = keys_poll_event();
            if (kp == 'b' || kp == 'l') {
                ESP_LOGI(TAG, "按键退出（续推等待中）");
                snprintf(err, errlen, "video_net=done:frames=%d/%u late=%d key",
                         shown, (unsigned)s_net_total, late_total);
                break;
            }
            if (now_link_ms - last_activity > 2000) {
                power_manager_notify_user_activity();
                last_activity = now_link_ms;
            }
            s_net_vtarget = (uint32_t)((int64_t)pause_clock_ms * fps / 1000);
            vTaskDelay(pdMS_TO_TICKS(NET_TICK_MS));
            continue;
        }

        int buffered_ms = audio_video_buffered_ms();
        int fed_ms = (int)((s_net_pcm_fed + s_net_clock_off) / bytes_per_ms);
        int played_ms = fed_ms - buffered_ms;
        if (played_ms < 0) played_ms = 0;
        /* 无音轨片源：没有音频时钟可跟，退回单调时钟按帧率推（扣掉暂停时长） */
        bool no_audio = s_net_audio_eof && s_net_pcm_fed == 0;
        if (no_audio) {
            played_ms = (int)((esp_timer_get_time() - t_start) / 1000) - paused_total_ms;
            if (played_ms < 0) played_ms = 0;
        }

        int clock_ms = video_clock_ms(&clk, played_ms);
        last_clock_ms = clock_ms;

        /* 时钟不走就是"声音断了"，画面再怎么收也推不动：12 秒没进展直接收尾，
           否则会静默定格好几分钟（实测弱网下出现过 4 分钟 0 fps）。 */
        if (clock_ms > best_clock_ms) {
            best_clock_ms = clock_ms;
            last_progress_ms = now_link_ms;
        } else if (now_link_ms - last_progress_ms > NET_STALL_LIMIT_MS) {
            ESP_LOGW(TAG, "网络播放: 音频时钟 %dms 未前进（已播 %d 帧 seq %u 环 %u 帧），收尾",
                     (int)(now_link_ms - last_progress_ms), shown,
                     (unsigned)s_net_last_seq, (unsigned)(s_net_head - s_net_tail));
            snprintf(err, errlen, "video_net=error:stall:clock=%d", clock_ms);
            break;
        }
        /* 取"离音频位置最近"的那一帧：帧 pts = seq*1000/fps，取 seq ≤ target 的最新帧
           本身就带半帧（5fps 下 100ms）的系统性滞后——实测音画差长期落在 -50~-110ms，
           看起来就是"声音比画面快半拍"。target 用「音频已播 + 半帧」而不是平滑时钟，
           正好把这一半帧补回来，偏差变成对称的 ±半帧。
           平滑时钟（clock_ms）继续用在看门狗/统计上，不再当取帧基准。 */
        int half_frame_ms = fps > 0 ? (500 / fps) : 0;
        int target = (int)((int64_t)(played_ms + half_frame_ms) * fps / 1000);
        if (target < 0) target = 0;

        bool shown_now = false;
        int du = 0, wu = 0;
        if (vtask) {
            /* 交给 net_video_task 消费：只发布目标帧号，本循环立刻回到统计/看门狗 */
            s_net_vtarget = (uint32_t)target;
            s_net_vdirect = direct_ok;
            shown = s_net_vshown;
            eaten_total = s_net_veaten;
            late_total = s_net_vlate;
        } else {
            int eaten = net_take_and_show((uint32_t)target, direct_ok, &shown_now, &du, &wu);
            if (eaten > 0) {
                eaten_total += eaten;
                late_total += eaten - 1;      // 同一次取帧里被跳过的是"来不及"的帧
                if (shown_now) {
                    shown++;
                    s_net_vshown++;
                    s_net_vdec += du;
                    s_net_vwait += wu;
                }
            }
        }

        // 断流判定：音频和视频环都空了、又还没收到结束标记，才算断流。
        // 不能只判音频——服务端异常退出时音频结束标记不会到，只判音频会
        // 永远"定格等待"，把设备卡在这条会话里（实测卡了 200 多秒）。
        bool starving = s_net_apump_dead ||
                        (net_a_avail() == 0 &&
                         !(s_net_video_eof && (s_net_head == s_net_tail)));
        if (starving) stall_ms += NET_TICK_MS;
        else stall_ms = 0;
        /* 音频泵死了就没有任何东西能再推动主时钟，多等只是定格，2 秒就收。 */
        int stall_limit = s_net_apump_dead ? 2000 : NET_STALL_LIMIT_MS;
        if (stall_ms > stall_limit) {
            ESP_LOGW(TAG, "网络播放: %s %dms，收尾（已播 %d 帧）",
                     s_net_apump_dead ? "音频泵已死" : "断流", stall_ms, shown);
            snprintf(err, errlen, s_net_apump_dead ? "video_net=error:audio"
                                                   : "video_net=error:stall");
            break;
        }

        // 链路掉了不再立刻收工：上面的断线续推状态机负责钉住时间轴并在
        // 新通道上续播，只有窗口用尽才按断链收尾。

        bool video_done = s_net_video_eof && (s_net_head == s_net_tail);
        bool audio_done = s_net_audio_eof && net_a_avail() == 0 &&
                          audio_video_stream_bytes() == 0;
        if (video_done && audio_done) {
            vTaskDelay(pdMS_TO_TICKS(VIDEO_END_DRAIN_MS));
            snprintf(err, errlen, "video_net=done:frames=%d/%u late=%d",
                     shown, (unsigned)s_net_total, late_total);
            break;
        }

        char k = keys_poll_event();
        if (k == 'b' || k == 'l') {
            ESP_LOGI(TAG, "按键退出");
            snprintf(err, errlen, "video_net=done:frames=%d/%u late=%d key",
                     shown, (unsigned)s_net_total, late_total);
            break;
        }

        int64_t now = esp_timer_get_time() / 1000;
        if (now - last_activity > 2000) {
            power_manager_notify_user_activity();
            last_activity = now;
        }

        int64_t stat_now = esp_timer_get_time();
        if (stat_now - stat_t0 >= 1000000) {
            int64_t dms = stat_now - stat_t0;
            /* 计数在 net_video_task 里累加，这里按"本秒增量"出统计 */
            int d_shown = s_net_vshown - stat_shown;
            int d_late = s_net_vlate - stat_late;
            int d_vdrop = (int)(s_net_vdrop - stat_vdrop);
            int64_t d_dec = s_net_vdec - sum_dec;
            int64_t d_wait = s_net_vwait - sum_wait;
            int64_t d_all = s_net_vall - sum_all;
            int fps_x10 = dms > 0 ? (int)((int64_t)d_shown * 10000000 / dms) : 0;
            /* 环里的帧号跟 target 差多少：seq 比 target 大说明帧到得早（在等时间轴），
               比 target 小说明来晚了（下次取帧会连跳）。这条能把"链路抖动"和
               "消费跟不上"直接分开。 */
            uint32_t depth = s_net_head - s_net_tail;
            uint32_t oseq = depth ? s_net_slots[s_net_tail % NET_FRAME_SLOTS].seq : 0;
            uint32_t nseq = depth ? s_net_slots[(s_net_head - 1) % NET_FRAME_SLOTS].seq : 0;
            uint32_t d_calls = s_net_vcalls - stat_calls;
            uint32_t d_fetch = s_net_vfetch - stat_fetch;
            /* 音画对账（每 5 秒一条，单独成行好抓）：音频已播毫秒 / 视频媒体时钟毫秒 /
               偏差毫秒（正=画面超前音频）/ 丢帧 / 跳帧。用于判断偏差是稳定还是随时间
               线性发散——发散说明两边时钟速率不一致，稳定说明只是固定偏置。 */
            if (stat_now - t_av0 >= 5000000) {
                t_av0 = stat_now;
                int vid_ms = s_net_fps
                                 ? (int)((int64_t)s_net_last_seq * 1000 / (int)s_net_fps)
                                 : 0;
                int abuf_ms = (int)(net_a_avail() * 1000 / (SPK_SAMPLE_RATE * 2));
                int diff_ms = vid_ms - played_ms;
                /* 偏差方向 + 音频缓冲写在最显眼的位置：现场一眼能分出"画面慢"
                   （dev 负值，多半是环满取到旧帧）和"音轨见底"（主时钟停走）。 */
                ESP_LOGW(TAG, "音画对账: 偏差 %+dms（%s）| 音频缓冲 %dms%s | 音频 %dms | "
                              "视频 %dms（目标约 %dms）| 丢帧 v%u/a%u | 跳帧 %d | 累计上屏 %d 帧",
                         diff_ms,
                         diff_ms > 150 ? "画面超前" : (diff_ms < -150 ? "画面落后" : "同步"),
                         abuf_ms, abuf_ms < 50 ? "（见底！音频主时钟会停走）" : "",
                         played_ms, vid_ms, clock_ms,
                         (unsigned)s_net_vdrop, (unsigned)s_net_adrop,
                         d_late, shown);
            }
            ESP_LOGI(TAG, "网络统计(%s): %d 帧/%dms = %d.%d fps | 解码均 %dms | 推屏均 %dms"
                          " | DMA等待均 %dms | target %d | 跳帧 %d | 音频缓冲 %ums | 缓冲 %ums"
                          " | 音画差 %dms | 时钟差 %dms | 丢帧 v%u/a%u | 坏字节 %d | 满槽取帧 %u 强制对齐 %u | 空闲 c0 %d%% c1 %d%%"
                          " | 环 %u 帧 seq %u..%u | 调 %u 取 %u | 收 %u/%u 事件 %u | 续推 %d 次 等 %lldms"
                          " | 音轨 %u 帧 eof%d | 堆 %uB PSRAM %uB"
                          " | rssi %d reconn %u",
                     direct_ok ? "直推" : "lv_image", d_shown, (int)(dms / 1000),
                     fps_x10 / 10, fps_x10 % 10,
                     d_shown ? (int)(d_dec / 1000 / d_shown) : 0,
                     d_shown ? (int)(d_all / 1000 / d_shown) : 0,
                     d_shown ? (int)(d_wait / 1000 / d_shown) : 0,
                     target, d_late,
                     (int)(net_a_avail() * 1000 / (SPK_SAMPLE_RATE * 2)),
                     buffered_ms,
                     /* 音画差 = 最后上屏帧的媒体时间 − 音频已播时长（正=画面超前）。
                        这是真正的 A/V 偏斜量：上面那个"时钟差"只是音频时钟的平滑误差，
                        看不出画面到底落后音频多少。 */
                     s_net_fps ? (int)((int64_t)s_net_last_seq * 1000 / (int)s_net_fps)
                                 - played_ms : 0,
                     clock_ms - played_ms,
                     (unsigned)s_net_vdrop, (unsigned)s_net_adrop, s_net_bad_bytes,
                     (unsigned)s_net_slot_races, (unsigned)s_net_force_align,
                     cpu_idle_pct(0, stat_idle0, dms / 1000),
                     cpu_idle_pct(1, stat_idle1, dms / 1000),
                     (unsigned)depth, (unsigned)oseq, (unsigned)nseq,
                     (unsigned)d_calls, (unsigned)d_fetch,
                     (unsigned)s_net_rx, (unsigned)s_net_rx_msgs,
                     (unsigned)g_ws_event_cnt,
                     resume_count, (long long)resume_wait_sum_ms,
                     (unsigned)s_net_info_frames, (int)s_net_audio_eof,
                     (unsigned)heap_caps_get_free_size(MALLOC_CAP_INTERNAL),
                     (unsigned)heap_caps_get_free_size(MALLOC_CAP_SPIRAM),
                     wifi_get_rssi(), (unsigned)wifi_get_reconnect_count());
            /* 画面 OSD：本秒的帧率/跳帧/丢帧直接喂给直推路径（不是直推时它自己忽略） */
            eeui_port_video_osd_feed(fps_x10,
                                     (uint32_t)(d_late < 0 ? 0 : d_late),
                                     (uint32_t)(d_vdrop < 0 ? 0 : d_vdrop));
            /* #region debug-point ps-probe
               省电模式实测值（不是"调用过设置"）：WIFI_PS_NONE=0。若某次打印非 0，
               说明射频在推流期进了睡眠，设备会周期性停回 ACK（服务端表现为 RTT 飙到
               几百 ms、cwnd 掉到 1、RTO 指数退避），这就是"45 秒后静默"的真因。 */
            if ((int64_t)(esp_timer_get_time() / 1000000) % 5 == 0) {
                static int64_t s_last_probe_s = -1;
                int64_t now_s = esp_timer_get_time() / 1000000;
                if (now_s != s_last_probe_s) {
                    s_last_probe_s = now_s;
                    wifi_ps_type_t ps = WIFI_PS_MIN_MODEM;
                    esp_wifi_get_ps(&ps);
                    ESP_LOGW(TAG, "探针: ps=%d(%s) 内部堆 %uB min %uB | 环 %u | rssi %d",
                             (int)ps, ps == WIFI_PS_NONE ? "NONE" : "非NONE!",
                             (unsigned)heap_caps_get_free_size(MALLOC_CAP_INTERNAL),
                             (unsigned)heap_caps_get_minimum_free_size(MALLOC_CAP_INTERNAL),
                             (unsigned)depth, wifi_get_rssi());
                }
            }
            // #endregion
            stat_idle0 = s_idle_ticks[0];
            stat_idle1 = s_idle_ticks[1];
            stat_t0 = stat_now;
            stat_shown = s_net_vshown;
            stat_late = s_net_vlate;
            stat_vdrop = s_net_vdrop;
            stat_calls = s_net_vcalls;
            stat_fetch = s_net_vfetch;
            sum_dec = s_net_vdec;
            sum_wait = s_net_vwait;
            sum_all = s_net_vall;
        }

        vTaskDelay(pdMS_TO_TICKS(NET_TICK_MS));
    }

    /* 先停消费任务再拆显示：它可能正在解码，直接 end 会踩到帧缓冲 */
    s_net_vrun = false;
    s_probe_stop = true;   // #region debug-point bypass-probe
    vTaskDelay(pdMS_TO_TICKS(60));
    shown = s_net_vshown;
    late_total = s_net_vlate;

    if (err[0] == '\0') {
        int64_t total_ms = (esp_timer_get_time() - t_start) / 1000;
        snprintf(err, errlen, "video_net=done:frames=%d/%u late=%d %dms",
                 shown, (unsigned)s_net_total, late_total, (int)total_ms);
    }

done:
    /* 先让音频喂数据任务收工，再释放解码器/停音频——否则它可能正拿着
       s_net_dec 在解码，收尾时被 free 掉就是野指针。 */
    s_net_audio_run = false;
    for (int i = 0; i < 60 && s_net_audio_alive; i++) {
        vTaskDelay(pdMS_TO_TICKS(5));
    }
    s_net_paused = false;
    s_net_armed = false;
    wifi_set_power_save(true);
    websocket_set_keepalive_timeout_ms(0);   // 恢复默认 45s 心跳门限
    if (audio_ok) audio_video_stop();
    if (s_net_dec) {
        mp3_decoder_free(s_net_dec);
        s_net_dec = NULL;
    }
    if (eeui_port_video_active()) eeui_port_video_end();
    keys_set_game_mode(false);
    keys_flush_events();
    power_manager_notify_user_activity();

    ESP_LOGI(TAG, "网络播放结束: 上屏 %d 帧 / 消费 %d / 跳帧 %d | 丢帧 v%u a%u | 坏字节 %d"
                  " | 满槽取帧 %u 强制对齐 %u | 续推 %d 次 等 %lldms",
             shown, eaten_total, late_total, (unsigned)s_net_vdrop,
             (unsigned)s_net_adrop, s_net_bad_bytes, (unsigned)s_net_slot_races,
             (unsigned)s_net_force_align,
             resume_count, (long long)resume_wait_sum_ms);
}

static void video_net_task(void *arg)
{
    net_play_ctx_t *c = (net_play_ctx_t *)arg;
    char err[128] = "";

    s_video_running = true;
    power_manager_notify_user_activity();
    cpu_idle_stats_init();
    game_mode_exit();
    lua_commands_stop();
    vTaskDelay(pdMS_TO_TICKS(120));

    video_net_run(c, err, sizeof(err));

    s_net_active = false;         // 之后的迟到帧直接丢
    s_video_running = false;
    if (err[0]) video_reply(err);
    free(c);
    vTaskDelete(NULL);
}

static esp_err_t cmd_video_net_play(cJSON *json)
{
    cJSON *req = json;
    cJSON *data = cJSON_GetObjectItem(json, "data");
    if (data && cJSON_IsString(data)) {
        req = cJSON_Parse(data->valuestring);
        if (!req) {
            video_reply("video_net=error:bad json");
            return ESP_OK;
        }
    }
    // 网络播放不读 SD，这里不判卡（片源全在服务端）
    int fps = 8;
    int count = 0;
    cJSON *jf = cJSON_GetObjectItem(req, "fps");
    if (cJSON_IsNumber(jf) && jf->valueint > 0) fps = jf->valueint;
    cJSON *jc = cJSON_GetObjectItem(req, "count");
    if (cJSON_IsNumber(jc) && jc->valueint > 0) count = jc->valueint;
    cJSON *jd = cJSON_GetObjectItem(req, "direct");
    bool direct = jd ? (cJSON_IsNumber(jd) ? jd->valueint != 0 : cJSON_IsTrue(jd)) : true;
    if (req != json) cJSON_Delete(req);

    if (fps < 1) fps = 1;
    if (fps > 30) fps = 30;

    if (!net_buffers_alloc()) {
        video_reply("video_net=error:no mem");
        return ESP_OK;
    }

    // 停掉上一段（SD 播放或上一次网络播放）并等它释放显示/音频：SD 任务可能
    // 正卡在一帧 DMA（最长 2s）里，给到 5s；等不及就靠服务端的重试兜底。
    if (s_video_running) {
        s_video_stop = true;
        for (int i = 0; i < 250 && s_video_running; i++) {
            vTaskDelay(pdMS_TO_TICKS(20));
        }
    }
    s_video_stop = false;
    s_video_gen++;

    // 复位收包侧状态（先关闸再改索引，避免收包任务往旧缓冲写）
    s_net_active = false;
    taskENTER_CRITICAL(&s_net_mux);
    s_net_head = 0;
    s_net_tail = 0;
    s_net_a_head = 0;
    s_net_a_tail = 0;
    s_net_fps = (uint32_t)fps;
    s_net_total = (uint32_t)count;
    s_net_video_eof = false;
    s_net_audio_eof = false;
    s_net_vdrop = 0;
    s_net_adrop = 0;
    s_net_rx = 0;
    s_net_crc_logged = 0;   // 每场重打前 20 帧对账
    s_net_last_seq = 0;
    s_net_clock_off = 0;
    s_net_armed = false;
    s_net_paused = false;
    taskEXIT_CRITICAL(&s_net_mux);

    net_play_ctx_t *c = (net_play_ctx_t *)calloc(1, sizeof(*c));
    if (!c) {
        video_reply("video_net=error:no mem");
        return ESP_OK;
    }
    c->fps = (uint32_t)fps;
    c->count = (uint32_t)count;
    c->direct = direct;
    c->gen = s_video_gen;

    s_video_running = true;       // 先占位，避免连发两条起两个任务
    s_net_active = true;          // 先开闸：回执一发服务端就开始推流
    TaskHandle_t task_handle = NULL;
    BaseType_t ok = xTaskCreatePinnedToCoreWithCaps(
        video_net_task, "video_net_task", 16384, c, 6, &task_handle,
        BOARD_TASK_CORE_1, BOARD_STACK_CAPS_AUDIO);
    if (ok != pdPASS) {
        s_video_running = false;
        s_net_active = false;
        free(c);
        video_reply("video_net=error:task");
        return ESP_OK;
    }
    video_reply("video_net=started");
    return ESP_OK;
}

/* 服务端断线重连后先问一句"你播到哪了"，再从这个 seq 继续推。
   设备侧只回位置，不改任何状态；真正的重对齐发生在第一帧重新到达时。 */
static esp_err_t cmd_video_net_resume(cJSON *json)
{
    (void)json;
    char buf[80];
    if (!s_net_active) {
        video_reply("video_net_resume=none");
        return ESP_OK;
    }
    uint32_t fps = s_net_fps ? s_net_fps : 1;
    uint32_t seq;
    if (s_net_paused) {
        /* 续推等待中：时间轴钉在环里第一个没上屏的 seq 上，第一帧到达后按它
           重对齐；服务端也从这个 seq 继续推。 */
        seq = net_next_seq();
        s_net_armed_seq = seq;
        s_net_armed = true;
    } else {
        /* 正常播放：只报"画面已经播到第几帧"（媒体时钟位置）。服务端拿它做
           闭环流控的基准——报环尾会让服务端按"我们缓冲到哪"抢跑，环一满就
           开始丢帧。 */
        seq = (uint32_t)((int64_t)net_played_ms() * fps / 1000) + 1;
    }
    snprintf(buf, sizeof(buf), "video_net_resume=seq=%u,fps=%u",
             (unsigned)seq, (unsigned)fps);
    video_reply(buf);
    /* 每秒都会有流控询问，用 debug 级别，别把串口刷满 */
    ESP_LOGD(TAG, "续推起点询问: seq=%u fps=%u paused=%d",
             (unsigned)seq, (unsigned)fps, (int)s_net_paused);
    return ESP_OK;
}

static void video_net_abort(void);   /* 定义在后面：SD 起播前关掉网络收流 */

static esp_err_t cmd_video_play(cJSON *json)
{
    if (!sdcard_is_mounted()) {
        video_reply("video_play=error:no sd");
        return ESP_OK;
    }
    /* CMD_DATA_JSON 的参数是**字符串**：服务端把 {"video":...} 序列化后塞进
       data 字段（与 sd_write 一致），handler 拿到的 json 是整条外层报文，
       直接在它上面取 video/audio 永远为 NULL。这里先解析 data；若 data 已
       是对象（历史/手工构造的报文）就直接用。 */
    cJSON *req = json;
    cJSON *data = cJSON_GetObjectItem(json, "data");
    if (data && cJSON_IsString(data)) {
        req = cJSON_Parse(data->valuestring);
        if (!req) {
            video_reply("video_play=error:bad json");
            return ESP_OK;
        }
    }
    const char *video = cJSON_GetStringValue(cJSON_GetObjectItem(req, "video"));
    const char *audio = cJSON_GetStringValue(cJSON_GetObjectItem(req, "audio"));
    bool paths_ok = path_ok(video) && path_ok(audio);
    if (!paths_ok) {
        ESP_LOGE(TAG, "参数不合法: video=%s audio=%s", video ? video : "(null)",
                 audio ? audio : "(null)");
        if (req != json) cJSON_Delete(req);
        video_reply("video_play=error:bad path");
        return ESP_OK;
    }

    // 停掉上一段并等它释放显示/音频
    if (s_video_running) {
        s_video_stop = true;
        for (int i = 0; i < 250 && s_video_running; i++) {
            vTaskDelay(pdMS_TO_TICKS(20));
        }
    }
    s_video_stop = false;
    s_video_gen++;

    /* 严格隔离：起播 SD 前先关掉网络收流，卡上播放期间不再收任何网络帧 */
    video_net_abort();

    video_play_ctx_t *ctx = (video_play_ctx_t *)calloc(1, sizeof(*ctx));
    if (!ctx) {
        if (req != json) cJSON_Delete(req);
        video_reply("video_play=error:no mem");
        return ESP_OK;
    }
    snprintf(ctx->video_path, sizeof(ctx->video_path), "%s", video);
    snprintf(ctx->audio_path, sizeof(ctx->audio_path), "%s", audio);
    /* direct：默认开。绕开 LVGL 直推帧（draw_bitmap 整帧），direct=0 走老的
       lv_image 合成路径，留给对照测试/回归用。
       bench：N>0 时脱离音频主时钟，按最大速度重复推 N 遍，只用于量硬件上限。 */
    cJSON *j_direct = cJSON_GetObjectItem(req, "direct");
    ctx->direct = j_direct ? (cJSON_IsNumber(j_direct) ? j_direct->valueint != 0
                                                       : cJSON_IsTrue(j_direct))
                           : true;
    cJSON *j_bench = cJSON_GetObjectItem(req, "bench");
    ctx->bench = (j_bench && cJSON_IsNumber(j_bench)) ? j_bench->valueint : 0;
    cJSON *j_stream = cJSON_GetObjectItem(req, "stream");
    ctx->stream = j_stream ? (cJSON_IsNumber(j_stream) ? j_stream->valueint != 0
                                                       : cJSON_IsTrue(j_stream))
                           : false;
    if (req != json) cJSON_Delete(req);   // 路径已拷贝，解析树可以释放
    ctx->gen = s_video_gen;

    s_video_running = true;   // 先占位，避免连续两条 play 并发起两个任务
    TaskHandle_t task_handle = NULL;
    BaseType_t ok = xTaskCreatePinnedToCoreWithCaps(
        video_task, "video_task", 16384, ctx, 6, &task_handle,
        BOARD_TASK_CORE_1, BOARD_STACK_CAPS_AUDIO);
    if (ok != pdPASS) {
        s_video_running = false;
        free(ctx);
        video_reply("video_play=error:task");
        return ESP_OK;
    }
    video_reply("video_play=started");
    return ESP_OK;
}

/* SD 模式起播前调用：把网络收流闸门彻底关掉、环清空。
   SD 和网络播放是两条互斥的路，谁也不许在对方跑着的时候往共享缓冲里写，
   否则"选了 SD 却还在收网络帧"就是混着播了。 */
static void video_net_abort(void)
{
    s_net_active = false;
    taskENTER_CRITICAL(&s_net_mux);
    s_net_head = 0;
    s_net_tail = 0;
    s_net_a_head = 0;
    s_net_a_tail = 0;
    s_net_video_eof = false;
    s_net_audio_eof = false;
    s_net_paused = false;
    s_net_armed = false;
    taskEXIT_CRITICAL(&s_net_mux);
}

static esp_err_t cmd_video_stop(cJSON *json)
{
    (void)json;
    s_video_stop = true;
    s_video_gen++;   // 让正在运行的任务立即失效
    video_reply("video_stop=ok");
    return ESP_OK;
}

void register_video_commands(void)
{
    static command_entry_t play_entry = {
        .type = "instruct", .command_id = "video_play",
        .handler = cmd_video_play, .description = "播放 SD 上带音轨的视频",
        .cap = CMD_CAP_TRUSTED, .data_kind = CMD_DATA_JSON,
        .resource = CMD_RES_DISPLAY,
    };
    static command_entry_t stop_entry = {
        .type = "instruct", .command_id = "video_stop",
        .handler = cmd_video_stop, .description = "停止视频播放",
        .cap = CMD_CAP_TRUSTED, .data_kind = CMD_DATA_NONE,
    };
    static command_entry_t net_entry = {
        .type = "instruct", .command_id = "video_net_play",
        .handler = cmd_video_net_play, .description = "网络边下边播（WS 推流，不落 SD）",
        .cap = CMD_CAP_TRUSTED, .data_kind = CMD_DATA_JSON,
        .resource = CMD_RES_DISPLAY,
    };
    static command_entry_t resume_entry = {
        .type = "instruct", .command_id = "video_net_resume",
        .handler = cmd_video_net_resume, .description = "断线续推：上报设备当前播放到的帧号",
        .cap = CMD_CAP_TRUSTED, .data_kind = CMD_DATA_NONE,
    };
    command_registry_add(&play_entry);
    command_registry_add(&stop_entry);
    command_registry_add(&net_entry);
    command_registry_add(&resume_entry);
}
