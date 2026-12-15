/**
 * weather_app.c - 天气应用（全屏）
 *
 * 版式（240x240，参考设计稿）：
 *   顶部  城市名（左） / 当前时间（右）
 *   上部  超大温度（72px）+ 体感温度
 *   中部  湿度 / 风速 / 气压 三列
 *   底部  午后 / 傍晚 / 夜间 三张半透明小卡
 *
 * 背景：整张插画（weather_bg，240x240 RGB565）铺满，**任何时候都不改动它**。
 *   原图右上角的太阳已经在 tools/gen_weather_photo.py 里抹掉，底图是"中性天气"，
 *   太阳/月亮/雨丝/雪花/雾带全部由固件按 icon 现画，叠在底图之上：
 *     - 阴/雨/雪/雾/夜：一层半透明遮罩压暗或偏冷（不是 image_recolor，底图不动）
 *     - 晴：右上角画太阳；夜：画月亮 + 星点；雨雪：带下落动画，见 fx_timer_cb()
 *   这样 8 种天气共用一张 115KB 底图；各状态各存一张整图要 900KB，分区放不下。
 *
 * 数据：GET {http_base}/sdk/weather?city=<adcode>
 *   服务端已把高德数据整理成扁平字符串字段（体感/气压都算好了），
 *   设备端只做 cJSON 取值 + lv_label_set_text，不做任何换算。
 *
 * 交互：A 切城市，B 循环预览天气状态（自动→晴→多云→阴→雨→雪→雾→夜），
 *       BOOT 短按刷新数据，长按 BOOT 退出回功能菜单。
 */
#include "weather_app.h"

#include <math.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <time.h>

#include "board_compat.h"
#include "cJSON.h"
#include "config.h"
#include "driver/gpio.h"
#include "eeui_port.h"
#include "esp_http_client.h"
#include "esp_crt_bundle.h"
#include "esp_log.h"
#include "esp_random.h"
#include "esp_timer.h"
#include "freertos/FreeRTOS.h"
#include "freertos/task.h"
#include "freertos/idf_additions.h"  /* xTaskCreatePinnedToCoreWithCaps */
#include "keys.h"
#include "lvgl.h"

static const char *TAG = "weather";

extern const lv_font_t font_puhui_16_4;
extern const lv_font_t font_puhui_22_4;   /* 数据块数值（湿度/风速/气压） */
extern const lv_font_t font_weather_num_72;
extern const lv_image_dsc_t weather_bg;
extern const lv_image_dsc_t weather_icon_moon;

/* ── 配色 ────────────────────────────────────────────────── */
#define C_TEXT        0xFFFFFF
#define C_TEXT_DIM    0xEAF4FF
#define C_CARD_BG     0xFFFDF4
#define C_DIVIDER     0xFFFFFF
#define C_SHADOW      0x0E2A46

/* 浅底（雾/雪）时字色翻面：奶白背景上白字会糊成一片，深字才立得住。
   卡内文字则永远是深色——卡片底是奶白，深浅背景上都能托住字。 */
#define C_TEXT_LT     0x16212D
#define C_TEXT_LT2    0x33424F

#define W_LONG_PRESS_US (800 * 1000LL)

/* 版式基准尺寸（240x240）。所有坐标都按 LX()/LY() 换算到实际屏幕：
   横向乘 屏宽/240、纵向乘 屏高/240，整块版式连同底图一起按比例拉开。
   240x240 屏两函数都退化成原值，240x320 屏纵向放大 1.33 倍，
   元素相对位置不变、不留底色边条。 */
#define W_APP_W        240
#define W_APP_H        240

#define CARD_W         68
#define CARD_H         44

typedef struct {
    char city[24];
    char weather[16];
    char icon[12];
    char temp[8];
    char feels[8];
    char humidity[8];
    char wind_dir[16];
    char wind_speed[8];
    char pressure[8];
    struct {
        char label[8];
        char weather[16];
        char temp[8];
    } periods[3];
    int period_count;
} weather_data_t;

/* 一段文字 = 主体 + 阴影。阴影是独立 label，压在主体右下方，用来在浅色背景
   （白云、雪天）上保住可读性——LVGL 没有文字投影样式，只能叠两层。 */
typedef struct {
    lv_obj_t *l;
    lv_obj_t *sh;
} text_t;

static weather_data_t s_data;

static lv_obj_t *s_root;
static lv_obj_t *s_bg;          /* 背景插画（铺满，永不改动） */
static lv_obj_t *s_sky;         /* 天光层：按时刻染天（晨昏夜），底图不动 */
static lv_obj_t *s_tint;        /* 天气遮罩层：阴雨雾的灰，底图不受影响 */
static lv_obj_t *s_fx;          /* 太阳/月亮/雨雪星点层（随天气重建） */
/* 版式基准 240x240。各分辨率（240x320 等）按比例换算：
   横向按屏宽、纵向按屏高，整块版式一起拉开，元素相对位置不变。 */
static int s_lw = W_APP_W;
static int s_lh = W_APP_H;
static inline int LX(int x) { return (int)((long)x * s_lw / W_APP_W); }
static inline int LY(int y) { return (int)((long)y * s_lh / W_APP_H); }
static lv_obj_t *s_sun[2];      /* 0 = 柔光晕，1 = 日面 */
static lv_obj_t *s_moon[2];     /* 0 = 月晕，1 = 月面 */
static text_t s_city, s_time, s_temp, s_feels;
static text_t s_hum, s_wind, s_pres;
static text_t s_p_lbl[3], s_p_val[3];
static text_t s_titles[3];     /* 湿度/风速/气压 三个列标题，浅底时要跟着转深 */
static lv_obj_t *s_div[2];     /* 旧版三列竖分隔线：已废弃，保留指针仅为兼容 */
static lv_obj_t *s_blocks[3];  /* 湿度/风速/气压 三块白底数据块（新版式） */
static lv_obj_t *s_cards[3];   /* 底部三张卡：奶白底 + 深字，深浅背景都读得清 */

static volatile bool s_fetching = false;
static volatile int s_city_idx = 0;
static int64_t s_last_clock_us = 0;
static char s_cur_icon[12] = "";

/* 城市表：服务端支持 adcode，直接用数字，省掉中文 URL 编码 */
static const struct { const char *name; const char *adcode; } s_cities[] = {
    {"西安", "610100"},
    {"北京", "110000"},
    {"上海", "310000"},
    {"广州", "440100"},
    {"深圳", "440300"},
    {"杭州", "330100"},
    {"成都", "510100"},
};
#define CITY_COUNT ((int)(sizeof(s_cities) / sizeof(s_cities[0])))

/* ── 小工具 ─────────────────────────────────────────────── */

static lv_obj_t *mk_box(lv_obj_t *parent, int x, int y, int w, int h)
{
    lv_obj_t *o = lv_obj_create(parent);
    lv_obj_remove_style_all(o);
    lv_obj_set_pos(o, x, y);
    lv_obj_set_size(o, w, h);
    lv_obj_clear_flag(o, LV_OBJ_FLAG_SCROLLABLE);
    return o;
}

/* 建一段带阴影的文字；shadow=false 时只建一层（深色字压在浅色卡片上不需要） */
static text_t mk_text(lv_obj_t *parent, const char *txt, const lv_font_t *font,
                      uint32_t color, bool shadow, int x, int y, int w,
                      lv_text_align_t align)
{
    text_t t = {NULL, NULL};
    if (shadow) {
        t.sh = lv_label_create(parent);
        lv_obj_set_style_text_font(t.sh, font, 0);
        lv_obj_set_style_text_color(t.sh, lv_color_hex(C_SHADOW), 0);
        lv_obj_set_style_text_opa(t.sh, 130, 0);
        lv_obj_set_pos(t.sh, x + 1, y + 1);
        if (w > 0) {
            lv_obj_set_width(t.sh, w);
            lv_obj_set_style_text_align(t.sh, align, 0);
        }
        lv_label_set_text(t.sh, txt);
    }
    t.l = lv_label_create(parent);
    lv_obj_set_style_text_font(t.l, font, 0);
    lv_obj_set_style_text_color(t.l, lv_color_hex(color), 0);
    lv_obj_set_pos(t.l, x, y);
    if (w > 0) {
        lv_obj_set_width(t.l, w);
        lv_obj_set_style_text_align(t.l, align, 0);
    }
    lv_label_set_text(t.l, txt);
    return t;
}

static void text_set(text_t *t, const char *txt)
{
    if (t->l && lv_obj_is_valid(t->l)) lv_label_set_text(t->l, txt);
    if (t->sh && lv_obj_is_valid(t->sh)) lv_label_set_text(t->sh, txt);
}

static bool text_ok(const text_t *t)
{
    return t->l && lv_obj_is_valid(t->l);
}

/* ── 天气状态 → 叠加效果 ────────────────────────────────── */

typedef struct {
    uint32_t tint;      /* 遮罩色（0 = 不遮） */
    lv_opa_t tint_opa;
    int rain;           /* 是否下雨（条数由风档在 fx_rain 里算） */
    int snow;           /* 是否下雪（个数由风档在 fx_snow 里算） */
    int stars;          /* 星点个数 */
    bool sun;           /* 画太阳 */
    bool moon;          /* 画月亮 */
    bool fog;           /* 画雾带 */
} wx_style_t;

static wx_style_t style_of(const char *icon)
{
    /* 夜间不再自带压暗色：夜色统一由天光层（s_sky）按小时给，
       否则"深夜蓝"会和天光叠成死黑。这里的 tint 只表达天气的灰。 */
    if (!strcmp(icon, "moon"))       return (wx_style_t){0, 0, 0,  0,  26, false, true,  false};
    if (!strcmp(icon, "moon_cloud")) return (wx_style_t){0, 0, 0,  0,  12, false, true,  false};
    if (!strcmp(icon, "storm"))      return (wx_style_t){0x33404C, 200, 1,  0,  0,  false, false, false};
    if (!strcmp(icon, "rain"))       return (wx_style_t){0x4A5D70, 170, 1,  0,  0,  false, false, false};
    if (!strcmp(icon, "snow"))       return (wx_style_t){0xAEBCC8, 150, 0,  1,  0,  false, false, false};
    if (!strcmp(icon, "fog"))        return (wx_style_t){0xB6C0C5, 168, 0,  0,  0,  false, false, true};
    if (!strcmp(icon, "overcast"))   return (wx_style_t){0x7E93A6, 96,  0,  0,  0,  false, false, false};
    if (!strcmp(icon, "cloud"))      return (wx_style_t){0x93AABD, 40,  0,  0,  0,  false, false, false};
    if (!strcmp(icon, "sun_cloud"))  return (wx_style_t){0xBFD6E2, 16,  0,  0,  0,  true,  false, false};
    return (wx_style_t){0, 0, 0, 0, 0, true, false, false};      /* sun / 兜底 */
}

/* ── 天光模型：太阳/月亮的运行位置 + 天空颜色 ──────────────
 *
 * 不是贴图，是按本地时钟算出来的：
 *   昼长随季节变化（冬至约 9.7h、夏至约 14.3h），日出日落据此推出；
 *   白天太阳沿一条抛物线：日出在左、正午最高、日落在右；
 *   夜里月亮走同一条弧——日落时升起、日出时落下（满月行为）。
 * 天空颜色按小时取关键帧插值：深夜深蓝 → 拂晓紫 → 日出橙红 →
 *   白天几乎透明 → 黄昏橙 → 晚霞紫红 → 夜。
 * 两者都只画在叠加层上，底图仍然一个像素都不动。
 */
/* 轨道方向按地理来看：上北下南、左西右东 —— 太阳从东边（屏幕右侧）升起，
 *   划过天顶落向西边（屏幕左侧）。所以 x 随时间从 SKY_XE 递减到 SKY_XW，
 *   两端紧贴屏幕边缘，中间经过正上方，整条弧横跨整屏。
 *
 *   横跨全屏必然和版式打架：大温度占 x=12..126 / y=26..83，三列文字占
 *   y=116..152，右上角 y=10..26 是时钟。处理办法是**不避让**——天体层本来就
 *   在文字层之下（见 build_ui 的创建顺序），日月从字后面经过，被前景文字挡住
 *   一部分，这正是真实场景里"天上的东西被近处建筑挡住"的观感。
 *   只把天顶高度压在 y=34，让正午的日面整个露在大温度上方，不糊住数字。 */
#define SKY_XE      222     /* 东：日出 / 月升的横坐标（屏幕右侧） */
#define SKY_XW      14      /* 西：日落 / 月落的横坐标（屏幕左侧） */
#define SKY_Y_HOR   96      /* 天体最低处（压在三列文字上沿 116 之上） */
#define SKY_Y_TOP   34      /* 天顶最高处（避开右上角时钟） */

typedef struct {
    bool sun_up;            /* 太阳在地平线上 */
    int  sun_x, sun_y;
    float sun_ele;          /* 高度 0..1，用来决定日色偏橙还是偏白 */
    uint32_t sun_col;
    bool moon_up;
    int  moon_x, moon_y;
    uint32_t sky_col;       /* 天光颜色 */
    lv_opa_t sky_opa;       /* 天光浓度：夜里大、白天 0 */
} sky_t;

/* 天空关键帧（小时, 颜色, 浓度）。浓度 0 = 完全不遮，白天让底图原样露出 */
static const struct { float h; uint32_t col; lv_opa_t opa; } s_sky_keys[] = {
    { 0.0f, 0x0A1730, 196 },
    { 4.0f, 0x0E1E3E, 184 },
    { 5.2f, 0x2C2B58, 158 },
    { 5.9f, 0x8E4C63,  96 },
    { 6.6f, 0xE08A50,  64 },
    { 7.6f, 0xFFC98C,  20 },
    { 9.0f, 0xDFF0FF,   0 },
    { 15.0f, 0xFFF2D8,  0 },
    { 16.6f, 0xFFCE8C,  22 },
    { 17.4f, 0xF09050,  60 },
    { 18.3f, 0x9A4E6E, 104 },
    { 19.6f, 0x2A3560, 168 },
    { 21.5f, 0x101E3E, 188 },
    { 24.0f, 0x0A1730, 196 },
};
#define SKY_KEY_N ((int)(sizeof(s_sky_keys) / sizeof(s_sky_keys[0])))

/* 时相演示：长按 A 依次把"假装现在几点"挪到这些整点，方便一次看完整个循环。
   最后一格回到真实时间。 */
static const float s_demo_hours[] = {5.5f, 6.5f, 8.0f, 12.0f, 16.5f, 17.5f, 18.5f, 20.0f, 23.0f, 2.0f};
#define DEMO_COUNT ((int)(sizeof(s_demo_hours) / sizeof(s_demo_hours[0])))
static int s_demo_idx = 0;              /* 0 = 真实时间，1..DEMO_COUNT = 演示格 */
static float s_hour_override = -1.0f;   /* >= 0 时覆盖真实小时 */
static sky_t s_sky_cur;                 /* 已经画到屏上的那帧 */
static bool s_day_painted;              /* 上一帧画的是白天还是夜里 */

static uint32_t col_lerp(uint32_t a, uint32_t b, float t)
{
    if (t < 0.0f) t = 0.0f;
    if (t > 1.0f) t = 1.0f;
    int ar = (int)((a >> 16) & 0xFF), ag = (int)((a >> 8) & 0xFF), ab = (int)(a & 0xFF);
    int br = (int)((b >> 16) & 0xFF), bg = (int)((b >> 8) & 0xFF), bb = (int)(b & 0xFF);
    int r = ar + (int)((br - ar) * t + 0.5f);
    int g = ag + (int)((bg - ag) * t + 0.5f);
    int bl = ab + (int)((bb - ab) * t + 0.5f);
    return ((uint32_t)r << 16) | ((uint32_t)g << 8) | (uint32_t)bl;
}

/* 纯计算，不碰 LVGL，可在任意上下文调用 */
static void sky_calc(sky_t *s)
{
    memset(s, 0, sizeof(*s));

    time_t now_t = time(NULL);
    struct tm tmv;
    localtime_r(&now_t, &tmv);
    bool time_ok = (tmv.tm_year + 1900) >= 2024;

    float hours;
    if (s_hour_override >= 0.0f) {
        hours = s_hour_override;            /* 时相演示 */
    } else if (!time_ok) {
        hours = 12.0f;                      /* 没同步到时间：按正午，别一上来就黑夜 */
    } else {
        hours = (float)tmv.tm_hour + (float)tmv.tm_min / 60.0f;
    }

    /* 昼长季节性：doy 80（春分附近）为 12h，冬至最短、夏至最长 */
    int doy = time_ok ? tmv.tm_yday : 180;
    float day_len = 12.0f + 2.3f * sinf(6.2831853f * (float)(doy - 80) / 365.0f);
    if (day_len < 8.0f) day_len = 8.0f;
    if (day_len > 16.0f) day_len = 16.0f;
    float sunrise = 12.0f - day_len / 2.0f;
    float sunset = 12.0f + day_len / 2.0f;

    /* 太阳：东边（右）升起 → 正午最高 → 西边（左）落下 */
    if (hours >= sunrise && hours <= sunset) {
        float p = (hours - sunrise) / (sunset - sunrise);
        s->sun_up = true;
        s->sun_ele = sinf(3.14159265f * p);
        s->sun_x = (int)(LX(SKY_XE) + p * (LX(SKY_XW) - LX(SKY_XE)));
        s->sun_y = (int)(LY(SKY_Y_HOR) - s->sun_ele * (LY(SKY_Y_HOR) - LY(SKY_Y_TOP)));
        /* 贴近地平线时偏橙红，升高后偏白黄 —— 日出日落变色的来源 */
        s->sun_col = col_lerp(0xFF9A4A, 0xFFF8D8, s->sun_ele * s->sun_ele);
    }

    /* 月亮：日落后从东边升起，天亮时落向西边（满月行为） */
    float night_len = 24.0f - day_len;
    float mp = -1.0f;
    if (hours > sunset)          mp = (hours - sunset) / night_len;
    else if (hours < sunrise)    mp = (hours + 24.0f - sunset) / night_len;
    if (mp >= 0.0f && mp <= 1.0f) {
        s->moon_up = true;
        float ele = sinf(3.14159265f * mp);
        s->moon_x = (int)(LX(SKY_XE) + mp * (LX(SKY_XW) - LX(SKY_XE)));
        s->moon_y = (int)(LY(SKY_Y_HOR) - ele * (LY(SKY_Y_HOR) - LY(SKY_Y_TOP)));
    }

    /* 天光颜色：按小时在关键帧之间插值 */
    int i = 0;
    while (i < SKY_KEY_N - 2 && hours > s_sky_keys[i + 1].h) i++;
    float span = s_sky_keys[i + 1].h - s_sky_keys[i].h;
    float t = span > 0.0f ? (hours - s_sky_keys[i].h) / span : 0.0f;
    s->sky_col = col_lerp(s_sky_keys[i].col, s_sky_keys[i + 1].col, t);
    float opa = (float)s_sky_keys[i].opa +
                ((float)s_sky_keys[i + 1].opa - (float)s_sky_keys[i].opa) * t;
    if (opa < 0.0f) opa = 0.0f;
    if (opa > 255.0f) opa = 255.0f;
    s->sky_opa = (lv_opa_t)(opa + 0.5f);
}

/* ── 降水 / 风 / 雾：统一粒子层 ─────────────────────────────
 *
 * 一个定时器驱动全部粒子。对象常驻、只改坐标，比每帧重建省得多；
 * 换天气时整层 lv_obj_clean，不留后台开销。
 *
 * 五类粒子，按天气组合成五种天象：
 *   PT_RAIN  雨丝   —— 分远景/近景两层，近景更粗更长更快，拉出纵深；
 *                     一层的雨像栅栏，两层的雨才像在下
 *   PT_SNOW  雪花   —— 圆点，各自相位左右摆（同相位会整片一起晃，很假）
 *   PT_LEAF  落叶   —— 被风横着吹走的碎叶/尘，有风才有
 *   PT_WISP  风纹   —— 细长半透明横线快速掠过。风本身看不见，只能画它带起来的东西
 *   PT_MIST  雾带   —— 宽横条缓慢摆动，六条叠出"看不透"的层次
 *
 * 雨丝的"斜"写在**线段形状**里，位置只做竖直下落——靠位移做斜度的话，
 * 每 tick 横向挪几像素，从 240 高落到底会横飞几百像素，直接飞出屏。
 * 风力取自 s_data.wind_speed（真实风速，不是图标），所以晴天刮大风
 * 一样能看到风纹和落叶在跑。
 */
#define FX_MAX 72

enum { PT_RAIN = 1, PT_SNOW, PT_LEAF, PT_WISP, PT_MIST };

typedef struct {
    lv_obj_t *o;
    int16_t   x, y;       /* 自己记坐标，省得每 tick 反查 LVGL */
    int16_t   x0;         /* 雪花/雾带的基准 x */
    int16_t   vx, vy;
    int16_t   span;       /* 风纹宽度，用于出屏回绕 */
    int8_t    ox;         /* 左倒线段的原点偏移（点阵要从右边起画） */
    uint8_t   kind;
    uint8_t   phase;      /* 摆动相位 */
    uint8_t   amp;        /* 摆动幅度 */
} pt_t;

static pt_t s_pt[FX_MAX];
static int  s_pt_n;
static uint16_t s_fx_tick;      /* 定时器节拍计数：雾比雨雪慢 4 倍 */
static lv_timer_t *s_fx_timer;

/* 雨丝线段：[0=远景 1=近景][风档 0..3][2 点]。
   下端一律偏左——风从右往左吹，雨丝向左倒。
 *
 * 长度是照着 240px 屏反复调出来的：上一版 12/20px 的线在这么小的屏上
 * 像玻璃上的划痕，不像雨。真实的雨在近处也就 8~12px 一小段，靠**数量**
 * 和**细**堆出雨幕感，不靠长度。所以这里是 6px / 10px，条数翻了一倍多。
 *
 * 方向是**从右向左倒**（上端在右、下端在左）。lv_line 的对象尺寸取点集
 * 的最大值，点不能给负数（给负数对象宽会是 0，画到框外会拖影），所以把
 * 线段写成 (dx,0)→(0,len)，再用 pt_t.ox = -dx 把对象整体左移。 */
static lv_point_precise_t s_rain_seg[2][4][2] = {
    { {{0, 0}, {0, 6}},  {{1, 0}, {0, 6}},  {{2, 0}, {0, 6}},  {{3, 0}, {0, 6}}  },
    { {{0, 0}, {0, 10}}, {{2, 0}, {0, 10}}, {{3, 0}, {0, 10}}, {{5, 0}, {0, 10}} },
};

/* 各层各风档对应的水平偏移，和上面的点阵一一对应 */
static const int8_t s_rain_ox[2][4] = { {0, 1, 2, 3}, {0, 2, 3, 5} };

/* 真实风速 → 风档 0..3。wind_speed 形如 "3.2"，缺省 "--" 时 atof 给 0。 */
static int wind_grade(void)
{
    float v = (float)atof(s_data.wind_speed);
    if (!strcmp(s_cur_icon, "storm")) v += 6.0f;    /* 雷雨按大风算 */
    if (v >= 10.0f) return 3;
    if (v >= 6.0f)  return 2;
    if (v >= 2.5f)  return 1;
    return 0;
}

static pt_t *pt_new(lv_obj_t *o, uint8_t kind, int x, int y)
{
    if (s_pt_n >= FX_MAX) {
        lv_obj_delete(o);
        return NULL;
    }
    pt_t *p = &s_pt[s_pt_n++];
    memset(p, 0, sizeof(*p));
    p->o = o;
    p->kind = kind;
    p->x = p->x0 = (int16_t)x;
    p->y = (int16_t)y;
    lv_obj_set_pos(o, x, y);
    return p;
}

static void fx_timer_cb(lv_timer_t *t)
{
    (void)t;
    lv_coord_t sw = lv_obj_get_width(lv_scr_act());
    lv_coord_t sh = lv_obj_get_height(lv_scr_act());
    s_fx_tick++;

    for (int i = 0; i < s_pt_n; i++) {
        pt_t *p = &s_pt[i];
        if (!p->o || !lv_obj_is_valid(p->o)) continue;

        switch (p->kind) {
        case PT_RAIN:
            p->y += p->vy;
            if (p->y > sh + 4) {            /* 落到底：从顶上重来，别让雨"断流" */
                p->y = -20 - (int16_t)(esp_random() % 60);
                p->x = (int16_t)(esp_random() % (uint32_t)(sw - p->ox)) + p->ox;
            }
            break;

        case PT_SNOW:
            p->phase++;
            p->y += p->vy;
            p->x = (int16_t)((float)p->x0 + sinf((float)p->phase * 0.11f) * (float)p->amp);
            if (p->y > sh + 4) {
                p->y = -8 - (int16_t)(esp_random() % 40);
                p->x0 = (int16_t)(esp_random() % (uint32_t)sw);
            }
            break;

        case PT_LEAF:
            p->phase++;
            p->x += p->vx;
            p->vy = (int16_t)(1.0f + (sinf((float)p->phase * 0.09f) + 1.0f) * 2.0f);
            p->y += p->vy;
            if (p->x < -10) {               /* 吹出左边，从右边再来一片 */
                p->x = sw + 6;
                p->y = 8 + (int16_t)(esp_random() % 120);
            }
            if (p->y > sh) p->y = -6;
            break;

        case PT_WISP:
            p->x += p->vx;
            if (p->x < -p->span - 4) p->x = sw + 4;
            break;

        case PT_MIST:
            /* 雾不横穿屏，只来回摆——横穿会在两端露出空天，一眼看出是贴片。
               雾有 15 片、每片都占大半屏，每帧挪会把整屏刷爆，所以 4 拍动一次：
               180ms 一步，摆幅十几像素，慢得刚好是雾的速度。 */
            if ((s_fx_tick & 3) == 0) {
                p->phase++;
                p->x = (int16_t)((float)p->x0 + sinf((float)p->phase * 0.018f) * (float)p->amp);
            }
            break;
        }
        lv_obj_set_pos(p->o, p->x + p->ox, p->y);
    }
}

/* 太阳：一个实心圆 + LVGL 的 shadow 当柔光。用 shadow 而不是同心圆，
   同心圆会在边缘留下一圈圈的台阶（上一版被吐槽过）。
   坐标和颜色都按天光模型走：位置变了就 set_pos，颜色变了就 set_style。 */
static void sun_paint(int cx, int cy, float ele)
{
    uint32_t halo_c = col_lerp(0xFF8A3A, 0xFFECAE, ele);
    uint32_t core_c = col_lerp(0xFF9A4A, 0xFFF8D8, ele * ele);
    if (s_sun[0] && lv_obj_is_valid(s_sun[0])) {
        lv_obj_set_pos(s_sun[0], cx - 40, cy - 40);
        lv_obj_set_style_bg_color(s_sun[0], lv_color_hex(halo_c), 0);
    }
    if (s_sun[1] && lv_obj_is_valid(s_sun[1])) {
        lv_obj_set_pos(s_sun[1], cx - 14, cy - 14);
        lv_obj_set_style_bg_color(s_sun[1], lv_color_hex(core_c), 0);
        lv_obj_set_style_shadow_color(s_sun[1], lv_color_hex(halo_c), 0);
    }
}

static void sun_create(lv_obj_t *parent)
{
    lv_obj_t *halo = mk_box(parent, -200, -200, 80, 80);
    lv_obj_set_style_radius(halo, LV_RADIUS_CIRCLE, 0);
    lv_obj_set_style_bg_color(halo, lv_color_hex(0xFFECAE), 0);
    lv_obj_set_style_bg_opa(halo, 26, 0);

    lv_obj_t *core = mk_box(parent, -200, -200, 28, 28);
    lv_obj_set_style_radius(core, LV_RADIUS_CIRCLE, 0);
    lv_obj_set_style_bg_color(core, lv_color_hex(0xFFF8D8), 0);
    lv_obj_set_style_bg_opa(core, 248, 0);
    lv_obj_set_style_shadow_color(core, lv_color_hex(0xFFE08A), 0);
    lv_obj_set_style_shadow_opa(core, 130, 0);
    lv_obj_set_style_shadow_width(core, 20, 0);
    lv_obj_set_style_shadow_spread(core, 4, 0);

    s_sun[0] = halo;
    s_sun[1] = core;
}

static void moon_paint(int cx, int cy)
{
    if (s_moon[0] && lv_obj_is_valid(s_moon[0])) lv_obj_set_pos(s_moon[0], cx - 26, cy - 26);
    if (s_moon[1] && lv_obj_is_valid(s_moon[1])) lv_obj_set_pos(s_moon[1], cx - 16, cy - 16);
}

static void moon_create(lv_obj_t *parent)
{
    lv_obj_t *halo = mk_box(parent, -200, -200, 52, 52);
    lv_obj_set_style_radius(halo, LV_RADIUS_CIRCLE, 0);
    lv_obj_set_style_bg_color(halo, lv_color_hex(0xCFE0FF), 0);
    lv_obj_set_style_bg_opa(halo, 22, 0);

    lv_obj_t *m = lv_image_create(parent);
    lv_image_set_src(m, &weather_icon_moon);
    lv_obj_set_pos(m, -200, -200);

    s_moon[0] = halo;
    s_moon[1] = m;
}

/* 五种天象的粒子布置。创建顺序即 z 序：雨雪在下、风纹居中、雾带压最上层。 */

/* 雨：远景细暗慢 + 近景粗亮快。先建远景，后建的近景自然盖在上面。
 *
 * 条数按"每 1000 平方像素几条"来估：远景 ~30 条、近景 ~12 条，
 * 起风再加。雨丝短了以后必须加密，否则一眼数得过来，反而比长线更假。 */
static void fx_rain(int wind, int sw, int sh)
{
    int n_far  = 32 + wind * 4;
    int n_near = 12 + wind * 3;

    for (int layer = 1; layer >= 0; layer--) {
        int n = layer ? n_near : n_far;
        for (int i = 0; i < n; i++) {
            lv_obj_t *ln = lv_line_create(s_fx);
            lv_line_set_points(ln, s_rain_seg[layer][wind], 2);
            lv_obj_set_style_line_width(ln, layer ? 2 : 1, 0);
            lv_obj_set_style_line_color(ln, lv_color_hex(layer ? 0xFAFDFF : 0xCCE0F2), 0);
            lv_obj_set_style_line_opa(ln, layer ? 168 + (lv_opa_t)(esp_random() % 66)
                                                  : 88 + (lv_opa_t)(esp_random() % 62), 0);
            lv_obj_set_style_line_rounded(ln, true, 0);
            int8_t ox = s_rain_ox[layer][wind];
            pt_t *p = pt_new(ln, PT_RAIN,
                             (int)(esp_random() % (uint32_t)(sw - ox)) + ox,
                             (int)(esp_random() % (uint32_t)(sh + 24)) - 20);
            if (!p) return;
            p->ox = ox;
            p->vy = (int16_t)(layer ? 13 + wind : 8 + wind);
        }
    }
}

static void fx_snow(int wind, int sw, int sh)
{
    int n = 44 + wind * 2;          /* 风雪交加更密（上限 FX_MAX=72） */
    for (int i = 0; i < n; i++) {
        /* 直径 5 / 7 / 9 —— 3~7px 在 240 屏上就是几个像素点，太碎，
           压根看不出是雪。大一点，再把灰边加粗，轮廓才立得住。 */
        int r = 2 + (int)(esp_random() % 3);
        int d = r * 2 + 1;
        lv_obj_t *dot = mk_box(s_fx, 0, 0, d, d);
        lv_obj_set_style_radius(dot, LV_RADIUS_CIRCLE, 0);
        lv_obj_set_style_bg_color(dot, lv_color_hex(0xFFFFFF), 0);
        lv_obj_set_style_bg_opa(dot, 205 + (lv_opa_t)(esp_random() % 50), 0);
        /* 灰边：纯白雪花压在浅灰天空上一片糊，没有轮廓就看不出来 */
        lv_obj_set_style_shadow_color(dot, lv_color_hex(0x8CA3B6), 0);
        lv_obj_set_style_shadow_opa(dot, 105, 0);
        lv_obj_set_style_shadow_width(dot, 3, 0);
        pt_t *p = pt_new(dot, PT_SNOW,
                         (int)(esp_random() % (uint32_t)sw),
                         (int)(esp_random() % (uint32_t)(sh + 30)) - 30);
        if (!p) return;
        p->vy = (int16_t)(1 + wind / 2);
        p->amp = (uint8_t)(3 + (esp_random() % 9));
        p->phase = (uint8_t)(esp_random() & 0xFF);
    }
}

/* 风纹 + 落叶：没有降水也照样能看出在刮风 */
static void fx_wind(int wind, int sw, int sh)
{
    int n_wisp = 2 + wind * 2;
    for (int i = 0; i < n_wisp; i++) {
        int w = 36 + (int)(esp_random() % 46);
        lv_obj_t *ln = mk_box(s_fx, 0, 0, w, 1 + (int)(esp_random() % 2));
        lv_obj_set_style_radius(ln, LV_RADIUS_CIRCLE, 0);
        lv_obj_set_style_bg_color(ln, lv_color_hex(0xFFFFFF), 0);
        lv_obj_set_style_bg_opa(ln, 26 + (lv_opa_t)(esp_random() % 26), 0);
        pt_t *p = pt_new(ln, PT_WISP, sw + (int)(esp_random() % 60),
                         14 + (int)(esp_random() % 130));
        if (!p) return;
        p->vx = (int16_t)-(4 + wind * 3);
        p->span = (int16_t)w;
    }

    int n_leaf = 4 + wind * 2;
    for (int i = 0; i < n_leaf; i++) {
        int d = 3 + (int)(esp_random() % 2);
        lv_obj_t *leaf = mk_box(s_fx, 0, 0, d, d);
        lv_obj_set_style_radius(leaf, 1, 0);
        lv_obj_set_style_bg_color(leaf, lv_color_hex((i & 1) ? 0xD9A441 : 0xC4843A), 0);
        lv_obj_set_style_bg_opa(leaf, 150 + (lv_opa_t)(esp_random() % 60), 0);
        pt_t *p = pt_new(leaf, PT_LEAF,
                         sw + 6 - (int)(esp_random() % 46),
                         6 + (int)(esp_random() % (uint32_t)(sh - 20)));
        if (!p) return;
        p->vx = (int16_t)-(3 + wind * 2);
        p->phase = (uint8_t)(esp_random() & 0xFF);
    }
    (void)sh;
}

/* ── 雾 ────────────────────────────────────────────────────
 *
 * 上一版是 12 条**硬边**白条，浓度 10~22，叠完等效不到 20% 白：晴天削掉
 * 一点饱和度而已，根本看不出是雾。要"大雾弥漫"得同时做三件事：
 *   1) 全局压一层灰白（天气遮罩，见 wx_style 里的 fog 档），先把颜色抽干；
 *   2) 补一片**近地雾墙**，把地平线和房子吞掉 —— 远近感消失才像雾；
 *   3) 最后用十几片**边缘化开**的白纱去搅，免得看着像磨砂玻璃。
 *
 * 白纱的软边靠竖向渐变。LV_GRADIENT_MAX_STOPS 只有 2，一片只能"淡入"或
 * "淡出"，所以每条纱 = 上片淡入 + 下片淡出：中间最浓、上下化开，叠多少
 * 条都不会出现硬边。浓度逐条给 bg_opa（渐变的 opacity 会和它相乘），
 * 因此一套样式可以复用，不用给每条建 style。
 */

static lv_style_t s_fog_in, s_fog_out;
static bool s_fog_ready;

/* 渐变描述符必须 static/全局：lv_style_set_bg_grad 只存指针不拷贝
   （lv_style_gen.c: `.ptr = value`），放栈上函数一返回就成了野指针，
   绘制时读到垃圾 —— 现象就是雾带变成硬边方块，渐变完全不出来。
   LVGL 官方示例 lv_example_style_18.c 也明确标了这条 NOTE。 */
static lv_grad_dsc_t s_grad_in, s_grad_out;

static void fog_styles_init(void)
{
    if (s_fog_ready) return;

    lv_style_init(&s_fog_in);
    lv_style_set_bg_color(&s_fog_in, lv_color_white());
    lv_style_set_bg_opa(&s_fog_in, LV_OPA_COVER);
    memset(&s_grad_in, 0, sizeof(s_grad_in));
    s_grad_in.dir = LV_GRAD_DIR_VER;
    s_grad_in.stops_count = 2;
    s_grad_in.stops[0].color = lv_color_white(); s_grad_in.stops[0].opa = LV_OPA_TRANSP; s_grad_in.stops[0].frac = 0;
    s_grad_in.stops[1].color = lv_color_white(); s_grad_in.stops[1].opa = LV_OPA_COVER;  s_grad_in.stops[1].frac = 255;
    lv_style_set_bg_grad(&s_fog_in, &s_grad_in);

    lv_style_init(&s_fog_out);
    lv_style_set_bg_color(&s_fog_out, lv_color_white());
    lv_style_set_bg_opa(&s_fog_out, LV_OPA_COVER);
    memset(&s_grad_out, 0, sizeof(s_grad_out));
    s_grad_out.dir = LV_GRAD_DIR_VER;
    s_grad_out.stops_count = 2;
    s_grad_out.stops[0].color = lv_color_white(); s_grad_out.stops[0].opa = LV_OPA_COVER;  s_grad_out.stops[0].frac = 0;
    s_grad_out.stops[1].color = lv_color_white(); s_grad_out.stops[1].opa = LV_OPA_TRANSP; s_grad_out.stops[1].frac = 255;
    lv_style_set_bg_grad(&s_fog_out, &s_grad_out);

    s_fog_ready = true;
}

/* 一片白纱：容器里塞"淡入"和"淡出"两片，合起来是一条软边的雾带。
   容器本身透明，只当骨架用，拖动时两片跟着走。 */
static void fog_wisp(int x, int y, int w, int h, lv_opa_t peak, int amp, int phase)
{
    lv_obj_t *c = mk_box(s_fx, x, y, w, h);
    int half = h / 2;

    /* 两片在接缝处会重叠：各自 0.62*peak，合成后中间正好是 peak
       （1-(1-0.62p)^2 ≈ p）。不折这一下，接缝会亮出一条横线。 */
    lv_opa_t half_opa = (lv_opa_t)((peak * 62) / 100);

    lv_obj_t *a = mk_box(c, 0, 0, w, half);
    lv_obj_add_style(a, &s_fog_in, 0);
    lv_obj_set_style_bg_opa(a, half_opa, 0);

    lv_obj_t *b = mk_box(c, 0, half, w, h - half);
    lv_obj_add_style(b, &s_fog_out, 0);
    lv_obj_set_style_bg_opa(b, half_opa, 0);

    pt_t *p = pt_new(c, PT_MIST, x, y);
    if (!p) return;
    p->span  = (int16_t)w;
    p->amp   = (uint8_t)amp;
    p->phase = (uint8_t)phase;
}

/* 雾的排布：[x, y, w, h] + 峰值浓度 + 摆幅 + 相位，各自错开。
 *
 * 上一版是 12 条等宽薄纱铺满全屏 —— 每片都占满宽度、浓度又差不多，叠完
 * 就是"整体提亮 30%"，跟加一层白遮罩没区别，一点"团"的感觉都没有。
 * 现在改成 6 团**大块**：宽 250~360、高 110~130、浓度 96~140，位置和节奏
 * 全错开，同一时刻总有地方浓、有地方薄，才有雾在飘的感觉。 */
static const int16_t s_fog_box[6][4] = {
    {-70, -40, 340, 130},
    { 30, -20, 250, 120},
    {-50,  30, 300, 130},
    { 10,  80, 260, 120},
    {-80, 130, 340, 120},
    {-60, 176, 360, 110},
};
static const uint8_t s_fog_op[6]  = { 96, 118, 104, 126, 132, 140};
static const uint8_t s_fog_amp[6] = { 22,  16,  26,  18,  30,  24};
static const uint8_t s_fog_ph[6]  = {  0,  61, 113,  37,  88, 149};

static void fx_fog(int sw)
{
    fog_styles_init();

    for (int i = 0; i < 6; i++) {
        fog_wisp(LX(s_fog_box[i][0]), LY(s_fog_box[i][1]),
                 LX(s_fog_box[i][2]), LY(s_fog_box[i][3]),
                 s_fog_op[i], s_fog_amp[i], s_fog_ph[i]);
    }

    (void)sw;
}

static void build_fx(const wx_style_t *st, const sky_t *sk)
{
    if (!s_fx || !lv_obj_is_valid(s_fx)) return;

    if (s_fx_timer) {
        lv_timer_delete(s_fx_timer);
        s_fx_timer = NULL;
    }
    s_pt_n = 0;
    lv_obj_clean(s_fx);
    s_sun[0] = s_sun[1] = NULL;     /* lv_obj_clean 已经删掉旧天体，句柄必须清空 */
    s_moon[0] = s_moon[1] = NULL;

    /* 天体露不露脸看两件事：天气够不够晴（st->sun / st->moon）+ 这个钟点
       该谁上场。晴天半夜照样是月亮，不是大太阳。 */
    bool clear_sky = st->sun || st->moon;
    if (clear_sky && sk->sun_up) {
        sun_create(s_fx);
        sun_paint(sk->sun_x, sk->sun_y, sk->sun_ele);
    }
    if (clear_sky && !sk->sun_up) {
        moon_create(s_fx);
        moon_paint(sk->moon_x, sk->moon_y);
        for (int i = 0; i < st->stars && i < 26; i++) {
            int r = (esp_random() % 5 == 0) ? 1 : 0;
            int x = LX(10 + (int)(esp_random() % 200));
            int y = LY(6 + (int)(esp_random() % 118));
            lv_obj_t *dot = mk_box(s_fx, x, y, 2 + r * 2, 2 + r * 2);
            lv_obj_set_style_radius(dot, LV_RADIUS_CIRCLE, 0);
            lv_obj_set_style_bg_color(dot, lv_color_hex(0xFFF6D8), 0);
            lv_obj_set_style_bg_opa(dot, 150 + (lv_opa_t)(esp_random() % 80), 0);
        }
    }

    int sw = (int)lv_obj_get_width(lv_scr_act());
    int sh = (int)lv_obj_get_height(lv_scr_act());
    int wind = wind_grade();

    if (st->rain) fx_rain(wind, sw, sh);
    if (st->snow) fx_snow(wind, sw, sh);
    /* 雨雪天里风已经写在雨丝倾角和雪花速度里了，不再叠风纹，
       否则满屏横线会把雨搅浑 */
    if (!st->rain && !st->snow && wind >= 1) fx_wind(wind, sw, sh);
    if (st->fog) fx_fog(sw);

    if (s_pt_n > 0) {
        s_fx_timer = lv_timer_create(fx_timer_cb, 45, NULL);
    }

    /* 记下这一帧：sky_tick 靠它判断天体要不要挪、天光要不要重染 */
    s_sky_cur = *sk;
    s_day_painted = sk->sun_up;
}

/* 白天还是夜里：直接问天光模型，季节性的日出日落差才不会漏掉
   （固定的 19/6 在冬天会把 17:30 已经黑透的天算成白天）。
   时间没同步（NTP 还没回来）时按白天算，否则开机会先闪一下夜空。 */
static bool is_night_now(void)
{
    sky_t sk;
    sky_calc(&sk);
    return !sk.sun_up;
}

/* 高德夜间实况也返"晴"，要按本地时间翻成月亮，不然半夜显示大太阳 */
static const char *nightify(const char *icon)
{
    if (!is_night_now()) return icon;
    if (!strcmp(icon, "sun")) return "moon";
    if (!strcmp(icon, "sun_cloud")) return "moon_cloud";
    return icon;
}

/* B 键预览序列：0 = 自动（跟真实天气），其余强制指定。
   storm 排最后：它的雨丝倾角最大、遮罩最重，是"这套效果到底能到什么程度"的上限。 */
static const char *const s_preview[] = {
    NULL, "sun", "sun_cloud", "cloud", "overcast", "rain", "storm", "snow", "fog", "moon",
};
#define PREVIEW_COUNT ((int)(sizeof(s_preview) / sizeof(s_preview[0])))
static int s_preview_idx = 0;

static const char *current_icon(void)
{
    if (s_preview_idx > 0 && s_preview_idx < PREVIEW_COUNT) return s_preview[s_preview_idx];
    return nightify(s_data.icon[0] ? s_data.icon : "sun");
}

/* 雾天背景被刷成一片奶白，白字卡片会整个化掉 —— 这时候卡片改深色玻璃。
   其他天气（晴/阴/雨/雪）背景还是中间调，白卡片更好看，不动。 */
/* ── 天光层绘制 ─────────────────────────────────────────────
 *
 * 原来是整屏同一浓度平铺：早上 6:39 那档 0xE08A50 @ 88/255 等于给整张图
 * 盖了 35% 的暖白 —— 蓝天发灰、白云发粉、草地发黄，观感就是"蒙了层半透明
 * 白布"，实拍照片里一眼能看出来。天光本来只该作用在天空一侧，越靠近地平线
 * 越淡，所以改成竖向渐变。
 *
 * 但入夜后又不能只染天空：地面不压暗，草地会保持白天的亮绿，夜景是假的。
 * 于是让"底部浓度"随总浓度连续抬升（晨昏 ≈ 底部透明 → 深夜 ≈ 整屏压暗），
 * 跨昼夜时不会突然跳一层。
 */
/* 必须 static：lv_style_set_bg_grad 只存指针不拷贝（坑见 fog_styles_init）。
   用两块交替：LVGL 判断 style 属性"变没变"比的是指针，反复指回同一块内存
   会被当成没变而跳过重绘；交替还能避免绘制那一帧读到正在改的描述符。 */
static lv_grad_dsc_t s_sky_grad_pool[2];
static uint8_t s_sky_grad_idx;

/* 渐变底端的浓度：夜里抬起来把地面也压暗 */
static lv_opa_t sky_bottom_opa(const sky_t *sk)
{
    if (sk->sky_opa < 2) return LV_OPA_TRANSP;
    float night = ((float)sk->sky_opa - 90.0f) / 60.0f;   /* 0=晨昏 1=入夜 */
    if (night < 0.0f) night = 0.0f;
    if (night > 1.0f) night = 1.0f;
    return (lv_opa_t)((float)sk->sky_opa * (0.12f + 0.72f * night) + 0.5f);
}

static void sky_paint(const sky_t *sk)
{
    if (!s_sky || !lv_obj_is_valid(s_sky)) return;

    /* 白天：天光完全不参与，留着透明层不影响绘制 */
    if (sk->sky_opa < 2) {
        lv_obj_set_style_bg_opa(s_sky, LV_OPA_TRANSP, 0);
        return;
    }

    lv_opa_t bot = sky_bottom_opa(sk);
    float night = ((float)sk->sky_opa - 90.0f) / 60.0f;
    if (night < 0.0f) night = 0.0f;
    if (night > 1.0f) night = 1.0f;

    lv_grad_dsc_t *g = &s_sky_grad_pool[s_sky_grad_idx];
    s_sky_grad_idx ^= 1;
    memset(g, 0, sizeof(*g));
    g->dir = LV_GRAD_DIR_VER;
    g->stops_count = 2;
    g->stops[0].color = lv_color_hex(sk->sky_col);
    g->stops[0].opa   = sk->sky_opa;
    g->stops[0].frac  = 0;
    g->stops[1].color = lv_color_hex(sk->sky_col);
    g->stops[1].opa   = bot;
    /* 晨昏：150/255 ≈ 59% 高度淡到透明，正好落在地平线上；
       入夜后铺到屏幕底，把地面一起压暗 */
    g->stops[1].frac  = 150 + (int32_t)(105.0f * night);

    lv_obj_set_style_bg_color(s_sky, lv_color_hex(sk->sky_col), 0);
    lv_obj_set_style_bg_grad(s_sky, g, 0);
    lv_obj_set_style_bg_opa(s_sky, LV_OPA_COVER, 0);
    lv_obj_invalidate(s_sky);
}

/* 颜色亮度（0..255，按人眼权重） */
static int lum_of(uint32_t c)
{
    int r = (int)((c >> 16) & 0xFF);
    int g = (int)((c >> 8) & 0xFF);
    int b = (int)(c & 0xFF);
    return (r * 299 + g * 587 + b * 114) / 1000;
}

/* 估最终背景有多亮：底图 → 天光层 → 天气遮罩，逐层按不透明度混合。
   超过阈值就说明背景已经是奶白，白字会糊掉，必须换深字。
   阈值 145 是照着「雾 166、雪 162、阴 135、晴 130」这组实测值定的：
   只让真正发白的雾、雪翻面，阴天和晴天仍保持白字。 */
static bool bg_is_light(const wx_style_t *st, lv_opa_t wx_opa, const sky_t *sk)
{
    /* 雾、雪的遮罩本身就是亮灰，再加上雾带/雪花又压一层白，昼夜都发白。
       分层混合算不准这层叠加，直接判浅底更可靠。 */
    if (st->fog || st->snow) return true;

    float bg = 130.0f;                              /* 底图整体按中等亮度估 */
    /* 天光现在是渐变：顶部满浓度、底部(晨昏)透明，按上下均值折半算 */
    float sky_avg = ((float)sk->sky_opa + (float)sky_bottom_opa(sk)) / 2.0f;
    float as = sky_avg / 255.0f;
    bg = bg * (1.0f - as) + (float)lum_of(sk->sky_col) * as;
    float at = (float)wx_opa / 255.0f;
    bg = bg * (1.0f - at) + (float)lum_of(st->tint) * at;
    return bg >= 145.0f;
}

/* 改一段字的前后两层：正文色 + 底下那层描边色 */
static void text_recolor(text_t *t, uint32_t col, bool light)
{
    if (!t->l || !lv_obj_is_valid(t->l)) return;
    lv_obj_set_style_text_color(t->l, lv_color_hex(col), 0);
    if (t->sh && lv_obj_is_valid(t->sh)) {
        /* 深底：暗色压影配白字；浅底：白色描边把深字从雾里托出来 */
        lv_obj_set_style_text_color(t->sh, lv_color_hex(light ? 0xFFFFFF : C_SHADOW), 0);
        lv_obj_set_style_text_opa(t->sh, light ? 110 : 130, 0);
    }
}

/* 字色随背景翻面 + 卡片一并不透明起来。
   浅底时奶白卡片几乎看不见，把不透明度提到 150 才有个实心块；
   卡内文字固定深色（见 build_ui），所以这里不用动它们。 */
static void texts_tone(bool light)
{
    uint32_t cm = light ? C_TEXT_LT  : C_TEXT;
    uint32_t cd = light ? C_TEXT_LT2 : C_TEXT_DIM;

    text_recolor(&s_city,  cm, light);
    text_recolor(&s_time,  cm, light);
    text_recolor(&s_temp,  cm, light);
    text_recolor(&s_feels, cd, light);
    /* 三格数据在 85% 白块里，字色固定深色：跟着背景翻面反而会在白块上变成白字 */
    text_recolor(&s_hum,   C_TEXT_LT,  false);
    text_recolor(&s_wind,  C_TEXT_LT,  false);
    text_recolor(&s_pres,  C_TEXT_LT,  false);
    for (int i = 0; i < 3; i++) text_recolor(&s_titles[i], C_TEXT_LT2, false);
    (void)cd;

    for (int i = 0; i < 2; i++) {
        if (!s_div[i] || !lv_obj_is_valid(s_div[i])) continue;
        lv_obj_set_style_bg_color(s_div[i], lv_color_hex(light ? C_TEXT_LT : C_DIVIDER), 0);
        lv_obj_set_style_bg_opa(s_div[i], light ? 96 : 70, 0);
    }

    for (int i = 0; i < 3; i++) {
        lv_obj_t *c = s_cards[i];
        if (!c || !lv_obj_is_valid(c)) continue;
        lv_obj_set_style_bg_color(c, lv_color_hex(C_CARD_BG), 0);
        lv_obj_set_style_bg_opa(c, light ? 176 : 132, 0);
        lv_obj_set_style_border_color(c, lv_color_hex(light ? C_TEXT_LT : 0xFFFFFF), 0);
        lv_obj_set_style_border_opa(c, light ? 36 : 70, 0);
    }
}

/* 换天气外观：只改天光层/遮罩层/叠加层，底图一个像素都不动。
   调用方必须已持 LVGL 锁。 */
static void apply_weather_style(void)
{
    const char *icon = current_icon();
    if (!strcmp(icon, s_cur_icon)) return;
    strlcpy(s_cur_icon, icon, sizeof(s_cur_icon));

    wx_style_t st = style_of(icon);
    sky_t sk;
    sky_calc(&sk);

    /* 天光层：晨昏夜的颜色和浓度全从这儿来（内部走竖向渐变） */
    sky_paint(&sk);
    /* 夜里天光已经很暗，天气遮罩按夜色比例打折，避免叠成死黑 */
    lv_opa_t wx_opa = LV_OPA_TRANSP;
    if (st.tint) {
        float keep = 1.0f - (float)sk.sky_opa / 255.0f * 0.55f;
        wx_opa = (lv_opa_t)((float)st.tint_opa * keep + 0.5f);
    }
    if (s_tint && lv_obj_is_valid(s_tint)) {
        lv_obj_set_style_bg_color(s_tint, lv_color_hex(st.tint), 0);
        lv_obj_set_style_bg_opa(s_tint, wx_opa, 0);
    }
    texts_tone(bg_is_light(&st, wx_opa, &sk));
    build_fx(&st, &sk);
    ESP_LOGI(TAG, "天气外观: %s 天光=%06x/%d 遮罩=%06x/%d 太阳=%d(%d,%d) 月亮=%d(%d,%d) 雨=%d 雪=%d 星=%d%s",
             icon, (unsigned)sk.sky_col, (int)sk.sky_opa, (unsigned)st.tint, (int)wx_opa,
             (int)sk.sun_up, sk.sun_x, sk.sun_y, (int)sk.moon_up, sk.moon_x, sk.moon_y,
             st.rain, st.snow, st.stars, s_preview_idx ? " (预览)" : "");
}

/* 时间往前走了：太阳/月亮挪位置、天空换色。
   每天只有 1px/3.6min 的位移，所以每次都算、但只在真的变了才碰 LVGL。 */
static void sky_tick(void)
{
    if (!s_sky || !lv_obj_is_valid(s_sky)) return;

    sky_t sk;
    sky_calc(&sk);

    /* 昼夜交替（日落 / 天亮）要换一套天体，挪位置解决不了，整层重建 */
    if (sk.sun_up != s_day_painted) {
        s_cur_icon[0] = '\0';       /* 让 apply_weather_style 不早退 */
        apply_weather_style();
        return;
    }

    bool moved = (sk.sun_x != s_sky_cur.sun_x) || (sk.sun_y != s_sky_cur.sun_y) ||
                 (sk.moon_x != s_sky_cur.moon_x) || (sk.moon_y != s_sky_cur.moon_y) ||
                 (sk.sun_col != s_sky_cur.sun_col) ||
                 abs((int)sk.sky_opa - (int)s_sky_cur.sky_opa) >= 2;
    if (!moved) return;

    sky_paint(&sk);
    if (sk.sun_up) sun_paint(sk.sun_x, sk.sun_y, sk.sun_ele);
    if (sk.moon_up) moon_paint(sk.moon_x, sk.moon_y);
    s_sky_cur = sk;
}

/* ── 界面构建（调用方必须已持 LVGL 锁） ─────────────────── */

static void clear_ui(void)
{
    if (s_fx_timer) {
        lv_timer_delete(s_fx_timer);
        s_fx_timer = NULL;
    }
    s_pt_n = 0;
    if (s_root && lv_obj_is_valid(s_root)) {
        lv_obj_delete(s_root);
    }
    s_root = s_bg = s_sky = s_tint = s_fx = NULL;
    s_sun[0] = s_sun[1] = NULL;
    s_moon[0] = s_moon[1] = NULL;
    memset(&s_sky_cur, 0, sizeof(s_sky_cur));
    s_day_painted = false;
    memset(&s_city, 0, sizeof(s_city));
    memset(&s_time, 0, sizeof(s_time));
    memset(&s_temp, 0, sizeof(s_temp));
    memset(&s_feels, 0, sizeof(s_feels));
    memset(&s_hum, 0, sizeof(s_hum));
    memset(&s_wind, 0, sizeof(s_wind));
    memset(&s_pres, 0, sizeof(s_pres));
    memset(s_p_lbl, 0, sizeof(s_p_lbl));
    memset(s_p_val, 0, sizeof(s_p_val));
    memset(s_titles, 0, sizeof(s_titles));
    s_div[0] = s_div[1] = NULL;
    s_blocks[0] = s_blocks[1] = s_blocks[2] = NULL;
    s_cur_icon[0] = '\0';
}

static void build_ui(void)
{
    if (!eeui_port_lvgl_lock(500)) {
        ESP_LOGW(TAG, "获取 LVGL 锁失败，跳过建页");
        return;
    }
    clear_ui();

    int sw = lv_obj_get_width(lv_scr_act());
    int sh = lv_obj_get_height(lv_scr_act());
    /* 记录本屏尺寸：后续所有坐标走 LX/LY 换算（240x320 即整体纵向拉开） */
    if (sw < 1) sw = W_APP_W;
    if (sh < 1) sh = W_APP_H;
    s_lw = sw;
    s_lh = sh;

    s_root = mk_box(lv_scr_act(), 0, 0, sw, sh);
    lv_obj_set_style_bg_color(s_root, lv_color_hex(0x2E7BC4), 0);
    lv_obj_set_style_bg_opa(s_root, LV_OPA_COVER, 0);

    /* 背景插画铺满：横向按屏宽、纵向按屏高缩放（240x240 屏即 1:1）。
       240x320 上纵向拉伸到 320，插画元素与文字同步拉开，不会露出底色条。 */
    s_bg = lv_image_create(s_root);
    lv_image_set_src(s_bg, &weather_bg);
    /* 缩放基准点固定在左上角，否则 LVGL 以中心为 pivot 放大：
       240x320 上会上下各溢出 40px，顶部内容被裁掉。 */
    lv_obj_set_size(s_bg, sw, sh);
    lv_image_set_pivot(s_bg, 0, 0);
    lv_image_set_scale_x(s_bg, (uint32_t)(256 * sw / W_APP_W));
    lv_image_set_scale_y(s_bg, (uint32_t)(256 * sh / W_APP_H));
    lv_obj_set_pos(s_bg, 0, 0);

    /* 天光层：按当前时刻给整张图上色（晨昏夜）。压在底图之上、天气遮罩之下，
       底图本身不染色，"图片始终不变"这条继续守住。 */
    s_sky = mk_box(s_root, 0, 0, sw, sh);
    lv_obj_set_style_bg_color(s_sky, lv_color_hex(0xBFD6E2), 0);
    lv_obj_set_style_bg_opa(s_sky, LV_OPA_TRANSP, 0);

    /* 天气遮罩：阴/雨/雪/雾靠它压灰。底色由 style_of 给，
       夜色不在这里做（交给天光层），否则两层叠起来会黑得看不清字。 */
    s_tint = mk_box(s_root, 0, 0, sw, sh);
    lv_obj_set_style_bg_opa(s_tint, LV_OPA_TRANSP, 0);

    /* 太阳/月亮/雨雪星点层：压在遮罩之上、文字之下 */
    s_fx = mk_box(s_root, 0, 0, sw, sh);
    lv_obj_set_style_bg_opa(s_fx, LV_OPA_TRANSP, 0);

    /* 顶部：城市 + 时间（坐标与原版式一致，未改动） */
    char city_buf[24];
    snprintf(city_buf, sizeof(city_buf), "%s",
             s_data.city[0] ? s_data.city : s_cities[s_city_idx].name);
    s_city = mk_text(s_root, city_buf, &font_puhui_16_4, C_TEXT, true,
                     LX(14), LY(10), 0, LV_TEXT_ALIGN_LEFT);
    s_time = mk_text(s_root, "--:--", &font_puhui_16_4, C_TEXT, true, 0, LY(10), 0,
                     LV_TEXT_ALIGN_LEFT);
    lv_obj_align(s_time.l, LV_ALIGN_TOP_RIGHT, -LX(14), LY(10));
    if (s_time.sh) lv_obj_align(s_time.sh, LV_ALIGN_TOP_RIGHT, -LX(13), LY(11));

    /* 大温度（72px 数字字体，字高 57） */
    s_temp = mk_text(s_root, "--°", &font_weather_num_72, C_TEXT, true,
                     LX(12), LY(26), 0, LV_TEXT_ALIGN_LEFT);

    /* 体感 */
    s_feels = mk_text(s_root, "体感 --°", &font_puhui_16_4, C_TEXT_DIM, true,
                      LX(14), LY(92), 0, LV_TEXT_ALIGN_LEFT);

    /* 湿度 / 风速 / 气压：三块白底数据块。
       原来是三列无底色文字直接压在云上——云一白、字一浅就读不清，
       标签和数值还一样大。现在每格 85% 白底 + 亮边，标签 16 dim、数值 22 深字，
       压在云上、雪上、夜天上都读得清。竖分隔线随旧版式一起去掉。 */
    static const char *const titles[3] = {"湿度", "风速", "气压"};
    static const char *const val0[3] = {"--%", "--", "--"};
    static const int blk_x[3] = {12, 87, 162};
    const int blk_w = LX(66);
    for (int i = 0; i < 3; i++) {
        lv_obj_t *blk = mk_box(s_root, LX(blk_x[i]), LY(112), blk_w, LY(50));
        lv_obj_set_style_radius(blk, 12, 0);
        lv_obj_set_style_bg_color(blk, lv_color_hex(0xFFFFFF), 0);
        lv_obj_set_style_bg_opa(blk, 216, 0);
        lv_obj_set_style_border_width(blk, 1, 0);
        lv_obj_set_style_border_color(blk, lv_color_hex(0xFFFFFF), 0);
        lv_obj_set_style_border_opa(blk, 235, 0);
        s_blocks[i] = blk;
        s_div[i] = NULL;
        s_titles[i] = mk_text(blk, titles[i], &font_puhui_16_4, C_TEXT_LT2, false,
                              0, LY(2), blk_w, LV_TEXT_ALIGN_CENTER);
    }
    s_hum = mk_text(s_blocks[0], val0[0], &font_puhui_22_4, C_TEXT_LT, false,
                    0, LY(20), blk_w, LV_TEXT_ALIGN_CENTER);
    s_wind = mk_text(s_blocks[1], val0[1], &font_puhui_22_4, C_TEXT_LT, false,
                     0, LY(20), blk_w, LV_TEXT_ALIGN_CENTER);
    s_pres = mk_text(s_blocks[2], val0[2], &font_puhui_22_4, C_TEXT_LT, false,
                     0, LY(20), blk_w, LV_TEXT_ALIGN_CENTER);

    /* 底部三格：午后 / 傍晚 / 夜间
       版式沿用原版：68x52、白色 56 透明度、白字、间距 74。
       唯一改动是整排落在 base+182 而不是 base+162——底图里小房子占
       y=150~180，放在 162 会正好盖住门和窗。182 起，房子完整露出。 */
    static const char *const labels[3] = {"午后", "傍晚", "夜间"};
    int card_x[3] = {LX(12), LX(86), LX(160)};
    for (int i = 0; i < 3; i++) {
        lv_obj_t *card = mk_box(s_root, card_x[i], LY(178), LX(CARD_W), LY(CARD_H));
        s_cards[i] = card;
        lv_obj_set_style_radius(card, 12, 0);
        lv_obj_set_style_bg_color(card, lv_color_hex(C_CARD_BG), 0);
        lv_obj_set_style_bg_opa(card, 56, 0);
        lv_obj_set_style_border_width(card, 1, 0);
        lv_obj_set_style_border_color(card, lv_color_hex(0xFFFFFF), 0);
        lv_obj_set_style_border_opa(card, 70, 0);

        /* 卡片底是奶白，字必须用深色：原来的白字压在奶白卡上等于没有 */
        s_p_lbl[i] = mk_text(card, labels[i], &font_puhui_16_4, C_TEXT_LT2, false,
                             0, LY(3), LX(CARD_W), LV_TEXT_ALIGN_CENTER);
        s_p_val[i] = mk_text(card, "-- --°", &font_puhui_16_4, C_TEXT_LT, false,
                             0, LY(22), LX(CARD_W), LV_TEXT_ALIGN_CENTER);
    }

    /* 提示行取消：卡片下移到 182 后占 182~234，屏幕剩不下 16px 给底部提示。
       取数失败的提示改走「体感」那一行，不额外占位置。 */

    /* 首帧按当前已知天气上色（未知时按晴天）。必须在锁内调用，
       它要建太阳/雨丝这些对象。 */
    apply_weather_style();

    eeui_port_lvgl_unlock();
}

static void update_clock(void)
{
    int64_t now = esp_timer_get_time();
    if (now - s_last_clock_us < 1000 * 1000) return;
    s_last_clock_us = now;
    if (!text_ok(&s_time)) return;

    time_t t = time(NULL);
    struct tm tmv;
    localtime_r(&t, &tmv);
    char buf[8];
    snprintf(buf, sizeof(buf), "%02d:%02d", tmv.tm_hour, tmv.tm_min);
    text_set(&s_time, buf);
}

/* ── 数据 ───────────────────────────────────────────────── */

static void jstr(cJSON *obj, const char *key, char *dst, size_t n, const char *fallback)
{
    cJSON *it = cJSON_GetObjectItem(obj, key);
    const char *v = (it && cJSON_IsString(it) && it->valuestring) ? it->valuestring : fallback;
    snprintf(dst, n, "%s", v ? v : "");
}

static void apply_data(void)
{
    if (!eeui_port_lvgl_lock(500)) return;
    char buf[48];

    if (text_ok(&s_city)) {
        text_set(&s_city, s_data.city[0] ? s_data.city : s_cities[s_city_idx].name);
    }
    if (text_ok(&s_temp)) {
        snprintf(buf, sizeof(buf), "%s°", s_data.temp);
        text_set(&s_temp, buf);
    }
    if (text_ok(&s_feels)) {
        /* 保持原版式的单行「体感 X°」。天气现象不往这里塞——
           文字一变长就会顶到右边的太阳/云，布局跟着变形。 */
        snprintf(buf, sizeof(buf), "体感 %s°", s_data.feels);
        text_set(&s_feels, buf);
    }
    if (text_ok(&s_hum)) {
        snprintf(buf, sizeof(buf), "%s%%", s_data.humidity);
        text_set(&s_hum, buf);
    }
    if (text_ok(&s_wind)) {
        /* 只留数字：22px 字号下 "4.4m/s" 宽 70px，会顶出 66px 的白块。
           单位由固定标签承载（风速 / 气压），数值只负责数字本身 */
        snprintf(buf, sizeof(buf), "%s", s_data.wind_speed[0] ? s_data.wind_speed : "--");
        text_set(&s_wind, buf);
    }
    if (text_ok(&s_pres)) {
        snprintf(buf, sizeof(buf), "%s", s_data.pressure[0] ? s_data.pressure : "--");
        text_set(&s_pres, buf);
    }
    for (int i = 0; i < 3; i++) {
        if (i >= s_data.period_count) continue;
        if (text_ok(&s_p_lbl[i])) text_set(&s_p_lbl[i], s_data.periods[i].label);
        if (text_ok(&s_p_val[i])) {
            snprintf(buf, sizeof(buf), "%s %s°", s_data.periods[i].weather,
                     s_data.periods[i].temp);
            text_set(&s_p_val[i], buf);
        }
    }
    apply_weather_style();
    eeui_port_lvgl_unlock();
}

static int http_get_str(const char *url, char *out, size_t out_size)
{
    esp_http_client_config_t cfg = {
        .url = url,
        /* 12s：服务端整条链路兜底 6.5s，这里留一倍余量。
           原来 8s 和服务端的 8s 上游超时撞了个正着 —— 数据算出来了，
           设备已经放弃，屏上显示"天气获取失败"。 */
        .timeout_ms = 12000,
        .buffer_size = 1024,
        .buffer_size_tx = 512,
        // 挂载证书 bundle，HTTPS 请求才能校验服务器证书
        .crt_bundle_attach = esp_crt_bundle_attach,
    };
    esp_http_client_handle_t cli = esp_http_client_init(&cfg);
    if (!cli) return -1;

    int ret = -1;
    if (esp_http_client_open(cli, 0) == ESP_OK) {
        esp_http_client_fetch_headers(cli);
        int total = 0;
        while (total < (int)out_size - 1) {
            int r = esp_http_client_read(cli, out + total, out_size - 1 - total);
            if (r <= 0) break;
            total += r;
        }
        out[total] = '\0';
        int status = esp_http_client_get_status_code(cli);
        ret = (status == 200) ? total : -2;
        esp_http_client_close(cli);
    }
    esp_http_client_cleanup(cli);
    return ret;
}

static bool parse_and_store(const char *json)
{
    cJSON *root = cJSON_Parse(json);
    if (!root) return false;

    cJSON *ok = cJSON_GetObjectItem(root, "ok");
    if (!cJSON_IsTrue(ok)) {
        cJSON_Delete(root);
        return false;
    }

    weather_data_t d;
    memset(&d, 0, sizeof(d));
    jstr(root, "city", d.city, sizeof(d.city), "");
    jstr(root, "weather", d.weather, sizeof(d.weather), "");
    jstr(root, "icon", d.icon, sizeof(d.icon), "sun");
    jstr(root, "temp", d.temp, sizeof(d.temp), "--");
    jstr(root, "feels", d.feels, sizeof(d.feels), "--");
    jstr(root, "humidity", d.humidity, sizeof(d.humidity), "--");
    jstr(root, "wind_dir", d.wind_dir, sizeof(d.wind_dir), "");
    jstr(root, "wind_speed", d.wind_speed, sizeof(d.wind_speed), "--");
    jstr(root, "pressure", d.pressure, sizeof(d.pressure), "");

    cJSON *periods = cJSON_GetObjectItem(root, "periods");
    if (cJSON_IsArray(periods)) {
        int n = cJSON_GetArraySize(periods);
        if (n > 3) n = 3;
        for (int i = 0; i < n; i++) {
            cJSON *p = cJSON_GetArrayItem(periods, i);
            jstr(p, "label", d.periods[i].label, sizeof(d.periods[i].label), "");
            jstr(p, "weather", d.periods[i].weather, sizeof(d.periods[i].weather), "");
            jstr(p, "temp", d.periods[i].temp, sizeof(d.periods[i].temp), "--");
        }
        d.period_count = n;
    }
    cJSON_Delete(root);

    s_data = d;
    return true;
}

/* 取数失败等状态提示：写进「体感」那一行，不额外占版面。
   自己拿锁，调用方不用管。 */
static void set_status(const char *msg)
{
    if (!eeui_port_lvgl_lock(300)) return;
    if (text_ok(&s_feels)) text_set(&s_feels, msg);
    eeui_port_lvgl_unlock();
}

static void fetch_task(void *arg)
{
    (void)arg;
    char url[192];
    char *buf = malloc(4096);
    if (!buf) {
        s_fetching = false;
        vTaskDelete(NULL);
        return;
    }

    const char *base = websocket_get_http_base();
    if (!base || !base[0]) {
        ESP_LOGW(TAG, "服务端地址未就绪，天气取数跳过");
        set_status("未连接服务端");
        free(buf);
        s_fetching = false;
        vTaskDelete(NULL);
        return;
    }

    snprintf(url, sizeof(url), "%s/sdk/weather?city=%s", base, s_cities[s_city_idx].adcode);
    ESP_LOGI(TAG, "取天气: %s", url);
    int n = http_get_str(url, buf, 4096);
    if (n <= 0) {
        /* 局域网偶发超时（服务器正好在忙）留一次机会：等 400ms 再来一遍。
           两次都失败才提示用户，别让一次抖动就把界面停到"获取失败"。 */
        ESP_LOGW(TAG, "天气请求失败 code=%d，300ms 后重试", n);
        vTaskDelay(pdMS_TO_TICKS(300));
        n = http_get_str(url, buf, 4096);
    }
    if (n <= 0) {
        ESP_LOGW(TAG, "天气请求失败 code=%d", n);
        set_status("天气获取失败，短按重试");
    } else if (!parse_and_store(buf)) {
        ESP_LOGW(TAG, "天气 JSON 解析失败");
        set_status("天气获取失败，短按重试");
    } else {
        ESP_LOGI(TAG, "%s %s°C 体感%s° 湿度%s%% 风%s m/s 气压%s icon=%s 时段%d",
                 s_data.city, s_data.temp, s_data.feels, s_data.humidity,
                 s_data.wind_speed, s_data.pressure[0] ? s_data.pressure : "--",
                 s_data.icon, s_data.period_count);
        apply_data();
    }

    free(buf);
    s_fetching = false;
    vTaskDelete(NULL);
}

static void start_fetch(void)
{
    if (s_fetching) return;
    s_fetching = true;
    /* 栈优先放内部 RAM：网络 + cJSON 递归解析在 flash 关 cache 期间
       访问 PSRAM 栈会触发 IDF 断言（见 launcher.c 的说明） */
    TaskHandle_t h = NULL;
    if (xTaskCreatePinnedToCore(fetch_task, "wx_fetch", 8192, NULL, 3, &h,
                                BOARD_TASK_CORE_0) != pdPASS) {
        /* 内部 RAM 紧张时的兜底：PSRAM 栈。取数是纯 HTTP 读 + cJSON 解析，
           不写 flash（无 NVS/文件写入），PSRAM 栈安全。 */
        ESP_LOGW(TAG, "内部栈不足，取数任务回退 PSRAM 栈");
        if (xTaskCreatePinnedToCoreWithCaps(fetch_task, "wx_fetch", 8192, NULL, 3,
                                            &h, BOARD_TASK_CORE_0,
                                            MALLOC_CAP_SPIRAM) != pdPASS) {
            ESP_LOGE(TAG, "创建天气取数任务失败（内部/PSRAM 均不足）");
            s_fetching = false;
            set_status("内存不足，短按重试");
        }
    }
}

/* ── 入口 ───────────────────────────────────────────────── */

void weather_app_enter(void)
{
    if (!display_has_graphic()) return;
    const board_config_t *cfg = board_get_config();
    if (!cfg) return;

    int gpio_a = cfg->volume_up_gpio;
    int gpio_b = cfg->volume_down_gpio;
    int gpio_boot = cfg->wake_button_gpio;
    if (gpio_boot < 0) {
        ESP_LOGW(TAG, "板型未配置 BOOT 键，天气页无法退出");
        return;
    }

    ESP_LOGI(TAG, "进入天气页");
    keys_set_game_mode(true);
    eeui_port_set_ui_suspended(true);

    memset(&s_data, 0, sizeof(s_data));
    s_preview_idx = 0;          /* 每次进来都回到"跟实况"，别停在上次预览的雨雪里 */
    s_demo_idx = 0;             /* 时相演示也回到真实时间 */
    s_hour_override = -1.0f;
    s_last_clock_us = 0;
    build_ui();
    start_fetch();

    /* 从功能菜单进入时 BOOT 还按着：先等松手，避免立刻被当成确认/长按 */
    int64_t wait_us = esp_timer_get_time();
    while (gpio_get_level(gpio_boot) == 0 &&
           (esp_timer_get_time() - wait_us) < 3000 * 1000) {
        vTaskDelay(pdMS_TO_TICKS(20));
    }

    keys_edge_t ea, eb, ebt;
    keys_edge_init(&ea, gpio_a);
    keys_edge_init(&eb, gpio_b);
    keys_edge_init(&ebt, gpio_boot);
    keys_edge_sync(&ea);
    keys_edge_sync(&eb);
    keys_edge_sync(&ebt);

    int64_t boot_press_us = 0;
    int64_t a_press_us = 0;
    int64_t last_confirm_us = 0;
    int64_t sky_us = 0;
    bool done = false;

    while (!done) {
        int ev_a = keys_edge_poll(&ea);
        int ev_b = keys_edge_poll(&eb);
        int ev_t = keys_edge_poll(&ebt);
        int64_t now = esp_timer_get_time();

        if (eeui_port_missed_call_visible() || eeui_port_msg_popup_visible() ||
            eeui_port_ota_visible()) {
            vTaskDelay(pdMS_TO_TICKS(20));
            continue;
        }

        if (ev_a == KEYS_EDGE_PRESS) {
            a_press_us = now;
        } else if (ev_a == KEYS_EDGE_RELEASE && a_press_us != 0) {
            int64_t held = now - a_press_us;
            a_press_us = 0;
            if (held >= W_LONG_PRESS_US) {
                /* 长按 A：时相演示。太阳一整天才挪 200 多像素，肉眼没法验证，
                   这里把"假装现在几点"按整点走一圈，最后一格回到真实时间。 */
                s_demo_idx = (s_demo_idx + 1) % (DEMO_COUNT + 1);
                if (s_demo_idx > 0) {
                    s_hour_override = s_demo_hours[s_demo_idx - 1];
                    int hh = (int)s_hour_override;
                    int mm = (int)((s_hour_override - (float)hh) * 60.0f + 0.5f);
                    char msg[24];
                    snprintf(msg, sizeof(msg), "时相演示 %02d:%02d", hh, mm);
                    set_status(msg);
                    ESP_LOGI(TAG, "时相演示：%02d:%02d（真实时间不受影响）", hh, mm);
                } else {
                    s_hour_override = -1.0f;
                    set_status("时相：跟随真实时间");
                    ESP_LOGI(TAG, "时相演示结束，回到真实时间");
                }
                if (eeui_port_lvgl_lock(300)) {
                    s_cur_icon[0] = '\0';   /* 强制按新时刻重画天体与天光 */
                    apply_weather_style();
                    eeui_port_lvgl_unlock();
                }
                vTaskDelay(pdMS_TO_TICKS(120));   /* 吃掉长按末尾的抖动 */
            } else {
                s_city_idx = (s_city_idx + 1) % CITY_COUNT;
                ESP_LOGI(TAG, "切换城市：%s", s_cities[s_city_idx].name);
                start_fetch();
            }
        }
        if (ev_b == KEYS_EDGE_PRESS) {
            /* 预览用的：不用等天气变，按键就能把 8 种状态过一遍 */
            s_preview_idx = (s_preview_idx + 1) % PREVIEW_COUNT;
            ESP_LOGI(TAG, "外观预览：%s",
                     s_preview[s_preview_idx] ? s_preview[s_preview_idx] : "自动（跟实况）");
            if (eeui_port_lvgl_lock(200)) {
                apply_weather_style();
                eeui_port_lvgl_unlock();
            }
        }

        if (ev_t == KEYS_EDGE_PRESS) {
            boot_press_us = now;
        } else if (ev_t == KEYS_EDGE_RELEASE && boot_press_us != 0) {
            int64_t held = now - boot_press_us;
            boot_press_us = 0;
            if (last_confirm_us != 0 && now - last_confirm_us < 250 * 1000) {
                ESP_LOGW(TAG, "忽略过快的第二次按键（%lld ms）",
                         (long long)((now - last_confirm_us) / 1000));
            } else {
                last_confirm_us = now;
                if (held >= W_LONG_PRESS_US) {
                    done = true;
                } else {
                    ESP_LOGI(TAG, "手动刷新天气");
                    start_fetch();
                }
            }
        }

        if (eeui_port_lvgl_lock(200)) {
            update_clock();
            /* 天光每秒推进一次：太阳/月亮挪位置、天空换色。
               位移极慢（1px / 3.6min），所以 sky_tick 内部只在真的变了才碰 LVGL */
            if (now - sky_us >= 1000 * 1000) {
                sky_us = now;
                sky_tick();
            }
            eeui_port_lvgl_unlock();
        }

        vTaskDelay(pdMS_TO_TICKS(20));
    }

    if (eeui_port_lvgl_lock(500)) {
        clear_ui();
        eeui_port_lvgl_unlock();
    }
    keys_set_game_mode(false);
    eeui_port_set_ui_suspended(false);

    /* 退出前确认 BOOT 已松开，避免尾沿被 wakeup 当成短按唤醒 */
    for (int i = 0; i < 100 && gpio_get_level(gpio_boot) == 0; i++) {
        vTaskDelay(pdMS_TO_TICKS(10));
    }
    wakeup_suppress_button_wakeup(600);

    ESP_LOGI(TAG, "退出天气页");
}
