#include "config.h"
#include "board_compat.h"
#include "freertos/idf_additions.h"  /* xTaskCreatePinnedToCoreWithCaps / vTaskDeleteWithCaps */
#include <stdlib.h>
#include <math.h>
#include "driver/i2s_std.h"
#include "driver/gpio.h"
#include "freertos/stream_buffer.h"
#include "esp_timer.h"
#include "mp3_decoder_wrapper.h"
#if defined(AUDIO_SCHEME_ES8311)
#include "audio_codec/es8311.h"
#endif
#include "eeui_port.h"
#include "freertos/semphr.h"
#include "esp_heap_caps.h"
#include "bt_speaker.h"

// DMA 配置
#define SPK_DMA_DESC_NUM     24
#define SPK_DMA_FRAME_NUM    480

// 扬声器任务缓冲区大小（C3 无 PSRAM，缩小以通过初始化）
#ifdef CONFIG_IDF_TARGET_ESP32C3
#define SPK_OUT_BUF_SIZE     2304
#define SPK_READ_BUF_SIZE    1024
#define SPK_RESIDUAL_BUF_SIZE 2048
#else
#define SPK_OUT_BUF_SIZE     4608
#define SPK_READ_BUF_SIZE    2048
#define SPK_RESIDUAL_BUF_SIZE 4096
#endif

// 麦克风采集目标间隔：代码是 20ms（注释里长期写成 40ms，与实际不符）。
// 注意每个包是 32ms 音频，I2S 阻塞读本身就把节奏压到 ~32ms，这个下限只在
// 积压后突发补发时生效，不是稳态节奏。
#define MIC_TARGET_INTERVAL_US 20000
// 打断预缓冲回灌间隔：1KB/帧，比实时快 10 倍。回灌期间读不到 live 麦克风，
// 这段时间越长，交接窗里丢的现场语音越多（旧值 10ms 只有 3.2 倍实时，回灌
// 1.5 秒要 ~470ms，实测正好丢半句）。仍保持小帧，不重犯"大二进制帧撑爆 TCP"。
#define MIC_PREROLL_INTERVAL_MS 3

// 看门狗超时阈值（每5ms一次检查）
#define SPK_WATCHDOG_TIMEOUT_NORMAL 2000   // 10秒
#define SPK_WATCHDOG_TIMEOUT_FIRST  6000   // 30秒（首帧更宽容）
// WS 在线时对服务端断流的宽限上限：TTS 慢于播放时继续等（服务端会话超时会兜底），
// 超过这个时长才认定流死了。旧版 10s 把合成慢的长故事掐断（见 spk_task 看门狗注释）。
#define SPK_STARVE_GIVEUP_MS        60000

// 预缓冲：播放开始后等待流缓冲积累足够音频再开始解码，
// 吸收 TTS 首帧后生成间隙（"卡顿一下"）。64kbps 下 4KB ≈ 500ms。
#define SPK_PREBUFFER_BYTES      (4 * 1024)
#define SPK_PREBUFFER_TIMEOUT_MS 800

// 待播放缓冲（pending）：WebSocket 文本消息（play_audio）可能因 esp_websocket_client
// 的消息处理延迟晚于二进制音频帧到达，导致 s_spk_ing 仍为 false 时音频帧被丢弃。
// 该缓冲暂存这些提前到达的数据，play_audio 处理时补入播放流。
// C3 无 PSRAM，只能缩小（S3 用 64KB 缓冲音频帧提前到达；C3 实测服务器单帧
// 2.3~3.7KB，1KB 连一帧都装不下会丢弃首帧，4KB 至少容纳一帧）
#ifdef CONFIG_IDF_TARGET_ESP32C3
#define SPK_PENDING_MAX (4 * 1024)
#else
#define SPK_PENDING_MAX (64 * 1024)
#endif
static uint8_t *s_spk_pending_buf = NULL;
static size_t s_spk_pending_len = 0;

static const char *TAG = "audio";

static i2s_chan_handle_t s_mic_handle = NULL;
static i2s_chan_handle_t s_spk_handle = NULL;
static bool s_mic_running = false;

// TX 队列代际号。i2s_channel_disable() 对 TX 通道做 xQueueReset + curr_ptr/rw_pos 归零，
// 也就是把"已写入但还没发出"的样本整段丢弃（队列最多 24×480=720ms）。AEC 参考靠
// "第 N 个写入的样本 = 第 N 个发出的样本"这条账本对齐，队列一被冲掉账本就作废，
// 必须让 wakeup.c 重新起账，否则参考会长期错位几百 ms 且互相关搜不回来。
static volatile uint32_t s_spk_tx_epoch = 0;

/* 扬声器输出分流：蓝牙音箱连接中把 16k mono PCM 推给 A2DP 媒体流，
 * 否则写本地 I2S。音量缩放已在上游完成（s_vol_q15），两条路径音量一致。 */
static esp_err_t spk_out_write(const void *buf, size_t size, size_t *bytes_written, TickType_t ticks)
{
    if (bt_speaker_route_active()) {
        *bytes_written = size;
        return bt_speaker_push_pcm((const int16_t *)buf, size / sizeof(int16_t));
    }
    return i2s_channel_write(s_spk_handle, buf, size, bytes_written, ticks);
}

static esp_err_t spk_tx_on(void)
{
    esp_err_t err = i2s_channel_enable((i2s_chan_handle_t)s_spk_handle);
    s_spk_tx_epoch++;
    return err;
}

uint32_t audio_spk_tx_epoch(void)
{
    return s_spk_tx_epoch;
}

#if defined(AUDIO_SCHEME_ES8311)
// 起播灌队列（AEC 对齐的前提）：TX DMA 队列 12×240=2880 样本 = 180ms（见 wakeup.c chan_cfg）。
// auto_clear 下队列空时第一笔写入"即写即发"（发出延迟≈0），随后随队列填满漂到 180ms——
// 同一条声学路径每条流的发出延迟都不同（serial25：沿用上一条流的抽头四连败）。
// 每条流第一次真实写入前先把队列灌满静音，之后 spk_task 阻塞写维持队列全满，
// 发出延迟恒等于队列深度，AEC 的参考抽头才可能是常数。代价：每条流起播晚 180ms。
#define SPK_DMA_PRIME_SAMPLES (12 * 240)
#define SPK_DMA_PRIME_PIECE   240
static bool s_spk_dma_primed = false;
#endif

// MP3 解码器（使用原始 helix 解码，支持 MPEG 2.5）
static mp3_decoder_handle_t s_mp3_dec = NULL;

// 音频流缓冲区（StreamBuffer，和原版 Arduino 一致）
#define SPK_BUF_SIZE SPK_STREAM_BUF_SIZE
static StreamBufferHandle_t s_spk_stream = NULL;
static SemaphoreHandle_t s_audio_mutex = NULL;
static bool s_spk_running = false;
static volatile bool s_spk_ing = false;
static TaskHandle_t s_spk_task_handle = NULL;
static volatile bool s_spk_ready = false;
static volatile bool s_spk_wait_drain = false;
static volatile bool s_spk_need_reset = false;
static volatile bool s_spk_overflow = false;
static volatile bool s_spk_drain_done = false;
static volatile bool s_spk_reset_decoder_flag = false;  // 异步重置解码器标志
// 游戏音效占用扬声器时暂停"补静音"（补静音会占满 DMA 队列，导致音效延迟数百毫秒）
static volatile bool s_spk_silence_pause = false;
// 打断静音闩锁：VAD/唤醒词在播放中触发打断时置位，audio_spk_hard_stop() 解除。
// 作用：mute_now() 到 handle_wakeup 真正跑起来之间（实测最多 ~545ms），服务端
// 可能还有旧 TTS 的 play_audio 在路上；没有这个闩锁，那些包会把 audio_spk_play()
// 重新拉起来，刚静音又被播回去，用户听到的就是"打断后还冒出半句"。
static volatile bool s_spk_muted = false;
static int s_spk_frame_count = 0;  // 调试：解码帧计数
static int64_t s_last_i2s_write_us = 0;  // I2S 写入时间戳，用于检测写入间隔
static volatile bool s_spk_prebuffer = false;  // 预缓冲进行中（等待流缓冲积累足够音频）
static int64_t s_spk_prebuffer_start_ms = 0;   // 预缓冲开始时间戳（超时兜底）
#if defined(AUDIO_SCHEME_ES8311)
// 当前 I2S 硬件实际采样率（ES8311 方案，用于播放结束后恢复 16kHz 唤醒时钟）
static int s_i2s_clock_rate = 0;
#endif

// 音量控制（0.0 ~ 1.0），移植自 Arduino esp-ai 客户端的 volume 机制
// 在 PCM 16bit 采样写入 I2S 前乘以音量系数，不影响 MP3 解码
// 使用对数曲线映射（-40dB~0dB），使音量感知更线性：
//   volume=0.0 → gain=0（静音），volume=1.0 → gain=1.0（原音量）
// s_vol_q15 为预计算的 Q15 定点增益，避免播放热路径上的浮点运算
static float s_volume = 1.0f;
static int32_t s_vol_q15 = 32767;

// 麦克风采集任务
static TaskHandle_t s_mic_task_handle = NULL;

// ==================== 对讲（好友打电话）====================
// PCM 直通播放：扬声器不经过 MP3 解码，直接把对端 16kHz/16bit/mono 写入 I2S。
// 与 MP3 共用 s_spk_stream，但 spk_task 在 s_spk_pcm_mode 下走独立分支。
static volatile bool s_spk_pcm_mode = false;
// 对讲采集任务：从 wakeup 的 AFE 输出取 AEC 后 PCM，直接经 WS 发给服务端
static volatile bool s_intercom_mic_active = false;
static TaskHandle_t s_intercom_mic_task_handle = NULL;

// 初始化I2S麦克风（使用 wakeup 模块创建的共享句柄）
// I2S_NUM_0 只支持一个 RX 通道，必须与 WakeNet 共享
static esp_err_t init_mic(void)
{
    ESP_LOGI(TAG, "初始化I2S麦克风（共享 WakeNet 句柄）...");

    // 从 wakeup 模块获取已创建的 I2S 麦克风句柄
    s_mic_handle = (i2s_chan_handle_t)wakeup_get_mic_handle();
    if (s_mic_handle == NULL) {
        ESP_LOGE(TAG, "获取共享麦克风句柄失败（wakeup_init 未调用?）");
        return ESP_FAIL;
    }

    ESP_LOGI(TAG, "I2S麦克风初始化完成（共享句柄，%dHz）", MIC_SAMPLE_RATE);
    return ESP_OK;
}

// 初始化I2S喇叭
static esp_err_t init_spk(void)
{
    ESP_LOGI(TAG, "初始化I2S喇叭...");

#if defined(AUDIO_SCHEME_ES8311)
    // ES8311 全双工方案：PA 使能 + 复用 wakeup 创建的 TX handle
    int pa_pin = board_get_config()->es8311_cfg->pa_pin;
    if (pa_pin >= 0) {
        gpio_config_t pa_cfg = {
            .pin_bit_mask = 1ULL << pa_pin,
            .mode = GPIO_MODE_OUTPUT,
            .pull_up_en = GPIO_PULLUP_DISABLE,
            .pull_down_en = GPIO_PULLDOWN_DISABLE,
            .intr_type = GPIO_INTR_DISABLE,
        };
        gpio_config(&pa_cfg);
        gpio_set_level(pa_pin, 1);
        ESP_LOGI(TAG, "NS4150B 功放已使能 (PA=GPIO%d)", pa_pin);
    }

    // 复用 wakeup 模块创建的全双工 TX 通道
    // I2S 通道的创建、std 模式初始化、使能均在 wakeup_init() 中完成
    s_spk_handle = (i2s_chan_handle_t)wakeup_get_spk_handle();
    if (s_spk_handle == NULL) {
        ESP_LOGE(TAG, "获取共享扬声器 TX 句柄失败（wakeup_init 未调用?）");
        return ESP_FAIL;
    }
    ESP_LOGI(TAG, "I2S喇叭初始化完成（共享全双工 TX 句柄）");
    return ESP_OK;
#else
    // I2S 直连方案：创建独立的 I2S_NUM_1 通道
    i2s_chan_config_t chan_cfg = I2S_CHANNEL_DEFAULT_CONFIG(I2S_NUM_1, I2S_ROLE_MASTER);
    chan_cfg.auto_clear = true;
    chan_cfg.dma_desc_num = SPK_DMA_DESC_NUM;
    chan_cfg.dma_frame_num = SPK_DMA_FRAME_NUM;

    ESP_ERROR_CHECK(i2s_new_channel(&chan_cfg, &s_spk_handle, NULL));

    // ESP32-S3 (HW v2) 关键：MONO 模式必须用 I2S_STD_SLOT_BOTH
    // 只有 slot_mask=BOTH 时，HAL 才会启用 tx_mono+tx_chan_equal，硬件每帧只读 1 个采样并自动复制到 L+R
    // 如果用 I2S_STD_SLOT_LEFT，is_copy_mono=false，硬件每帧读 2 个采样，导致 2 倍速播放
    i2s_std_config_t std_cfg = {
        .clk_cfg = I2S_STD_CLK_DEFAULT_CONFIG(SPK_SAMPLE_RATE),
        .slot_cfg = {
            .data_bit_width = I2S_DATA_BIT_WIDTH_16BIT,
            .slot_mode = I2S_SLOT_MODE_MONO,
            .slot_mask = I2S_STD_SLOT_BOTH,
            .ws_width = I2S_DATA_BIT_WIDTH_16BIT,
            .ws_pol = false,
            .bit_shift = true,
            .left_align = false,
            .big_endian = false,
            .bit_order_lsb = false,
        },
        .gpio_cfg = {
            // I2S 直连方案：MAX98357 数字功放（板型引脚）
            .mclk = I2S_GPIO_UNUSED,
            .bclk = board_get_config()->spk_i2s_bck,
            .ws = board_get_config()->spk_i2s_ws,
            .dout = board_get_config()->spk_i2s_data,
            .din = I2S_GPIO_UNUSED,
            .invert_flags = {
                .mclk_inv = false,
                .bclk_inv = false,
                .ws_inv = false,
            },
        },
    };

    ESP_ERROR_CHECK(i2s_channel_init_std_mode(s_spk_handle, &std_cfg));
    ESP_ERROR_CHECK(spk_tx_on());

    ESP_LOGI(TAG, "I2S喇叭初始化完成");
    return ESP_OK;
#endif
}

#if defined(AUDIO_SCHEME_ES8311)
// Catmull-Rom 三次插值重采样到 16kHz
// 相比线性插值，三次插值有更好的抗混叠特性（滚降更陡），
// 显著降低 24k→16k 下采样时的高频混叠 → 消除"沙沙/嘶嘶"噪声。
// in: 源 PCM(16bit mono), in_samples: 源样本数, rate: 源采样率
// out: 输出缓冲, out_capacity: 输出样本容量；返回输出样本数
static int resample_to_16k(const short *in, int in_samples, int rate, short *out, int out_capacity)
{
    if (rate <= 0 || in_samples <= 0) return 0;
    if (rate == SPK_SAMPLE_RATE) {
        int n = in_samples < out_capacity ? in_samples : out_capacity;
        memcpy(out, in, (size_t)n * sizeof(short));
        return n;
    }
    int out_samples = (int)((int64_t)in_samples * SPK_SAMPLE_RATE / rate);
    if (out_samples > out_capacity) out_samples = out_capacity;
    if (out_samples < 1) return 0;

    const float step = (float)rate / (float)SPK_SAMPLE_RATE;  // 源样本/输出样本
    for (int i = 0; i < out_samples; i++) {
        float pos = (float)i * step;
        int idx = (int)pos;
        float frac = pos - (float)idx;

        /* Catmull-Rom 需要相邻 4 点：in[idx-1], in[idx], in[idx+1], in[idx+2] */
        int i0 = idx - 1;
        int i1 = idx;
        int i2 = idx + 1;
        int i3 = idx + 2;
        if (i0 < 0) i0 = 0;
        if (i3 >= in_samples) i3 = in_samples - 1;
        if (i2 >= in_samples) i2 = in_samples - 1;

        float y0 = in[i0];
        float y1 = in[i1];
        float y2 = in[i2];
        float y3 = in[i3];

        /* Catmull-Rom 三次插值 */
        float c0 = y1;
        float c1 = 0.5f * (y2 - y0);
        float c2 = y0 - 2.5f * y1 + 2.0f * y2 - 0.5f * y3;
        float c3 = 0.5f * (y3 - y0) + 1.5f * (y1 - y2);

        float sample = c0 + c1 * frac + c2 * frac * frac + c3 * frac * frac * frac;

        /* 限制到 16bit 范围，防止溢出削波 */
        if (sample > 32767.0f) sample = 32767.0f;
        if (sample < -32768.0f) sample = -32768.0f;
        out[i] = (short)sample;
    }
    return out_samples;
}

// ES8311 方案：切换 I2S 采样率并同步 ES8311 内部时钟分频
// MCLK 倍率按 coeff 表匹配：512 优先（16k→8.192MHz），无匹配回退 256（标准 MCLK 全覆盖）
// 时序关键：必须先 i2s_channel_enable（MCLK 稳定输出新频率）再写 ES8311 coeff，
// 否则 ES8311 时钟管理器在 MCLK 停止时写入可能不生效 → DAC 时钟错乱 → 播放杂音
static esp_err_t spk_switch_es8311_clock(int rate)
{
    i2s_std_clk_config_t clk_cfg = I2S_STD_CLK_DEFAULT_CONFIG(rate);
    if (es8311_check_clock((uint32_t)rate * 512, (uint32_t)rate)) {
        clk_cfg.mclk_multiple = I2S_MCLK_MULTIPLE_512;
    } else {
        clk_cfg.mclk_multiple = I2S_MCLK_MULTIPLE_256;
    }
    i2s_channel_disable(s_spk_handle);
    esp_err_t err = i2s_channel_reconfig_std_clock(s_spk_handle, &clk_cfg);
    spk_tx_on();   // 先使能，让 MCLK 输出新频率
    if (err != ESP_OK) {
        ESP_LOGW(TAG, "I2S时钟重配失败: %s", esp_err_to_name(err));
        return err;
    }
    // MCLK 稳定后切换 ES8311 内部时钟分频
    // ES8311 未初始化时跳过 I2C 操作（软重启后芯片不响应）
    if (!es8311_is_initialized()) {
        ESP_LOGW(TAG, "ES8311 未初始化，跳过时钟切换");
        s_i2s_clock_rate = rate;
        return ESP_OK;  // I2S 时钟已切换，ES8311 部分跳过
    }
    err = es8311_set_sample_rate((uint32_t)rate);
    if (err != ESP_OK) {
        ESP_LOGW(TAG, "ES8311 采样率切换失败: %s", esp_err_to_name(err));
        return err;
    }
    // 重新执行上电/解静音序列，确保 DAC 正常输出
    es8311_power_up();
    s_i2s_clock_rate = rate;
    ESP_LOGI(TAG, "I2S+ES8311 时钟重配: %dHz", rate);
    return ESP_OK;
}

// ES8311 方案：播放结束后恢复 16kHz（唤醒词检测依赖 RX 时钟）
static void spk_restore_es8311_clock(void)
{
    if (s_i2s_clock_rate == 0 || s_i2s_clock_rate == SPK_SAMPLE_RATE) {
        return;
    }
    if (spk_switch_es8311_clock(SPK_SAMPLE_RATE) != ESP_OK) {
        ESP_LOGW(TAG, "恢复 16kHz 时钟失败");
    }
}
#endif

// 扬声器链路"真正播完"的判定：数据写进 I2S TX DMA 不等于出声结束，
// 队列里剩下的样本还要播完（这就是 client_out_audio_over 早报的根因：
// 旧代码只看"流缓冲空了"，服务端收到回执时喇叭里还有声音）。
// 队列深度按硬件配置折算成时长：
//   ES8311 全双工：wakeup.c 12(desc) × 240(frame) 样本 @16kHz = 180ms
//   I2S 直连：     SPK_DMA_DESC_NUM × SPK_DMA_FRAME_NUM @24kHz = 480ms
// 多留 60ms 余量：分片写入时队列不一定满（实际剩余 ≤ 队列深度），
// 再加上任务调度/解码抖动，宁可晚报几十毫秒，也不要早报。
#if defined(AUDIO_SCHEME_ES8311)
#define SPK_DMA_DEPTH_MS          180
#else
#define SPK_DMA_DEPTH_MS          480
#endif
#define SPK_DMA_DRAIN_MARGIN_MS   60
// 蓝牙 A2DP 链路自带更深且不受本地 DMA 时钟约束，按 500ms 估
#define SPK_BT_DRAIN_MS           500

static bool spk_i2s_hw_drained(void)
{
    int64_t last_us = s_last_i2s_write_us;
    if (last_us <= 0) {
        return true;   // 本次播放从未写过 I2S（无声音可播），视为已排空
    }
    int64_t need_ms = (bt_speaker_route_active() ? SPK_BT_DRAIN_MS
                                                 : SPK_DMA_DEPTH_MS) + SPK_DMA_DRAIN_MARGIN_MS;
    int64_t elapsed_ms = (esp_timer_get_time() - last_us) / 1000;
    return elapsed_ms >= need_ms;
}

// 确保 MP3 解码器已分配（延迟分配，C3 内存优化）
// helix 解码器结构约 45KB（8 块独立 malloc），启动阶段不分配，
// 首次播放时才申请，避免与 WebSocket/音频初始化抢堆。
// 返回 false 表示分配失败（堆不足），调用方应放弃本段音频。
static bool ensure_mp3_decoder(void)
{
    if (s_mp3_dec) return true;
    s_mp3_dec = mp3_decoder_init();
    if (s_mp3_dec == NULL) {
        ESP_LOGW(TAG, "MP3解码器分配失败（剩余堆: %d bytes）",
                 (int)heap_caps_get_free_size(MALLOC_CAP_INTERNAL | MALLOC_CAP_8BIT));
        return false;
    }
    ESP_LOGI(TAG, "MP3解码器已分配（首次播放延迟分配）");
    return true;
}

// 喇叭播放任务 - 阻塞式 I2S 写入，自然限速解码循环
// i2s_channel_write 阻塞直到 DMA 有空间，解码速率自然匹配播放速率
// 不需要 pcm_pending，不会丢数据，不会卡顿
static void spk_task(void *arg)
{
    ESP_LOGI(TAG, "音频播放任务启动");
    s_spk_ready = true;
#if defined(AUDIO_SCHEME_ES8311)
    // ES8311 全双工：TX/RX 已在 wakeup_init 以 16kHz/512× 配置并 enable
    s_i2s_clock_rate = SPK_SAMPLE_RATE;
#endif

    // 播放缓冲 PSRAM 优先（board_malloc_audio 失败自动退内部 RAM）：
    // S31 内部 RAM 运行期仅 ~20KB，蓝牙 ACL 挂着时再被 BT 栈挤压，
    // WiFi 帧分配（m f null）与 TLS 握手都会失败。这 5 块合计 ~15KB，
    // 全是 CPU 访问缓冲（i2s_channel_write 会拷入 DMA），放 PSRAM 无副作用
    short *pcm_buffer = (short *)board_malloc_audio(SPK_OUT_BUF_SIZE);
    uint8_t *i2s_buffer = (uint8_t *)board_malloc_audio(SPK_OUT_BUF_SIZE);
    uint8_t *read_buf = (uint8_t *)board_malloc_audio(SPK_READ_BUF_SIZE);
    uint8_t *residual_buf = (uint8_t *)board_malloc_audio(SPK_RESIDUAL_BUF_SIZE);
#if defined(AUDIO_SCHEME_ES8311)
    short *resample_buf = (short *)board_malloc_audio(SPK_OUT_BUF_SIZE);  // 软件重采样缓冲（非16k音频→16k）
#endif
    int residual_len = 0;
    int i2s_rate = 0;
    int no_data_count = 0;  // 连续无数据计数（每次 20ms），用于看门狗超时
    int64_t s_spk_starve_ms = 0;  // 看门狗触发期间的累计断流时长（WS 在线时宽限的上限）
    int64_t total_written = 0;  // 本次播放累计写入 I2S 的字节数（诊断用）

    if (!pcm_buffer || !i2s_buffer || !read_buf || !residual_buf
#if defined(AUDIO_SCHEME_ES8311)
        || !resample_buf
#endif
    ) {
        ESP_LOGE(TAG, "分配缓冲区失败，剩余堆: %d bytes",
                 (int)heap_caps_get_free_size(MALLOC_CAP_INTERNAL | MALLOC_CAP_8BIT));
        free(pcm_buffer); free(i2s_buffer); free(read_buf); free(residual_buf);
#if defined(AUDIO_SCHEME_ES8311)
        free(resample_buf);
#endif
        vTaskDeleteWithCaps(NULL);  /* 配合 xTaskCreatePinnedToCoreWithCaps 释放 PSRAM 栈 */
        return;
    }

    while (s_spk_running) {
        if (s_spk_need_reset) {
            s_spk_need_reset = false;
            s_spk_overflow = false;
            residual_len = 0;
            i2s_rate = 0;              // 重置采样率，确保下一帧重新设置
#if defined(AUDIO_SCHEME_ES8311)
            spk_restore_es8311_clock();  // 若上一段播放用了非 16kHz，先恢复唤醒时钟
#endif
            s_spk_frame_count = 0;     // 重置帧计数，使淡入生效
            s_spk_reset_decoder_flag = false;
            s_last_i2s_write_us = 0;   // 重置 I2S 写入计时
            no_data_count = 0;         // 重置看门狗计数，新播放会话不应继承旧计数
            s_spk_starve_ms = 0;       // 同上：断流累计计时也归零
#if defined(AUDIO_SCHEME_ES8311)
            s_spk_dma_primed = false;  // 新流起播前重新灌满 DMA 队列（AEC 发出延迟恒定）
#endif
            // 诊断：打印本次播放实际写入 I2S 的数据量，用于区分"数据没进 I2S"还是"功放/喇叭无声"
            if (total_written > 0) {
                ESP_LOGD(TAG, "本次播放结束: 解码 %d 帧, 共写入 I2S %lld bytes (约 %.0f ms)",
                         s_spk_frame_count, (long long)total_written,
                         (double)total_written * 1000.0 / 2.0 / (double)SPK_SAMPLE_RATE);
                total_written = 0;
            }
            // 打断场景（语音/按钮中断）：disable/enable I2S 清空 DMA 缓冲，
            // 让音频立即停止，避免旧数据继续播放 ~480ms。
            // 正常播放结束时不走此路径（s_spk_ing 为 false 时 spk_task 不会进 reset），
            // 仅 audio_spk_hard_stop() 触发硬重置时 s_spk_ing=false + s_spk_need_reset=true
            // 同时成立，此时 spk_task 已停止写入新数据，安全地清空 DMA。
            // 清空后立即 enable，新的 audio_spk_play() 写入时 DMA 已空。
            if (!s_spk_ing) {
                i2s_channel_disable(s_spk_handle);
                spk_tx_on();
                ESP_LOGD(TAG, "I2S DMA 已清空（打断场景）");
            }
            // 不再 xStreamBufferReset：audio_spk_play() 已清过，这里再清会丢失期间到达的数据
            // 解码器延迟分配：释放旧实例，下一段音频首次解码时再申请（C3 省内存）
            if (s_mp3_dec) { mp3_decoder_free(s_mp3_dec); s_mp3_dec = NULL; }
        }

        // ==================== 对讲 PCM 直通 ====================
        // 对端声音是已解码的 16kHz/16bit/mono PCM：不猜 MP3 帧头、不做预缓冲，
        // 取到即写 I2S，并按 AEC 对齐要求分片推送参考信号。
        if (s_spk_pcm_mode && s_spk_ing) {
            size_t pcm_got = xStreamBufferReceive(s_spk_stream, read_buf,
                                                  SPK_READ_BUF_SIZE, pdMS_TO_TICKS(20));
            if (pcm_got == 0) {
#if defined(AUDIO_SCHEME_ES8311)
                // 断流补静音：维持 TX DMA 队列深度恒定，AEC 参考账本不漂移
                static int16_t intercom_silence[SPK_DMA_PRIME_PIECE];
                size_t sw = 0;
                if (!s_spk_silence_pause &&
                    i2s_channel_write(s_spk_handle, intercom_silence,
                                      sizeof(intercom_silence), &sw,
                                      pdMS_TO_TICKS(20)) == ESP_OK) {
                    wakeup_spk_ref_push(intercom_silence, SPK_DMA_PRIME_PIECE);
                    s_spk_dma_primed = true;
                }
#endif
                continue;
            }

            int pcm_samples = (int)(pcm_got / sizeof(int16_t));
            if (s_vol_q15 < 32767) {
                for (int i = 0; i < pcm_samples; i++) {
                    int32_t s = (int32_t)((int16_t *)read_buf)[i];
                    ((int16_t *)read_buf)[i] = (int16_t)((s * s_vol_q15) >> 15);
                }
            }

            size_t off = 0;
            while (off < pcm_got && s_spk_pcm_mode) {
                size_t piece = pcm_got - off;
                if (piece > 768) piece = 768;
                size_t written = 0;
                if (spk_out_write(read_buf + off, piece,
                                  &written, pdMS_TO_TICKS(200)) != ESP_OK) {
                    break;
                }
#if defined(AUDIO_SCHEME_ES8311)
                wakeup_spk_ref_push((const int16_t *)(read_buf + off),
                                    (int)(written / sizeof(int16_t)));
#endif
                off += written;
            }
            power_manager_notify_output();
            continue;
        }

        if (!s_spk_ing) {
            // 如果正在等待 drain 但播放已停止（play_audio 被忽略或无音频数据），
            // 立即完成 drain，防止 drain_check_timer 永远等待
            if (s_spk_wait_drain) {
                ESP_LOGI(TAG, "播放已停止但 drain 等待中，立即完成 drain");
                s_spk_wait_drain = false;
                s_spk_drain_done = true;
            }
            uint8_t drain_tmp[512];
            while (xStreamBufferReceive(s_spk_stream, drain_tmp, sizeof(drain_tmp), 0) > 0) {}
            i2s_rate = 0;
            residual_len = 0;
#if defined(AUDIO_SCHEME_ES8311)
            spk_restore_es8311_clock();
#endif
            vTaskDelay(pdMS_TO_TICKS(10));
            continue;
        }

        // 预缓冲：等待流缓冲积累足够音频再开始解码，吸收 TTS 首帧后生成间隙
        // （"卡顿一下"）。收到结束帧(02/03)或超时则提前开始，避免短回复延迟过长。
        if (s_spk_prebuffer) {
            size_t avail = (s_spk_stream) ? xStreamBufferBytesAvailable(s_spk_stream) : 0;
            if (avail >= SPK_PREBUFFER_BYTES || s_spk_wait_drain) {
                s_spk_prebuffer = false;
                ESP_LOGI(TAG, "预缓冲完成: %d bytes", (int)avail);
            } else {
                if (s_spk_prebuffer_start_ms == 0) s_spk_prebuffer_start_ms = esp_timer_get_time() / 1000;
                if (esp_timer_get_time() / 1000 - s_spk_prebuffer_start_ms >= SPK_PREBUFFER_TIMEOUT_MS) {
                    s_spk_prebuffer = false;
                    ESP_LOGI(TAG, "预缓冲超时，直接开始播放: %d bytes", (int)avail);
                } else {
                    vTaskDelay(pdMS_TO_TICKS(10));
                    continue;
                }
            }
        }

        // 从 StreamBuffer 读一块数据（5ms 超时，减少 DMA 欠载风险）
        size_t got = xStreamBufferReceive(s_spk_stream, read_buf, SPK_READ_BUF_SIZE, pdMS_TO_TICKS(5));

        // 看门狗：长时间没收到数据且不在等待 drain。分两种情况处理：
        // - WebSocket 已断 / 累计断流超上限：强制停止播放并通知服务端（防永远卡死）。
        // - WebSocket 还在：多半是服务端 TTS 合成慢于播放（长故事合成仅 ~0.5x 实时率），
        //   继续保持播放状态等下一包。旧版 10s 直接掐掉并上报完成，服务端收到
        //   client_out_audio_over 时 pipeline 还在跑，把故事整条取消（2026-10-24 20:57
        //   事故：讲到一半停了 + "5s 无有效语音"结束会话）。服务端有自己的会话超时兜底，
        //   设备端不会和服务端互相永远等。
        if (got > 0 || residual_len > 0) {
            no_data_count = 0;
            s_spk_starve_ms = 0;
        } else {
            no_data_count++;
            int timeout_threshold = (s_spk_frame_count > 0) ? SPK_WATCHDOG_TIMEOUT_NORMAL : SPK_WATCHDOG_TIMEOUT_FIRST;  // 10s 或 30s
            if (!s_spk_wait_drain && no_data_count > timeout_threshold) {
                no_data_count = 0;
                s_spk_starve_ms += timeout_threshold * 5;
                if (websocket_is_connected() && s_spk_starve_ms < SPK_STARVE_GIVEUP_MS) {
                    ESP_LOGW(TAG, "播放断流 %lldms（WS 在线，等服务端继续推流，帧#%d）",
                             (long long)s_spk_starve_ms, s_spk_frame_count);
                } else {
                    ESP_LOGW(TAG, "看门狗超时：%d秒无数据(帧#%d)，强制停止播放",
                             timeout_threshold * 5 / 1000, s_spk_frame_count);
                    s_spk_ing = false;
                    s_spk_drain_done = true;  // 防止 drain 定时器继续等待
                    i2s_rate = 0;
                    residual_len = 0;
                    s_spk_starve_ms = 0;
                    // 通知服务端音频播放异常终止（websocket.c 组装完整格式，
                    // 含 session_id/tts_task_id，服务端才能正确配对会话）
                    websocket_notify_playback_failed();
                    continue;
                }
            }
        }

        // drain 无进展保护：drain 等待期间若数据"卡死"（MP3 残留数据解不出、
        // 无新数据且无消费）持续 3 秒，强制完成 drain。
        // 背景：唤醒音频帧丢失/损坏时 residual 残留，drain 完成条件
        // （residual_len == 0）永不满足，而看门狗在 wait_drain 时被禁用，
        // 设备 10 秒静默 → 服务器 "Wake audio wait timeout" 放弃会话 → "唤醒没反应"。
        // 原理：正常播放时 stream/residual 状态持续变化（数据被消费/补充），
        // 状态不变才累计超时，不会误杀正常长音频。
        static TickType_t s_drain_stall_tick = 0;
        static size_t s_drain_stall_state = 0;
        if (s_spk_wait_drain) {
            size_t stream_bytes = xStreamBufferBytesAvailable(s_spk_stream);
            size_t state = (size_t)(residual_len << 16) | (stream_bytes & 0xFFFF);
            if (got > 0 || state != s_drain_stall_state) {
                s_drain_stall_state = state;
                s_drain_stall_tick = xTaskGetTickCount();  // 有进展，重置计时
            } else if ((xTaskGetTickCount() - s_drain_stall_tick) * portTICK_PERIOD_MS > 3000) {
                // 3 秒内 stream/residual 状态完全没变：解码卡死，强制完成
                ESP_LOGW(TAG, "drain 等待 3 秒无进展 (residual=%d, stream=%d)，强制完成播放",
                         residual_len, (int)stream_bytes);
                s_drain_stall_tick = 0;
                s_drain_stall_state = 0;
                s_spk_wait_drain = false;
                s_spk_ing = false;
                s_spk_drain_done = true;
                if (s_mp3_dec) { mp3_decoder_free(s_mp3_dec); s_mp3_dec = NULL; }
                continue;
            }
        } else {
            s_drain_stall_tick = 0;
            s_drain_stall_state = 0;
        }

        // drain 检查：必须在 continue 之前，否则 StreamBuffer 空时永远到不了
        // 必须同时检查待播放缓冲为空，否则 play_audio 晚到时先到的音频会被误判为已完成
        // 不检查 residual_len：流空后残留 MP3 是"缺后续帧无法解码"的尾部字节（流式
        // 分块常以不完整帧结尾），播放已完成，继续等待只会触发下方 3s stall 保护，
        // 造成"播完停顿 3 秒"才进入下一轮。
        size_t pending_now = 0;
        if (s_audio_mutex) xSemaphoreTake(s_audio_mutex, portMAX_DELAY);
        pending_now = s_spk_pending_len;
        if (s_audio_mutex) xSemaphoreGive(s_audio_mutex);
        if (s_spk_wait_drain && xStreamBufferBytesAvailable(s_spk_stream) == 0 && got == 0 && pending_now == 0) {
            // 流缓冲空了，但最后一块 PCM 还在 I2S TX DMA 队列里排队。
            // 必须等硬件把这部分播完才置 drain_done（= 上报 client_out_audio_over），
            // 否则服务端以为这页已经念完，提前推进/翻页，用户听到的就是"页面被掐断"。
            // 等待期间若有新数据到达（audio_spk_write 会清 wait_drain / 流里来数据），
            // 本循环下一轮重新判断，回到正常播放流程。
            if (!spk_i2s_hw_drained()) {
                vTaskDelay(pdMS_TO_TICKS(20));
                continue;
            }
            s_spk_wait_drain = false;
            s_spk_ing = false;
            s_spk_drain_done = true;
            // 通知板级扩展组件（extras）：音频自然播放结束
            board_extra_broadcast_event(BOARD_EVENT_AUDIO_STOP, NULL);
            // 播放自然结束：释放 MP3 解码器（~45KB）还给堆，
            // 供 wakeup_resume() 重建 WakeNet 实例使用（C3 内存优化）
            if (s_mp3_dec) {
                mp3_decoder_free(s_mp3_dec);
                s_mp3_dec = NULL;
                ESP_LOGI(TAG, "播放结束，MP3解码器已释放 (剩余堆: %d bytes)",
                         (int)heap_caps_get_free_size(MALLOC_CAP_INTERNAL | MALLOC_CAP_8BIT));
            }
            continue;
        }

        // 【断流补静音：AEC 对齐的生命线】服务端 TTS 合成慢于播放时（长故事实测
        // ~0.5x 实时率），流缓冲会周期性抽干。旧行为是空转 continue，让 TX DMA
        // 队列排空（实测队列掉到 0~100ms，正常 124~160ms）——发出延迟随队列深度
        // 漂移、发出账本失准、参考帧全灭（诊断"有效0帧"）、滞后锁不稳、本底学不到，
        // VAD 打断整链瘫痪（实测用户喊了 5 秒才触发，正常音量完全无响应）。
        // 改为向 DMA 补写静音：队列保持全满，"发出位置 = 写入位置 - 队列深度"恒
        // 成立，参考与扬声器实际出声（TTS 突发 + 静音间隙）逐样本一致。
        // 静音同样推进参考环账本；no_data_count 已在上方看门狗处累计，语义不变。
        if (got == 0 && residual_len == 0) {
#if defined(AUDIO_SCHEME_ES8311)
            if (!s_spk_wait_drain && !s_spk_silence_pause) {
                static int16_t silence_fill[SPK_DMA_PRIME_PIECE];   // BSS 清零 = 数字静音
                size_t w = 0;
                if (i2s_channel_write(s_spk_handle, silence_fill, sizeof(silence_fill),
                                      &w, pdMS_TO_TICKS(20)) == ESP_OK) {
                    wakeup_spk_ref_push(silence_fill, SPK_DMA_PRIME_PIECE);
                    s_spk_dma_primed = true;   // 队列已被静音维持全满，起播灌注无需再做
                }
            }
#endif
            continue;
        }

        // 在拼接数据前检查重置标志，避免旧 residual 被解码产生杂音
        // 注意：只重置解码器和残留数据，不能清 I2S DMA！
        // 清 DMA 会打断正在播放的音频，产生约 480ms 静音间隙（"卡"）
        // 旧句子的 PCM 数据在 DMA 中是正常的，让它自然播完
        if (s_spk_reset_decoder_flag) {
            s_spk_reset_decoder_flag = false;
            if (s_mp3_dec) { mp3_decoder_free(s_mp3_dec); s_mp3_dec = NULL; }
            residual_len = 0;
            i2s_rate = 0;           // 重置采样率，新句子首帧重新设置
            s_spk_frame_count = 0;  // 重置帧计数，使淡入生效
            // 不 continue，继续处理新数据
        }

        // 拼接残留数据 + 新数据
        uint8_t *decode_buf;
        int decode_len;
        if (residual_len > 0 && got > 0) {
            int total = residual_len + (int)got;
            if (total > SPK_RESIDUAL_BUF_SIZE) {
                residual_len = 0;
                decode_buf = read_buf;
                decode_len = (int)got;
            } else {
                memcpy(residual_buf + residual_len, read_buf, got);
                decode_buf = residual_buf;
                decode_len = total;
            }
        } else if (residual_len > 0) {
            decode_buf = residual_buf;
            decode_len = residual_len;
        } else {
            decode_buf = read_buf;
            decode_len = (int)got;
        }

        // 解码循环
        uint8_t *ptr = decode_buf;
        int bytes_left = decode_len;
        bool clear_residual = false;

        while (bytes_left > 0 && s_spk_ing && !s_spk_need_reset) {
            // 兜底检查：如果外层漏掉了 flag（理论上不会发生）
            if (s_spk_reset_decoder_flag) {
                s_spk_reset_decoder_flag = false;
                if (s_mp3_dec) { mp3_decoder_free(s_mp3_dec); s_mp3_dec = NULL; }
                residual_len = 0;
                i2s_rate = 0;
                s_spk_frame_count = 0;
                clear_residual = true;
                break;
            }

            // MP3 解码器延迟分配：首次解码前确保已申请（C3 内存优化）
            if (!ensure_mp3_decoder()) {
                // 堆不足无法分配解码器：放弃本次播放（限流日志），
                // 播放停止后 drain 定时器会向服务端发送 over，下次 play_audio 重试
                static uint32_t s_dec_oom_cnt = 0;
                if ((s_dec_oom_cnt++ % 20) == 0) {
                    ESP_LOGW(TAG, "MP3解码器分配失败(堆不足) 第%u次，停止本次播放", s_dec_oom_cnt);
                }
                s_spk_ing = false;
                s_spk_drain_done = true;
                residual_len = 0;
                break;
            }

            int sync_off = mp3_decoder_find_sync(ptr, bytes_left);
            if (sync_off < 0) break;
            if (sync_off > 0) {
                ptr += sync_off;
                bytes_left -= sync_off;
            }
            if (bytes_left < 4) break;

            uint8_t *dec_ptr = ptr;
            int dec_left = bytes_left;
            int out_samps = 0;
            int ret = mp3_decoder_decode_frame(s_mp3_dec, &dec_ptr, &dec_left, pcm_buffer, &out_samps);

            if (ret == 0 && out_samps > 0) {
                mp3_decoder_info_t info;
                mp3_decoder_get_info(s_mp3_dec, &info);

                // 采样率处理：
                // - i2s_rate == 0：首帧，设置采样率并配置 I2S
                // - i2s_rate != 0 且不匹配：真实跳变（如 24000↔44100）重配 I2S 时钟
                //   忽略小幅振荡（如 24000→48000→24000 的解码器误判）
                if (i2s_rate == 0) {
#if defined(AUDIO_SCHEME_ES8311)
                    // ES8311 方案：I2S 硬件固定 16kHz（与唤醒/收音共用，避免运行期切时钟把 ES8311 搞乱），
                    // 非 16kHz 音频（如服务端 24kHz TTS）在写入前软件重采样到 16kHz
                    i2s_rate = SPK_SAMPLE_RATE;
                    ESP_LOGD(TAG, "首帧: 音频 %dHz/%dch, ES8311 固定 %dHz 播放(软件重采样)",
                             info.sample_rate, info.channels, SPK_SAMPLE_RATE);
#else
                    i2s_rate = info.sample_rate;
                    ESP_LOGD(TAG, "设置I2S采样率: %dHz, 声道: %d, 码率: %d, 解码输出: %d samps",
                             i2s_rate, info.channels, info.bitrate, out_samps);
                    // 首帧：先 disable 再重配 I2S 硬件时钟，再 enable
                    i2s_channel_disable(s_spk_handle);
                    i2s_std_clk_config_t clk_cfg = I2S_STD_CLK_DEFAULT_CONFIG(i2s_rate);
                    esp_err_t err = i2s_channel_reconfig_std_clock(s_spk_handle, &clk_cfg);
                    if (err == ESP_OK) {
                        spk_tx_on();
                        ESP_LOGD(TAG, "I2S时钟重配成功: %dHz", i2s_rate);
                    } else {
                        spk_tx_on();
                        ESP_LOGW(TAG, "I2S时钟重配失败: %s", esp_err_to_name(err));
                    }
#endif
                } else if (info.sample_rate != i2s_rate) {
#if defined(AUDIO_SCHEME_ES8311)
                    // ES8311 方案：硬件固定 16k，采样率变化由软件重采样处理，不重配硬件时钟
                    if (info.sample_rate >= 8000 && info.sample_rate <= 48000) {
                        ESP_LOGD(TAG, "采样率变化: %dHz, 软件重采样到 16kHz", info.sample_rate);
                    } else {
                        ESP_LOGW(TAG, "忽略异常采样率: %dHz", info.sample_rate);
                    }
#else
                    // 大幅跳变 → 真实采样率变化（如 TTS 24000 → 音乐 44100），重配 I2S
                    int old_rate = i2s_rate;
                    if (info.sample_rate >= 8000 && info.sample_rate <= 48000 &&
                        abs(info.sample_rate - old_rate) >= 10000) {
                        ESP_LOGD(TAG, "采样率大幅变化: %d -> %d，重配I2S时钟", old_rate, info.sample_rate);
                        i2s_channel_disable(s_spk_handle);
                        i2s_std_clk_config_t clk_cfg = I2S_STD_CLK_DEFAULT_CONFIG(info.sample_rate);
                        esp_err_t err = i2s_channel_reconfig_std_clock(s_spk_handle, &clk_cfg);
                        if (err == ESP_OK) {
                            spk_tx_on();
                            i2s_rate = info.sample_rate;
                            ESP_LOGD(TAG, "I2S时钟重配成功: %dHz", i2s_rate);
                        } else {
                            spk_tx_on();
                            ESP_LOGW(TAG, "I2S时钟重配失败: %s", esp_err_to_name(err));
                        }
                    } else {
                        ESP_LOGW(TAG, "忽略采样率跳变: %d -> %d (差值过小/非法值)", i2s_rate, info.sample_rate);
                    }
#endif
                }

                // 始终写入 PCM 数据（即使采样率不匹配也只影响 1 帧 24ms，比重配 I2S 中断小得多）
                {
                    int bytes = 0;
                    if (info.channels == 2) {
                        int num_samps = out_samps / 2;
                        int max_samps = SPK_OUT_BUF_SIZE / sizeof(short);
                        if (num_samps > max_samps) num_samps = max_samps;
                        // 立体声→单声道：取 (L+R)/2 平均，保留两声道内容。
                        // 仅取左声道会丢失右声道信息（音乐尤其明显），平均不会削波。
                        for (int i = 0; i < num_samps; i++) {
                            int32_t l = pcm_buffer[i * 2];
                            int32_t r = pcm_buffer[i * 2 + 1];
                            ((short*)i2s_buffer)[i] = (short)((l + r) >> 1);
                        }
                        bytes = num_samps * sizeof(short);
                    } else {
                        bytes = out_samps * sizeof(short);
                        if (bytes > SPK_OUT_BUF_SIZE) bytes = SPK_OUT_BUF_SIZE;
                        memcpy(i2s_buffer, pcm_buffer, bytes);
                    }

#if defined(AUDIO_SCHEME_ES8311)
                    // 软件重采样：非 16kHz → 16kHz（保持音调；ES8311 硬件固定 16k，绝不运行期切时钟）
                    if (info.sample_rate != SPK_SAMPLE_RATE && info.sample_rate >= 8000 && info.sample_rate <= 48000) {
                        int in_samps = bytes / (int)sizeof(short);
                        int out_samps = resample_to_16k((const short *)i2s_buffer, in_samps,
                                                        info.sample_rate, resample_buf,
                                                        SPK_OUT_BUF_SIZE / (int)sizeof(short));
                        if (out_samps > 0) {
                            memcpy(i2s_buffer, resample_buf, (size_t)out_samps * sizeof(short));
                            bytes = out_samps * (int)sizeof(short);
                        }
                    }
#endif

                    // 调试日志
                    s_spk_frame_count++;
                    if (s_spk_frame_count <= 3 || s_spk_frame_count % 50 == 0) {
                        ESP_LOGD(TAG, "解码帧#%d: ch=%d, out_samps=%d, pcm_bytes=%d",
                                 s_spk_frame_count, info.channels, out_samps, bytes);
                    }
                    // 诊断：统计整个播放会话的 PCM 峰值（含所有帧，区分解码静音 vs 真实音频）
                    {
                        static int16_t s_spk_session_peak = 0;
                        static uint32_t s_spk_session_frames = 0;
                        int ns = bytes / (int)sizeof(short);
                        for (int i = 0; i < ns; i++) {
                            int16_t v = ((short*)i2s_buffer)[i];
                            if (v < 0) v = -v;
                            if (v > s_spk_session_peak) s_spk_session_peak = v;
                        }
                        s_spk_session_frames++;
                        if (s_spk_session_frames % 100 == 0) {
                            ESP_LOGD(TAG, "[SPK诊断] rate=%dHz ch=%d bitrate=%dkbps 累计%d帧 pcm_peak=%d",
                                     info.sample_rate, info.channels, info.bitrate,
                                     s_spk_session_frames, s_spk_session_peak);
                        }
                    }

                    // 前4帧做淡入，防止音频起始爆音(click/pop)
                    // 24kHz 下每帧 24ms，4帧 = 96ms 渐进淡入
                    if (s_spk_frame_count <= 4) {
                        int num_samples = bytes / sizeof(short);
                        for (int i = 0; i < num_samples; i++) {
                            int32_t sample = (int32_t)((short*)i2s_buffer)[i];
                            // 全局进度: 0 → 1.0，跨4帧平滑过渡
                            // frame 1: 0.000 → 0.250, frame 2: 0.250 → 0.500
                            // frame 3: 0.500 → 0.750, frame 4: 0.750 → 1.000
                            int32_t fade_start = ((int32_t)(s_spk_frame_count - 1) * 16384) / 4;
                            int32_t fade_end = ((int32_t)s_spk_frame_count * 16384) / 4;
                            int32_t fade = fade_start + (fade_end - fade_start) * (int32_t)i / num_samples;
                            ((short*)i2s_buffer)[i] = (short)((sample * fade) >> 14);
                        }
                    }

                    // 应用音量系数（对数曲线预计算，定点运算无浮点开销）
                    // s_vol_q15 在 audio_set_volume 中预计算，int32_t 原子读取无需加锁
                    if (s_vol_q15 < 32767) {
                        int num_samples = bytes / sizeof(short);
                        for (int i = 0; i < num_samples; i++) {
                            int32_t sample = (int32_t)((short*)i2s_buffer)[i];
                            ((short*)i2s_buffer)[i] = (short)((sample * s_vol_q15) >> 15);
                        }
                    }

#if defined(AUDIO_SCHEME_ES8311)
                    // 起播灌满 TX DMA 队列：发出延迟从"随起播相位漂移"变成常数 180ms
                    // （见 SPK_DMA_PRIME_SAMPLES 定义处）。静音同样推进参考环，
                    // 发出账本 W/E 的口径与真实写入完全一致。
                    if (!s_spk_dma_primed) {
                        static int16_t prime_zeros[SPK_DMA_PRIME_PIECE];   // BSS 清零 = 数字静音
                        s_spk_dma_primed = true;
                        for (int i = 0; i < SPK_DMA_PRIME_SAMPLES / SPK_DMA_PRIME_PIECE; i++) {
                            size_t w = 0;
                            if (i2s_channel_write(s_spk_handle, prime_zeros, sizeof(prime_zeros),
                                                  &w, pdMS_TO_TICKS(100)) != ESP_OK) {
                                ESP_LOGW(TAG, "起播灌 DMA 队列失败，本条流 AEC 发出延迟可能漂移");
                                break;
                            }
                            wakeup_spk_ref_push(prime_zeros, SPK_DMA_PRIME_PIECE);
                        }
                    }
#endif
                    // 阻塞写入 I2S：等 DMA 有空间再写，自然限速
                    // 【AEC 对齐要求】TX DMA 队列 12×240=180ms（见 wakeup.c chan_cfg），
                    // 必须按 ≤768 字节（384 样本 = 24ms）分片写入，写一片推一片参考信号。
                    // 若整块写入（MP3 帧 1152 样本 / 网络帧 3KB+），块首样本的参考要等
                    // 整块写完才入队，参考-回声错位近百 ms，超出 AEC 滤波窗（32ms）。
                    size_t written = 0;
                    // 诊断：检测 I2S 写入间隔，超过 30ms 说明 DMA 可能欠载
                    int64_t now_us = esp_timer_get_time();
                    if (s_last_i2s_write_us > 0) {
                        int64_t gap_ms = (now_us - s_last_i2s_write_us) / 1000;
                        if (gap_ms > 30) {
                            ESP_LOGW(TAG, "I2S 写入间隔: %lldms (帧#%d, 可能欠载)", gap_ms, s_spk_frame_count);
                        }
                    }
                    size_t piece_off = 0;
                    int64_t frame_written = 0;
                    bool wr_failed = false;
                    while (piece_off < bytes) {
                        size_t piece = bytes - piece_off;
                        if (piece > 768) piece = 768;
                        esp_err_t wr = spk_out_write(i2s_buffer + piece_off, piece,
                                                     &written, pdMS_TO_TICKS(2000));
                        if (wr != ESP_OK) {
                            ESP_LOGW(TAG, "I2S write timeout/error: %s", esp_err_to_name(wr));
                            wr_failed = true;
                            break;
                        }
#if defined(AUDIO_SCHEME_ES8311) && !defined(CONFIG_IDF_TARGET_ESP32C3)
                        // AEC 参考信号：把最终写入扬声器的 16kHz 单声道数据喂给唤醒模块
                        // （ES8311 方案硬件固定 16kHz，含重采样后的 24k TTS/音乐；
                        //   AEC 用它消除麦克风信号中设备自己的声音 → TTS 播放中实时打断）
                        wakeup_spk_ref_push((const int16_t *)(i2s_buffer + piece_off),
                                            (int)(written / sizeof(int16_t)));
#endif
                        piece_off += written;
                        frame_written += (int64_t)written;
                    }
                    if (wr_failed) {
                        // 仍推进解码位置，避免重复解码同一帧导致死循环
                        ptr = dec_ptr;
                        bytes_left = dec_left;
                        continue;
                    }
                    s_last_i2s_write_us = esp_timer_get_time();
                    total_written += frame_written;
                    // 功耗管理：刷新输出活动时间戳，防止空闲超时关闭 PA
                    power_manager_notify_output();
                }
                ptr = dec_ptr;
                bytes_left = dec_left;
            } else if (ret == -1 || ret == -2) {
                break;
            } else {
                ptr += 2;
                bytes_left -= 2;
            }
        }

        // 保存未消费的残留数据
        if (clear_residual) {
            residual_len = 0;
        } else if (bytes_left > 0 && bytes_left <= SPK_RESIDUAL_BUF_SIZE) {
            memmove(residual_buf, ptr, bytes_left);
            residual_len = bytes_left;
        } else {
            residual_len = 0;
        }
    }

    free(pcm_buffer);
    free(i2s_buffer);
    free(read_buf);
    free(residual_buf);
#if defined(AUDIO_SCHEME_ES8311)
    free(resample_buf);
#endif
    s_spk_task_handle = NULL;
    vTaskDeleteWithCaps(NULL);  /* 配合 xTaskCreatePinnedToCoreWithCaps 释放 PSRAM 栈 */
}

// 麦克风采集任务
static void mic_task(void *arg)
{
    // 使用较小的 chunk 避免大二进制帧导致 WebSocket 断开
    #define MIC_CHUNK_SIZE 1024  // 32ms @ 16kHz 16bit mono
    uint8_t *buffer = malloc(MIC_CHUNK_SIZE);
    if (buffer == NULL) {
        ESP_LOGE(TAG, "分配音频缓冲区失败");
        s_mic_running = false;  // 必须清除，否则 audio_mic_start 误判"已在运行"导致 ASR 无声
        s_mic_task_handle = NULL;
        vTaskDelete(NULL);
        return;
    }

    // 等待 WakeNet 完全暂停，避免 I2S 句柄竞争
    int wait_count = 0;
    while (!wakeup_is_paused() && s_mic_running) {
        vTaskDelay(pdMS_TO_TICKS(10));
        wait_count++;
        if (wait_count > 100) {  // 最多等 1 秒
            ESP_LOGE(TAG, "麦克风: 等待 WakeNet 暂停超时，放弃本次采集");
            free(buffer);
            s_mic_running = false;
            s_mic_task_handle = NULL;
            vTaskDelete(NULL);
            return;
        }
    }

    size_t bytes_read = 0;
    int fail_count = 0;
    // 采集统计：iat_start 后服务端"无有效语音"时，靠这行判断是"没人说话"
    // 还是"麦克风没数据/发送失败"（两种情况的修法完全不同）
    int sent_frames = 0, loud_frames = 0, mic_peak = 0;
    // 动态节流：匹配音频实时采样率，避免突发发送填满 TCP 缓冲区
    // 1024 bytes @ 16kHz 16bit mono = 32ms 音频
    // 目标间隔 40ms（80% 实时率），给 WiFi 半双工留出接收 ACK 的时间窗口
    int64_t cycle_start = esp_timer_get_time();
    const int64_t target_interval_us = MIC_TARGET_INTERVAL_US;  // 20ms（见定义处说明）

    // ── 打断预缓冲回灌 ──
    // 打断触发到开麦之间差了 0.4~0.5 秒，而用户那句话早就在说了：判据本身要攒满
    // 一个能量窗才敢确认"这不是自家回声"。不把这 2.5 秒补发出去，服务端收到的
    // 就只是打断之后的静音（实测采集统计"人声帧 0"→"5s 无有效语音"）。
    // 只有 VAD 实时打断会话取得到内容，正常唤醒/普通采集一律返回 0。
    {
        int preroll_samples = 0;
        while (s_mic_running && websocket_is_connected()) {
            int n = wakeup_preroll_take((int16_t *)buffer, MIC_CHUNK_SIZE / (int)sizeof(int16_t));
            if (n <= 0) break;
            bytes_read = (size_t)(n * sizeof(int16_t));
            if (websocket_send_binary(buffer, bytes_read) != ESP_OK) {
                ESP_LOGW(TAG, "麦克风: 预缓冲回灌发送失败，剩余部分丢弃");
                break;
            }
            preroll_samples += n;
            sent_frames++;
            // 预缓冲也要进统计，否则"人声帧 0"会一直误导下一轮判断
            const int16_t *pcm = (const int16_t *)buffer;
            int peak = 0;
            for (int i = 0; i < n; i++) {
                int v = pcm[i] < 0 ? -pcm[i] : pcm[i];
                if (v > peak) peak = v;
            }
            if (peak > mic_peak) mic_peak = peak;
            if (peak >= 2000) loud_frames++;
            vTaskDelay(pdMS_TO_TICKS(MIC_PREROLL_INTERVAL_MS));  // 小帧快发：别把 TCP 灌爆
        }
        if (preroll_samples > 0) {
            ESP_LOGI(TAG, "打断预缓冲已回灌: %d 样本(约 %dms)", preroll_samples, preroll_samples / 16);
        }
        // 回灌期间没有读 live 麦克风，RX DMA 里积的正是这段时间的现场语音
        // （扬声器已在触发瞬间静音，这段是纯人声），和刚回灌的尾段首尾相接。
        // 这里不限速地补发出去：留在 DMA 里等主循环按 20ms 节流慢慢读，只会让
        // ASR 的音频时间线越拖越远（旧实现 3.2× 回灌时这段直接溢出丢失）。
        // 注意不是丢弃——这些样本 afe_task 已经停止读取，不在预缓冲里。
        {
            size_t caught = 0, cbytes = 0;
            int guard = 0;
            while (s_mic_running && websocket_is_connected() && guard++ < 32
                   && i2s_channel_read(s_mic_handle, buffer, MIC_CHUNK_SIZE, &cbytes, 0) == ESP_OK
                   && cbytes > 0) {
                if (websocket_send_binary(buffer, cbytes) != ESP_OK) break;
                caught += cbytes;
                sent_frames++;
                // 与主循环同口径的采集统计
                const int16_t *pcm = (const int16_t *)buffer;
                int n = (int)(cbytes / sizeof(int16_t));
                int peak = 0;
                for (int i = 0; i < n; i++) {
                    int v = pcm[i] < 0 ? -pcm[i] : pcm[i];
                    if (v > peak) peak = v;
                }
                if (peak > mic_peak) mic_peak = peak;
                if (peak >= 2000) loud_frames++;
            }
            if (caught > 0) {
                ESP_LOGW(TAG, "回灌后补发 RX 积压: %d 字节(约 %dms)", (int)caught, (int)(caught / 32));
            }
        }
    }

    while (s_mic_running) {
        esp_err_t ret = i2s_channel_read(s_mic_handle, buffer, MIC_CHUNK_SIZE, &bytes_read, pdMS_TO_TICKS(100));
        if (ret == ESP_OK && bytes_read > 0 && s_mic_running) {
            // 发送前再次检查连接状态（避免竞态条件）
            if (!websocket_is_connected()) {
                ESP_LOGW(TAG, "麦克风: WebSocket 未连接，停止采集");
                break;
            }
            esp_err_t send_ret = websocket_send_binary(buffer, bytes_read);
            if (send_ret != ESP_OK) {
                fail_count++;
                if (fail_count >= 3) {
                    ESP_LOGW(TAG, "麦克风: 连续 %d 次发送失败，停止采集", fail_count);
                    break;
                }
            } else {
                fail_count = 0;  // 成功则重置计数
                sent_frames++;
                const int16_t *pcm = (const int16_t *)buffer;
                int n = (int)(bytes_read / sizeof(int16_t));
                int peak = 0;
                for (int i = 0; i < n; i++) {
                    int v = pcm[i] < 0 ? -pcm[i] : pcm[i];
                    if (v > peak) peak = v;
                }
                if (peak > mic_peak) mic_peak = peak;
                if (peak >= 2000) loud_frames++;   // 约 -34dBFS，算"有人声"的一帧
            }
            // 动态节流：确保发送间隔 >= 40ms，给 WiFi 留出接收 TCP ACK 的窗口
            int64_t elapsed_us = esp_timer_get_time() - cycle_start;
            if (elapsed_us < target_interval_us) {
                vTaskDelay(pdMS_TO_TICKS((target_interval_us - elapsed_us) / 1000));
            }
            cycle_start = esp_timer_get_time();
        }
    }

    ESP_LOGI(TAG, "采集统计: 已发 %d 帧(约 %dms 音频), 人声帧 %d, 峰值 %d, 发送失败 %d",
             sent_frames, sent_frames * 32, loud_frames, mic_peak, fail_count);
    free(buffer);
    s_mic_running = false;  // 任务退出前必须清除，否则下一轮 iat_start 误判"已在运行"导致 ASR 无声
    s_mic_task_handle = NULL;
    vTaskDelete(NULL);
}

esp_err_t audio_init(void)
{
    ESP_LOGI(TAG, "初始化音频系统...");

    // 创建音频流缓冲区（类似原版 BufferRTOS）
    // xStreamBufferCreate 走 pvPortMalloc → MALLOC_CAP_INTERNAL|MALLOC_CAP_8BIT，
    // 50KB 强制从内部 RAM 分配，内部 RAM 碎片化时最大块 < 50KB 会分配失败
    // （增大 DMA 缓冲后已复现）。改用 xStreamBufferCreateWithCaps 优先 PSRAM，
    // 释放 50KB 内部 RAM；无 PSRAM（C3）回退内部 RAM。
#if defined(CONFIG_SPIRAM)
    s_spk_stream = xStreamBufferCreateWithCaps(SPK_BUF_SIZE, 1, MALLOC_CAP_SPIRAM | MALLOC_CAP_8BIT);
    if (s_spk_stream == NULL) {
        ESP_LOGW(TAG, "PSRAM 创建音频流缓冲区失败，回退内部 RAM");
        s_spk_stream = xStreamBufferCreate(SPK_BUF_SIZE, 1);
    }
#else
    s_spk_stream = xStreamBufferCreate(SPK_BUF_SIZE, 1);
#endif
    if (s_spk_stream == NULL) {
        ESP_LOGE(TAG, "创建音频流缓冲区失败 (需 %d 字节)，剩余堆: %d bytes",
                 (int)SPK_BUF_SIZE, (int)heap_caps_get_free_size(MALLOC_CAP_INTERNAL | MALLOC_CAP_8BIT));
        return ESP_FAIL;
    }

    // 创建音频互斥锁
    s_audio_mutex = xSemaphoreCreateMutex();
    if (s_audio_mutex == NULL) {
        ESP_LOGE(TAG, "创建音频互斥锁失败");
        vStreamBufferDelete(s_spk_stream);
        s_spk_stream = NULL;
        return ESP_FAIL;
    }

    // 分配待播放缓冲（优先 PSRAM，避免占用紧张的内部 RAM）
    s_spk_pending_buf = board_malloc_audio(SPK_PENDING_MAX);
    if (s_spk_pending_buf == NULL) {
        ESP_LOGW(TAG, "PSRAM 分配待播放缓冲失败，尝试内部 RAM");
        s_spk_pending_buf = malloc(SPK_PENDING_MAX);
    }
    if (s_spk_pending_buf == NULL) {
        ESP_LOGW(TAG, "待播放缓冲分配失败，音频帧提前到达时将退化为丢弃");
    } else {
        s_spk_pending_len = 0;
    }

    esp_err_t ret = init_mic();
    if (ret != ESP_OK) {
        goto cleanup;
    }

    ret = init_spk();
    if (ret != ESP_OK) {
        goto cleanup;
    }

    // MP3 解码器不在启动时分配（~45KB，延迟到首次播放，见 ensure_mp3_decoder）
    ESP_LOGI(TAG, "MP3解码器延迟分配（首次播放时申请）");

    // 启动播放任务
    // 栈放 PSRAM（spk_task 只做 MP3 解码 + I2S 写入，无 flash 操作）：
    // 内部 RAM 仅剩 ~10KB 且最大块仅 3.4KB，6144 字节内部 RAM 栈任务创建会失败，
    // 与 wakenet_task/network_audio 一致用 BOARD_STACK_CAPS_AUDIO 释放内部 RAM。
    // 优先级用 TASK_PRIO_SPK(8) 高于 wakenet_task(7)：播放期间不被唤醒检测抢占，
    // 避免 I2S DMA 欠载导致音乐卡顿（spk_task 阻塞写 I2S 时会让出 CPU，唤醒不受影响）。
    s_spk_running = true;
    BaseType_t task_ret = xTaskCreatePinnedToCoreWithCaps(
        spk_task,
        "spk_task",
#ifdef CONFIG_IDF_TARGET_ESP32C3
        4096,   // C3 无 PSRAM，栈走内部 RAM，收紧以省堆
#else
        6144,   // 从 8192 减到 6144，释放内部 RAM（LCD 版本内部 RAM 紧张）
#endif
        NULL,
        TASK_PRIO_SPK,
        &s_spk_task_handle,
        BOARD_TASK_CORE_1,  // 双核：核心1（与 WebSocket/网络分离）；单核：核心0
        BOARD_STACK_CAPS_AUDIO
    );

    if (task_ret != pdPASS) {
        ESP_LOGE(TAG, "创建播放任务失败");
        s_spk_running = false;
        goto cleanup;
    }

    ESP_LOGI(TAG, "音频系统初始化完成");
    return ESP_OK;

cleanup:
    // 集中清理已分配的资源，避免部分初始化失败时泄漏
    // 注意：s_mic_handle 来自 wakeup 模块的共享句柄，不在此处释放
    if (s_mp3_dec) {
        mp3_decoder_free(s_mp3_dec);
        s_mp3_dec = NULL;
    }
#if !defined(AUDIO_SCHEME_ES8311)
    // I2S 直连方案：s_spk_handle 是本模块创建的（I2S_NUM_1），失败时删除
    if (s_spk_handle) {
        i2s_channel_disable(s_spk_handle);
        i2s_del_channel(s_spk_handle);
        s_spk_handle = NULL;
    }
#endif
    // ES8311 方案：s_spk_handle 复用 wakeup 模块的 TX 通道，生命周期归 wakeup
    // 管理，此处不能 del（否则 wakeup 的 s_spk_tx_handle 悬空）
    if (s_audio_mutex) {
        vSemaphoreDelete(s_audio_mutex);
        s_audio_mutex = NULL;
    }
    if (s_spk_stream) {
        vStreamBufferDelete(s_spk_stream);
        s_spk_stream = NULL;
    }
    return ESP_FAIL;
}

esp_err_t audio_mic_start(void)
{
    // 双重校验：任务异常退出（发送失败/断线）时 mic_task 会自行清 s_mic_running，
    // 这里再兜底一次——标志为 true 但任务句柄已空视为陈旧状态，重建采集任务
    if (s_mic_running && s_mic_task_handle != NULL) {
        ESP_LOGW(TAG, "麦克风已在运行");
        return ESP_OK;
    }
    s_mic_running = false;

    ESP_LOGI(TAG, "启动麦克风采集...");
    // 重新持有 I2S 互斥锁保护 ASR 阶段（上一轮 ASR 结束时已放锁开启 TTS 打断窗口，
    // afe_task 可能在窗口内读 RX 打断检测——先等它当前帧读完，≤35ms）
    wakeup_i2s_mutex_reacquire();
    s_mic_running = true;

    BaseType_t ret = xTaskCreatePinnedToCore(
        mic_task,
        "mic_task",
#ifdef CONFIG_IDF_TARGET_ESP32C3
        2048,   // C3 无 PSRAM，收紧任务栈
#else
        4096,
#endif
        NULL,
        TASK_PRIO_AUDIO,
        &s_mic_task_handle,
        BOARD_TASK_CORE_1  // 双核：核心1；单核：核心0
    );

    if (ret != pdPASS) {
        ESP_LOGE(TAG, "创建麦克风任务失败");
        s_mic_running = false;
        return ESP_FAIL;
    }

    return ESP_OK;
}

esp_err_t audio_mic_stop(void)
{
    if (!s_mic_running) {
        return ESP_OK;
    }

    ESP_LOGI(TAG, "停止麦克风采集...");
    s_mic_running = false;

    // 【竞态修复】同步等待 mic_task 真正退出：
    // mic_task 与唤醒 afe_task 共用同一个 I2S RX 通道，wakeup_resume 后 afe_task
    // 会立刻开始读 RX。若 mic_task 还在最后一轮 i2s_channel_read（100ms 超时）中
    // 未退出，两任务并发读同一通道会打坏 RX 的 DMA 描述符状态——实测表现为该轮
    // 会话结束后 ASR 收不到声音、待机后 WakeNet 永远检不出唤醒词（且无错误日志），
    // 只有复位才恢复（每轮对话后必复现）。
    int wait_ms = 0;
    while (s_mic_task_handle != NULL && wait_ms < 500) {
        vTaskDelay(pdMS_TO_TICKS(20));
        wait_ms += 20;
    }
    if (s_mic_task_handle != NULL) {
        ESP_LOGW(TAG, "麦克风任务退出超时(%dms)，resume 后可能存在 RX 竞争", wait_ms);
    }
    // ASR 结束：释放 wakeup_pause 代持的 I2S 互斥锁，开启"TTS 打断窗口"
    // （afe_task 此时开始读 RX 检测说话即打断/唤醒词打断，TTS 播放结束前无人再读）
    wakeup_i2s_mutex_release();
    return ESP_OK;
}

bool audio_mic_is_running(void)
{
    return s_mic_running;
}

// 流控上报节流
static int64_t s_last_flow_report_ms = 0;

// 发送流控消息的内部函数
// value 语义：上报"剩余空间"，配合 esp-ai-server 缓冲满保护逻辑
// (pipeline 中 _device_buffer < client_max_buffer*0.1 时 sleep 等待)
static void send_flow_control(void) {
    if (s_spk_stream == NULL) return;  // 流缓冲未创建时跳过，避免断言崩溃
    int available = (int)xStreamBufferSpacesAvailable(s_spk_stream);
    char msg[64];
    snprintf(msg, sizeof(msg), "{\"type\":\"client_available_audio\",\"value\":%d}", available);
    websocket_send_text_nb(msg);
    s_last_flow_report_ms = esp_timer_get_time() / 1000;
}

// 追加数据到待播放缓冲（须在 s_audio_mutex 外调用，内部加锁）
static esp_err_t spk_pending_append(const uint8_t *data, size_t len)
{
    if (s_spk_pending_buf == NULL) {
        return ESP_ERR_INVALID_STATE;
    }
    if (s_audio_mutex) xSemaphoreTake(s_audio_mutex, portMAX_DELAY);
    if (s_spk_pending_len + len > SPK_PENDING_MAX) {
        if (s_audio_mutex) xSemaphoreGive(s_audio_mutex);
        ESP_LOGW(TAG, "待播放缓冲溢出，丢弃 %d bytes (pending=%d)", (int)len, (int)s_spk_pending_len);
        return ESP_ERR_INVALID_STATE;
    }
    memcpy(s_spk_pending_buf + s_spk_pending_len, data, len);
    s_spk_pending_len += len;
    if (s_audio_mutex) xSemaphoreGive(s_audio_mutex);
    return ESP_OK;
}

esp_err_t audio_spk_write(const uint8_t *data, size_t len)
{
    if (s_spk_stream == NULL) {
        return ESP_ERR_INVALID_STATE;
    }
    // 对讲 PCM 模式下扬声器只接受裸 PCM：丢弃迟到的 MP3/TTS 帧，
    // 否则 MP3 字节会被当作 PCM 直接写进 I2S（爆音）
    if (s_spk_pcm_mode) {
        return ESP_OK;
    }

    // 共享标志 s_spk_ing / s_spk_wait_drain 需在互斥锁保护下访问，
    // 避免与 spk_task / audio_spk_stop 等并发修改产生竞态。
    // 注意：xStreamBufferSend 可能阻塞，不能在持锁状态下调用，否则会死锁。
    bool can_write = false;
    if (s_audio_mutex) xSemaphoreTake(s_audio_mutex, portMAX_DELAY);
    can_write = s_spk_ing;
    // 收到实际音频数据，清除 drain 等待状态
    // （二进制 "03" 可能先于 play_audio 到达，设置了 drain 等待，
    //  但后续有新音频数据到来，不应触发 drain 完成）
    if (can_write && s_spk_wait_drain && len > 0) {
        s_spk_wait_drain = false;
    }
    if (s_audio_mutex) xSemaphoreGive(s_audio_mutex);

    if (!can_write) {
        // play_audio（文本消息）可能因 WebSocket 消息处理延迟晚于音频帧到达，
        // 此时 s_spk_ing 仍为 false。数据不丢弃，暂存待播放缓冲，
        // 待 play_audio 处理时补入播放流（修复唤醒提示音偶发无声）。
        // 音乐推流模式下播放器已由 play_audio 强制启动，若仍为 false
        // 说明播放被打断/停止，直接丢弃多余数据，避免 pending 缓冲堆积溢出。
        if (websocket_is_music_streaming()) {
            return ESP_OK;
        }
        return spk_pending_append(data, len);
    }

    // 功耗管理：数据即将写入播放缓冲，刷新输出活动时间戳
    power_manager_notify_output();

    // 音乐推流模式（play_audio + tts_task_id="play_music"）：
    // 整首音乐经 WS 大流量下发（25600B+ 每帧，服务端初始会突发推 ~150KB）。
    // 不能无限阻塞（会堵死 WebSocket 回调导致指令延迟），也不能完全不阻塞
    // （无 TCP 反压，服务端持续超量推流，缓冲永远满、音乐严重卡顿）。
    // 采用 500ms 短阻塞：提供 TCP 反压让服务端减速（与 Arduino 阻塞写一致），
    // 同时每帧最多阻塞 500ms，指令延迟可控；仍写不完则丢弃多余数据。
    if (websocket_is_music_streaming()) {
        size_t written_m = xStreamBufferSend(s_spk_stream, data, len, pdMS_TO_TICKS(500));
        if (written_m < len) {
            size_t dropped = len - written_m;
            // 丢弃日志限流：每丢满 256KB 打印一次，避免刷屏
            static uint32_t s_music_dropped_total = 0;
            s_music_dropped_total += dropped;
            if (s_music_dropped_total >= 256 * 1024) {
                ESP_LOGW(TAG, "音乐推流：累计丢弃 %u KB，播放速度跟不上服务端推流", s_music_dropped_total / 1024);
                s_music_dropped_total = 0;
            }
        }
        return ESP_OK;
    }

    // 流控上报策略：
    // 不再周期性发送 client_available_audio，避免服务端 Pipeline 因流控 sleep 延长发送时间。
    // 长文本场景下流控 sleep 累计会导致 Pipeline 30s 超时，音频帧被丢弃但 tts_real_end 仍发送，
    // 设备误以为音频已发完，提前进入下一轮（"说不完就进入下一轮"）。
    // 正常情况下依靠 xStreamBufferSend 阻塞写入 + TCP 反压自然控制发送速率，
    // 仅在缓冲区溢出时上报流控通知服务端减速。
    // 这与 Arduino 客户端的行为一致（Arduino 不发送 client_available_audio）。

    // 短阻塞写入：既给 TCP 反压，又不能把 WebSocket 收包任务拖住。
    // 本函数在 esp_websocket_client 的事件回调里执行（事件是在客户端任务里同步
    // 派发的），旧版阻塞 1000ms 期间收包/心跳全停，实测拖出
    // "transport_ws: Error read data(-1) / errno=11" 直接断链、正在播的页面被掐断。
    // 300ms 下 spk_task（~8KB/s）仍能腾出 ~2.4KB 空间，配合 50KB 流缓冲足够；
    // 真到写不完说明已经落后数秒，丢帧 + 上报流控让服务端减速，比断链好。
    size_t written = xStreamBufferSend(s_spk_stream, data, len, pdMS_TO_TICKS(300));
    if (written < len) {
        s_spk_overflow = true;
        static uint32_t s_tts_dropped_total = 0;
        s_tts_dropped_total += (uint32_t)(len - written);
        ESP_LOGW(TAG, "缓冲区写入不足: %d/%d bytes (累计丢弃 %u KB)",
                 (int)written, (int)len, s_tts_dropped_total / 1024);
        // 仅在溢出时上报流控，通知服务端减速
        send_flow_control();
    }

    return ESP_OK;
}

// #region debug-point drop
// 只读计数器：视频/对讲走 PCM 通道时被丢掉多少字节。丢掉的字节如果仍被
// 调用方计入"已喂"，音频主时钟就会虚高（画面越播越快）。
static volatile uint32_t s_video_pcm_drop_total = 0;
// #endregion

// ==================== 对讲：PCM 直通播放 ====================
esp_err_t audio_spk_intercom_start(void)
{
    if (s_spk_stream == NULL) {
        return ESP_ERR_INVALID_STATE;
    }
    // 先按"停止"清理 TTS 残留：hard_stop 会让 spk_task 清 TX DMA、释放解码器
    s_spk_pcm_mode = true;
    audio_spk_hard_stop();
    vTaskDelay(pdMS_TO_TICKS(60));

    if (s_audio_mutex) xSemaphoreTake(s_audio_mutex, portMAX_DELAY);
    xStreamBufferReset(s_spk_stream);
    s_spk_ing = true;
    s_spk_prebuffer = false;
    s_spk_wait_drain = false;
    s_spk_drain_done = false;
    s_spk_muted = false;
    s_spk_frame_count = 0;
    if (s_audio_mutex) xSemaphoreGive(s_audio_mutex);

    power_manager_enable_output();
    power_manager_notify_output();
    ESP_LOGI(TAG, "对讲 PCM 播放已开启");
    return ESP_OK;
}

esp_err_t audio_spk_intercom_stop(void)
{
    if (s_audio_mutex) xSemaphoreTake(s_audio_mutex, portMAX_DELAY);
    s_spk_pcm_mode = false;
    s_spk_ing = false;
    s_spk_need_reset = true;   // 让 spk_task 清 TX DMA，残留 PCM 立即消失
    if (s_spk_stream) xStreamBufferReset(s_spk_stream);
    if (s_audio_mutex) xSemaphoreGive(s_audio_mutex);
    ESP_LOGI(TAG, "对讲 PCM 播放已停止");
    return ESP_OK;
}

esp_err_t audio_spk_write_pcm(const uint8_t *data, size_t len)
{
    if (data == NULL || len == 0 || s_spk_stream == NULL || !s_spk_pcm_mode) {
        return ESP_ERR_INVALID_STATE;
    }
    // 阻塞 100ms 提供 TCP 反压；仍写不完说明对端推得太快，丢弃剩余部分
    size_t written = xStreamBufferSend(s_spk_stream, data, len, pdMS_TO_TICKS(100));
    if (written < len) {
        static uint32_t s_pcm_drop = 0;
        s_pcm_drop += (uint32_t)(len - written);
        s_video_pcm_drop_total += (uint32_t)(len - written);   // #region debug-point drop
        if (s_pcm_drop >= 32 * 1024) {
            ESP_LOGW(TAG, "对讲播放缓冲不足，累计丢弃 %u KB", s_pcm_drop / 1024);
            s_pcm_drop = 0;
        }
    }
    return ESP_OK;
}

// ==================== 本地视频：PCM 音轨直通 ====================
// 视频播放器自己从 SD 读出/解码好的 16kHz/16bit/mono PCM，走与对讲相同的
// spk_task PCM 分支。单独命名是为了让调用方语义清晰，也方便以后给视频加
// 独立的音量/静音策略。
esp_err_t audio_video_start(void)
{
    return audio_spk_intercom_start();
}

esp_err_t audio_video_stop(void)
{
    return audio_spk_intercom_stop();
}

esp_err_t audio_video_write_pcm(const uint8_t *data, size_t len)
{
    return audio_spk_write_pcm(data, len);
}

// #region debug-point drop
uint32_t audio_video_pcm_drop_bytes(void)
{
    return s_video_pcm_drop_total;
}
// #endregion

int audio_video_buffered_ms(void)
{
    if (s_spk_stream == NULL) return 0;
    const int bytes_per_ms = (SPK_SAMPLE_RATE / 1000) * (int)sizeof(int16_t);
    size_t bytes = xStreamBufferBytesAvailable(s_spk_stream);
    return (int)(bytes / (size_t)bytes_per_ms) + SPK_DMA_DEPTH_MS;
}

size_t audio_video_stream_bytes(void)
{
    if (s_spk_stream == NULL) return 0;
    return xStreamBufferBytesAvailable(s_spk_stream);
}

// ==================== 对讲：AFE 后 PCM 上行 ====================
static void intercom_mic_task(void *arg)
{
    const int chunk_samples = 256;   // 16ms @ 16kHz
    int16_t *buf = (int16_t *)malloc(chunk_samples * sizeof(int16_t));
    if (buf == NULL) {
        ESP_LOGE(TAG, "对讲发送任务缓冲区分配失败");
        s_intercom_mic_task_handle = NULL;
        s_intercom_mic_active = false;
        vTaskDelete(NULL);
        return;
    }

    ESP_LOGI(TAG, "对讲麦克风发送任务启动（常驻，通话间复用）");
    /* 常驻任务：不再随每次通话创建/销毁，避免通话时内部 RAM 碎片导致 xTaskCreate 失败 */
    for (;;) {
        if (!s_intercom_mic_active || !websocket_is_connected()) {
            vTaskDelay(pdMS_TO_TICKS(20));
            continue;
        }
        int n = wakeup_intercom_take(buf, chunk_samples);
        if (n > 0) {
            websocket_send_binary((const uint8_t *)buf, (size_t)n * sizeof(int16_t));
        }
    }
}

/* 开机预创建对讲发送任务（此时内部 RAM 充裕），通话时只切换 active 标志 */
void audio_intercom_prewarm(void)
{
    if (s_intercom_mic_task_handle != NULL) return;
    BaseType_t ret = xTaskCreatePinnedToCore(
        intercom_mic_task, "intercom_mic", 3072, NULL,
        TASK_PRIO_AUDIO, &s_intercom_mic_task_handle, BOARD_TASK_CORE_1);
    ESP_LOGI(TAG, "对讲发送任务预创建%s（内部剩余=%d）",
             ret == pdPASS ? "成功" : "失败",
             (int)heap_caps_get_free_size(MALLOC_CAP_INTERNAL | MALLOC_CAP_8BIT));
}

esp_err_t audio_intercom_start(void)
{
    if (s_intercom_mic_active) {
        return ESP_OK;
    }
    // 环形缓冲已由开机预热建好；若没有（异常路径），set_active 会兜底分配
    wakeup_intercom_set_active(true);
    if (!wakeup_intercom_is_active()) {
        ESP_LOGE(TAG, "对讲麦克风采集初始化失败：环形缓冲不可用");
        return ESP_FAIL;
    }
    // AFE 必须处于运行态：会话中被 pause 过就先恢复（AFE 实例常驻，不重建模型）
    if (wakeup_is_paused()) {
        wakeup_resume();
    }
    // 发送任务开机已预创建；若预热失败则此刻补建一次
    if (s_intercom_mic_task_handle == NULL) {
        BaseType_t ret = xTaskCreatePinnedToCore(
            intercom_mic_task, "intercom_mic", 3072, NULL,
            TASK_PRIO_AUDIO, &s_intercom_mic_task_handle, BOARD_TASK_CORE_1);
        if (ret != pdPASS) {
            ESP_LOGE(TAG, "创建对讲麦克风任务失败（内部剩余=%d, 最大块=%d）",
                     (int)heap_caps_get_free_size(MALLOC_CAP_INTERNAL | MALLOC_CAP_8BIT),
                     (int)heap_caps_get_largest_free_block(MALLOC_CAP_INTERNAL | MALLOC_CAP_8BIT));
            wakeup_intercom_set_active(false);
            return ESP_FAIL;
        }
    }
    s_intercom_mic_active = true;
    ESP_LOGI(TAG, "对讲语音链路已开启（全双工）");
    return ESP_OK;
}

esp_err_t audio_intercom_stop(void)
{
    if (!s_intercom_mic_active) {
        wakeup_intercom_set_active(false);
        return ESP_OK;
    }
    /* 常驻任务不销毁，只清标志让它空转休眠 */
    s_intercom_mic_active = false;
    wakeup_intercom_set_active(false);
    ESP_LOGI(TAG, "对讲语音链路已关闭");
    return ESP_OK;
}

bool audio_intercom_is_active(void)
{
    return s_intercom_mic_active;
}

// 当前是否正在播放音频（play_audio 分段判断用）
// 服务端会将一句 TTS 拆成多个 play_audio 分段流式下发，
// 播放中收到新 play_audio 应视为分段(不重置播放器)，而非新音频流
bool audio_spk_is_playing(void)
{
    bool playing = false;
    if (s_audio_mutex) xSemaphoreTake(s_audio_mutex, portMAX_DELAY);
    playing = s_spk_ing;
    if (s_audio_mutex) xSemaphoreGive(s_audio_mutex);
    return playing;
}

esp_err_t audio_spk_play(void)
{
    // 打断静音闩锁：从检测到打断到 handle_wakeup 完成清理之间，旧 TTS 的
    // play_audio 还可能陆续到达。这里直接忽略，避免"刚静音又冒出半句"。
    // 闩锁由 audio_spk_hard_stop() 解除（handle_wakeup 里紧接着调用）。
    if (s_spk_muted) {
        ESP_LOGW(TAG, "打断静音未解除，忽略本次播放请求");
        return ESP_OK;
    }

    ESP_LOGI(TAG, "开始音频播放...");

    // 通知板级扩展组件（extras）：音频播放开始
    board_extra_broadcast_event(BOARD_EVENT_AUDIO_START, NULL);

    // 功耗管理：确保 PA 功放 + DAC 已使能（空闲超时后可能已关闭）
    // 必须在播放开始前完成，否则首段音频会被静音
    power_manager_enable_output();

    // 等待 spk_task 就绪（首次启动时防竞态）
    int wait = 0;
    while (!s_spk_ready && wait < 50) {
        vTaskDelay(pdMS_TO_TICKS(10));
        wait++;
    }

    if (s_audio_mutex) xSemaphoreTake(s_audio_mutex, portMAX_DELAY);

    // 同步重置：清空缓冲区
    if (s_spk_stream) xStreamBufferReset(s_spk_stream);

    // 先开启播放标志，再设置重置标志！顺序不可颠倒：
    // s_spk_need_reset → spk_task 会进入 reset 路径，其中检查 !s_spk_ing 来
    // 决定是否清空 I2S DMA。如果 s_spk_need_reset 先于 s_spk_ing 设置，
    // spk_task 可能在线程切换间隙看到 s_spk_ing=false 而误清 DMA，
    // 导致 I2S RX 时钟停止，WakeNet 无法读取麦克风数据。
    s_spk_ing = true;
    s_spk_need_reset = true;
    // 不重置 s_spk_wait_drain：如果二进制 "03" 已设置 drain 等待，
    // play_audio 消息可能晚于 "03" 到达（WebSocket 消息顺序），
    // 重置会导致 drain 检查失效，看门狗 30s 超时
    s_spk_drain_done = false;
    s_spk_frame_count = 0;
    s_last_flow_report_ms = 0;
    // 预缓冲：新音频流开始时等待流缓冲积累足够音频再解码，
    // 吸收 TTS 首帧后生成间隙（"卡顿一下"）。由 spk_task 完成或超时清除。
    s_spk_prebuffer = true;
    s_spk_prebuffer_start_ms = 0;

    // 补入待播放缓冲：play_audio（文本）晚于音频帧到达时，先到的音频在此写入播放流
    if (s_spk_pending_buf != NULL && s_spk_pending_len > 0 && s_spk_stream != NULL) {
        size_t p_len = s_spk_pending_len;
        size_t w = xStreamBufferSend(s_spk_stream, s_spk_pending_buf, p_len, 0);
        if (w < p_len) {
            ESP_LOGW(TAG, "待播放数据补入不完整: %d/%d", (int)w, (int)p_len);
        }
        ESP_LOGI(TAG, "补入待播放音频: %d bytes", (int)p_len);
        s_spk_pending_len = 0;
    }

    // 立即发送首帧流控消息，让服务端知道缓冲区初始状态
    // 不等第一帧音频到达，否则服务端会在收到流控前疯狂发送
    send_flow_control();

    if (s_audio_mutex) xSemaphoreGive(s_audio_mutex);

    return ESP_OK;
}

esp_err_t audio_spk_stop(void)
{
    ESP_LOGI(TAG, "停止音频播放...");

    // 通知板级扩展组件（extras）：音频播放结束
    board_extra_broadcast_event(BOARD_EVENT_AUDIO_STOP, NULL);

    if (s_audio_mutex) xSemaphoreTake(s_audio_mutex, portMAX_DELAY);
    s_spk_ing = false;
    s_spk_wait_drain = false;
    s_spk_drain_done = false;
    s_spk_need_reset = true;
    s_spk_prebuffer = false;  // 停止时清除预缓冲，避免残留
    if (s_spk_pending_buf != NULL) {
        s_spk_pending_len = 0;  // 停止时丢弃未播出的待播放数据
    }
    if (s_audio_mutex) xSemaphoreGive(s_audio_mutex);

    return ESP_OK;
}

// 硬停止：同步清空所有缓冲区 + 解码器重置（Arduino mp3_player_stop 一致）
// 用于唤醒打断场景，与 audio_spk_stop 的异步模式不同
esp_err_t audio_spk_hard_stop(void)
{
    ESP_LOGI(TAG, "硬停止音频播放...");

    if (s_audio_mutex) xSemaphoreTake(s_audio_mutex, portMAX_DELAY);

    // 1. 关闭播放闸门
    s_spk_ing = false;
    s_spk_muted = false;      // 打断静音闩锁到此解除：完整清理已完成，后续 play_audio 属于新回合
    s_spk_wait_drain = false;
    s_spk_drain_done = false;
    s_spk_prebuffer = false;  // 硬停止时清除预缓冲，避免残留
    if (s_spk_pending_buf != NULL) {
        s_spk_pending_len = 0;  // 硬停止时丢弃待播放数据
    }

    // 2. 清空流缓冲区（同步）
    if (s_spk_stream) {
        xStreamBufferReset(s_spk_stream);
    }

    // 3. 重置解码器状态（实际由 spk 任务在 s_spk_need_reset 时完成 locals 重置）
    s_spk_need_reset = true;
    s_spk_reset_decoder_flag = false;
    s_spk_frame_count = 0;

    // 4. 解码器释放与重建交由 spk_task 在安全时机完成
    //    不在此处直接 mp3_decoder_free：spk_task 解码循环可能正在使用 s_mp3_dec，
    //    直接释放会导致 use-after-free。s_spk_need_reset 已置位，spk_task 会在
    //    下一次循环顶部检测并安全地释放/重建解码器。
    if (s_audio_mutex) xSemaphoreGive(s_audio_mutex);

    return ESP_OK;
}

// 打断瞬间的"快静音"（在检测任务里直接调用，见 config.h 声明）。
// 只做两件事：关播放闸门、请求 spk_task 清 TX DMA。流缓冲/解码器/待播放数据
// 的完整清理仍由随后的 audio_spk_hard_stop() 负责，两处都不改对方的状态机。
// 关闸门后 spk_task 顶部的 !s_spk_ing 分支会把新到的 play_audio 直接丢弃，
// 所以这中间即使服务端还在推旧 TTS，也不会有声音漏出来。
esp_err_t audio_spk_mute_now(void)
{
    bool was_playing = false;
    if (s_audio_mutex) xSemaphoreTake(s_audio_mutex, portMAX_DELAY);
    was_playing = s_spk_ing;
    s_spk_ing = false;
    s_spk_wait_drain = false;
    s_spk_prebuffer = false;
    if (s_spk_pending_buf != NULL) s_spk_pending_len = 0;
    // 只有确实在播才需要闩锁/清 DMA：思考窗调用时本来就没有音频在路上，
    // 挂闩锁反而要靠后续 hard_stop 才能解开，没必要。
    if (was_playing) {
        s_spk_muted = true;      // 拦住 mute_now → hard_stop 之间到达的旧 play_audio
        s_spk_need_reset = true; // spk_task 看到 need_reset+!ing 会 disable/enable I2S 清 DMA
    }
    if (s_audio_mutex) xSemaphoreGive(s_audio_mutex);
    if (was_playing) {
        ESP_LOGW(TAG, "打断快静音: 播放闸门已关，等待 spk_task 清 DMA");
    }
    return ESP_OK;
}

void audio_spk_reset_decoder(void)
{
    // 设置异步重置标志，由 spk_task 在安全时机执行
    // 不能直接释放解码器，因为 spk_task 可能正在使用它
    s_spk_reset_decoder_flag = true;
}

esp_err_t audio_spk_wait_drain(void)
{
    ESP_LOGI(TAG, "等待音频缓冲区排空...");
    // s_spk_drain_done / s_spk_wait_drain 被 spk_task 读写，需加锁保护
    if (s_audio_mutex) xSemaphoreTake(s_audio_mutex, portMAX_DELAY);
    s_spk_drain_done = false;
    s_spk_wait_drain = true;
    if (s_audio_mutex) xSemaphoreGive(s_audio_mutex);
    return ESP_OK;
}

// 由 WebSocket handler 定期调用，检查播放完成并发送确认
bool audio_spk_check_drain_done(void)
{
    // 兜底：即使 drain_done 已被其它路径置位（看门狗/无进展保护等），
    // 只要 I2S TX DMA 里还有没播完的样本就不算播完，不能上报 client_out_audio_over。
    if (!spk_i2s_hw_drained()) {
        return false;
    }
    bool done = false;
    // s_spk_drain_done 被 spk_task 写入，读改操作需加锁保护
    if (s_audio_mutex) xSemaphoreTake(s_audio_mutex, portMAX_DELAY);
    if (s_spk_drain_done) {
        s_spk_drain_done = false;
        done = true;
    }
    if (s_audio_mutex) xSemaphoreGive(s_audio_mutex);
    return done;
}

// ==================== 音量控制（移植自 Arduino esp-ai 客户端）====================
// 音量范围 0.0 ~ 1.0，在 PCM 采样写入 I2S 前应用系数
// 与 Arduino 的 esp_ai.setVolume(vol) 等价
esp_err_t audio_set_volume(float volume)
{
    if (volume < 0.0f) volume = 0.0f;
    if (volume > 1.0f) volume = 1.0f;
    // s_volume / s_vol_q15 跨任务被 spk_task 读取，写操作需加锁保护
    if (s_audio_mutex) xSemaphoreTake(s_audio_mutex, portMAX_DELAY);
    s_volume = volume;
    // 对数曲线：volume=0 → 静音(gain=0)，volume>0 → -40dB~0dB 对数映射
    // 感知音量更线性：低音量区间精度提升，避免量化噪声明显
    if (volume <= 0.001f) {
        s_vol_q15 = 0;
    } else {
        float db_attenuation = -40.0f * (1.0f - volume);
        float gain = powf(10.0f, db_attenuation / 20.0f);
        if (gain > 1.0f) gain = 1.0f;
        s_vol_q15 = (int32_t)(gain * 32768.0f);
    }
    if (s_audio_mutex) xSemaphoreGive(s_audio_mutex);
    ESP_LOGI(TAG, "设置音量: %.2f (%d%%) gain=%d/32768", volume, (int)(volume * 100), s_vol_q15);
    // 联动 ES8311 DAC 硬件音量（REG32）：若嘶嘶声随 DAC 音量变化 → DAC 增益问题（软件可缓解）；
    // 若不变 → 功放/电源噪声（硬件问题，软件无法解决）
#if defined(AUDIO_SCHEME_ES8311)
    if (es8311_is_initialized()) {
        es8311_set_volume((int)(volume * 100));
    }
#endif
    eeui_port_render_volume(volume);
    return ESP_OK;
}

float audio_get_volume(void)
{
    return s_volume;
}

/* ==================== 游戏音效：本地合成短音 ====================
 * 游戏/电子书处于"无会话"状态，扬声器空闲。spk_task 平时不停向 DMA 补静音
 * 以维持 AEC 对齐，这会让新写入的音效排在最多 ~700ms 的静音之后。
 * 这里先暂停补静音、等一个静音块的时间，再写入音效，音效几乎立即出声。
 */
esp_err_t audio_play_tone(int freq_hz, int ms, int vol_pct)
{
#if defined(AUDIO_SCHEME_ES8311)
    if (s_spk_handle == NULL) return ESP_ERR_INVALID_STATE;
    if (s_spk_ing) return ESP_ERR_INVALID_STATE;   /* 不打断 TTS */

    if (freq_hz < 60) freq_hz = 60;
    if (freq_hz > 6000) freq_hz = 6000;
    if (ms < 15) ms = 15;
    if (ms > 500) ms = 500;

    float vol = (vol_pct > 0) ? (vol_pct / 100.0f) : audio_get_volume();
    if (vol <= 0.0f) return ESP_OK;
    if (vol > 1.0f) vol = 1.0f;

    const int sr = 16000;
    int n = sr * ms / 1000;
    int16_t *buf = (int16_t *)malloc((size_t)n * sizeof(int16_t));
    if (!buf) return ESP_ERR_NO_MEM;

    int amp = (int)(7000.0f * vol);                /* 峰值约 -13dB，避免刺耳 */
    if (amp < 250) amp = 250;
    int fade = sr * 3 / 1000;                      /* 3ms 淡入淡出，消除爆音 */
    int period = sr / freq_hz;
    if (period < 2) period = 2;
    for (int i = 0; i < n; i++) {
        int v = ((i % period) < period / 2) ? amp : -amp;
        if (i < fade) v = v * i / fade;
        else if (i > n - fade) v = v * (n - i) / fade;
        buf[i] = (int16_t)v;
    }

    s_spk_silence_pause = true;
    vTaskDelay(pdMS_TO_TICKS(40));                 /* 等 spk_task 让出扬声器 */

    size_t written = 0;
    esp_err_t ret = spk_out_write(buf, (size_t)n * sizeof(int16_t),
                                  &written, pdMS_TO_TICKS(ms + 300));
    free(buf);
    vTaskDelay(pdMS_TO_TICKS(ms));                 /* 让 DMA 播完再交还 */
    s_spk_silence_pause = false;
    return ret;
#else
    (void)freq_hz; (void)ms; (void)vol_pct;
    return ESP_ERR_NOT_SUPPORTED;
#endif
}
