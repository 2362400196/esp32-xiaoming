/**
 * lua_lvgl.c — LVGL 8.4 Lua binding（完整 userdata + 类型检查）
 *
 * 从 esp-claw lua_module_lvgl 借鉴设计思路：
 *   - 使用 lua_newuserdata + metatable 替代 lua_pushlightuserdata
 *   - 所有操作函数通过 luaL_checkudata 做类型验证
 *   - 传错类型时抛 Lua 错误而非崩溃
 *   - 所有 LVGL 操作都通过 eeui_port_lvgl_lock/unlock 加锁保护
 *   - 创建的容器对象默认全屏白色背景，覆盖整个屏幕
 */
#include "lua.h"
#include "lauxlib.h"
#include "lualib.h"
#include "lvgl.h"
#include "esp_log.h"
#include "eeui_port.h"
#include "config.h"
#include "ui_theme.h"
#include <string.h>
#include <stdio.h>
#include "esp_heap_caps.h"
#include "freertos/FreeRTOS.h"
#include "freertos/task.h"

/* 固件内置中文字体（16px，来自 fonts/font_puhui_16_4.c），
 * 供 lv.set_style_text_font(obj, "puhui") 使用——Lua 脚本默认字体无中文字符集 */
/* 固件内置中文字体（16px，来自 fonts/font_puhui_16_4.c） */
extern const lv_font_t font_puhui_16_4;
/* 电子书阅读大字体（22px 常用字集，缺失字回退 16px，来自 fonts/font_puhui_22_4.c） */
extern const lv_font_t font_puhui_22_4;

/* 元表名称（用于类型检查） */
#define LVGL_UD_MT "lvgl.obj"

/* Lua 脚本执行标志：执行中禁止 lua_lvgl_reset 清理对象（竞态保护） */
static volatile int s_lua_executing = 0;

void lua_lvgl_set_executing(bool executing)
{
    s_lua_executing = executing ? 1 : 0;
}

/* LVGL 锁保护宏：自动加锁/解锁，获取失败时跳过操作 */
#define LVGL_LOCK()   eeui_port_lvgl_lock(2000)
#define LVGL_UNLOCK() eeui_port_lvgl_unlock()

/* 跟踪所有 Lua 创建的 LVGL 对象，用于清理 */
#define MAX_LUA_OBJS 256
static lv_obj_t *s_lua_objects[MAX_LUA_OBJS];
static int s_lua_object_count = 0;

/* 注册一个 Lua 创建的 LVGL 对象 */
void lua_lvgl_track_obj(lv_obj_t *obj)
{
    if (obj && s_lua_object_count < MAX_LUA_OBJS) {
        s_lua_objects[s_lua_object_count++] = obj;
    }
}

/* 从跟踪数组中移除已删除的对象（l_obj_del 调用） */
void lua_lvgl_untrack_obj(lv_obj_t *obj)
{
    for (int i = 0; i < s_lua_object_count; i++) {
        if (s_lua_objects[i] == obj) {
            s_lua_objects[i] = NULL;
            break;
        }
    }
}

/* 删除所有 Lua 创建的 LVGL 对象，恢复屏幕 */
void lua_lvgl_reset(void)
{
    static const char *TAG = "lua_lvgl";

    // 竞态保护：Lua 脚本执行中不清理（脚本可能在操作刚创建的对象），
    // 由调用方（lua_commands.c）在执行前后置位
    if (s_lua_executing) {
        ESP_LOGI(TAG, "Lua 脚本执行中，跳过对象清理");
        return;
    }

    if (s_lua_object_count == 0) {
        ESP_LOGD(TAG, "无 Lua 对象需要清理");
        return;
    }

    ESP_LOGI(TAG, "开始清理 %d 个 Lua LVGL 对象", s_lua_object_count);

    if (!LVGL_LOCK()) {
        ESP_LOGW(TAG, "LVGL 锁获取失败（2s 超时），无法清理对象");
        return;
    }

    int deleted = 0;
    for (int i = 0; i < s_lua_object_count; i++) {
        if (s_lua_objects[i] && lv_obj_is_valid(s_lua_objects[i])) {
            lv_obj_del(s_lua_objects[i]);
            deleted++;
        }
        s_lua_objects[i] = NULL;
        /* 每删 20 个对象让出一次调度（不喂狗：当前任务未订阅看门狗，调用会刷错误日志） */
        if (i > 0 && i % 20 == 0) {
            vTaskDelay(pdMS_TO_TICKS(5));
        }
    }
    s_lua_object_count = 0;

    /* 刷新屏幕，恢复 EEUI 底层显示 */
    lv_obj_invalidate(lv_scr_act());

    LVGL_UNLOCK();

    ESP_LOGI(TAG, "已删除 %d 个对象，恢复 EEUI 显示", deleted);

    /* 强制恢复 EEUI 表情和状态显示 */
    vTaskDelay(pdMS_TO_TICKS(50));
    display_show_emotion("休息中");
    display_show_status("等待唤醒...");
}

/* ==================== 工具函数 ==================== */

static lv_obj_t *lvgl_check_obj(lua_State *L, int index)
{
    void *ud = luaL_checkudata(L, index, LVGL_UD_MT);
    return *(lv_obj_t **)ud;
}

static void lvgl_push_obj(lua_State *L, lv_obj_t *obj)
{
    lv_obj_t **ud = (lv_obj_t **)lua_newuserdata(L, sizeof(lv_obj_t *));
    *ud = obj;
    luaL_setmetatable(L, LVGL_UD_MT);
}

/* 从 {r,g,b} table 提取 lv_color_t */
static lv_color_t lvgl_check_color(lua_State *L, int index)
{
    if (!lua_istable(L, index)) {
        return lv_color_make(0, 0, 0);
    }
    lua_rawgeti(L, index, 1); uint8_t r = (uint8_t)lua_tointeger(L, -1); lua_pop(L, 1);
    lua_rawgeti(L, index, 2); uint8_t g = (uint8_t)lua_tointeger(L, -1); lua_pop(L, 1);
    lua_rawgeti(L, index, 3); uint8_t b = (uint8_t)lua_tointeger(L, -1); lua_pop(L, 1);
    return lv_color_make(r, g, b);
}

/* ==================== 运行时函数 ==================== */

static int l_scr_act(lua_State *L)
{
    lvgl_push_obj(L, lv_scr_act());
    return 1;
}

static int l_scr_load(lua_State *L)
{
    lv_obj_t *scr = lvgl_check_obj(L, 1);
    if (LVGL_LOCK()) {
        lv_scr_load(scr);
        LVGL_UNLOCK();
    }
    return 0;
}

static int l_disp_hor_res(lua_State *L)
{
    lua_pushinteger(L, lv_disp_get_hor_res(NULL));
    return 1;
}

static int l_disp_ver_res(lua_State *L)
{
    lua_pushinteger(L, lv_disp_get_ver_res(NULL));
    return 1;
}

/* ==================== 对象操作 ==================== */

static int l_obj_create(lua_State *L)
{
    lv_obj_t *parent;
    if (lua_isnoneornil(L, 1)) {
        parent = lv_scr_act();
    } else {
        parent = lvgl_check_obj(L, 1);
    }

    lv_obj_t *obj = NULL;
    if (LVGL_LOCK()) {
        obj = lv_obj_create(parent);
        if (obj) {
            /* 默认透明 + 随内容大小（原版：全屏白底 + 移到最前）：
               原版在"创建对象"与"脚本设置尺寸/配色"（两次锁周期）之间，
               LVGL 会先把这个对象画成一帧全屏白块——小游戏进入时逐个
               创建界面元素，表现为不停刷白屏几秒。改为透明后创建瞬间
               不可见，脚本随后的 obj_set_size/set_style_bg_color 正常覆盖 */
            lv_obj_set_style_bg_opa(obj, LV_OPA_TRANSP, 0);
            lv_obj_set_style_border_width(obj, 0, 0);
            lv_obj_set_style_radius(obj, 0, 0);
            lv_obj_set_style_pad_all(obj, 0, 0);
            lv_obj_clear_flag(obj, LV_OBJ_FLAG_SCROLLABLE);
        }
        LVGL_UNLOCK();
    }

    if (!obj) {
        lua_pushnil(L);
        return 1;
    }
    lua_lvgl_track_obj(obj);
    lvgl_push_obj(L, obj);
    return 1;
}

static int l_obj_del(lua_State *L)
{
    lvgl_check_obj(L, 1);
    lv_obj_t *obj = *(lv_obj_t **)lua_touserdata(L, 1);
    if (obj) {
        if (LVGL_LOCK()) {
            if (lv_obj_is_valid(obj)) {
                lv_obj_del(obj);
            }
            LVGL_UNLOCK();
        }
        lua_lvgl_untrack_obj(obj);
        *(lv_obj_t **)lua_touserdata(L, 1) = NULL;
    }
    return 0;
}

/* obj_clean 已移除 — 清屏会误删 EEUI 内部控件导致崩溃 */
/* 如需清理，使用 obj_del 逐个删除自己创建的对象 */

static int l_obj_set_pos(lua_State *L)
{
    lv_obj_t *obj = lvgl_check_obj(L, 1);
    lv_coord_t x = (lv_coord_t)luaL_checkinteger(L, 2);
    lv_coord_t y = (lv_coord_t)luaL_checkinteger(L, 3);
    if (LVGL_LOCK()) {
        lv_obj_set_pos(obj, x, y);
        LVGL_UNLOCK();
    }
    return 0;
}

static int l_obj_set_size(lua_State *L)
{
    lv_obj_t *obj = lvgl_check_obj(L, 1);
    lv_coord_t w = (lv_coord_t)luaL_checkinteger(L, 2);
    lv_coord_t h = (lv_coord_t)luaL_checkinteger(L, 3);
    if (LVGL_LOCK()) {
        lv_obj_set_size(obj, w, h);
        LVGL_UNLOCK();
    }
    return 0;
}

static int l_obj_set_width(lua_State *L)
{
    lv_obj_t *obj = lvgl_check_obj(L, 1);
    lv_coord_t w = (lv_coord_t)luaL_checkinteger(L, 2);
    if (LVGL_LOCK()) {
        lv_obj_set_width(obj, w);
        LVGL_UNLOCK();
    }
    return 0;
}

static int l_obj_set_height(lua_State *L)
{
    lv_obj_t *obj = lvgl_check_obj(L, 1);
    lv_coord_t h = (lv_coord_t)luaL_checkinteger(L, 2);
    if (LVGL_LOCK()) {
        lv_obj_set_height(obj, h);
        LVGL_UNLOCK();
    }
    return 0;
}

static int l_obj_center(lua_State *L)
{
    lv_obj_t *obj = lvgl_check_obj(L, 1);
    if (LVGL_LOCK()) {
        lv_obj_center(obj);
        LVGL_UNLOCK();
    }
    return 0;
}

/* ==================== 样式 ==================== */

static int l_set_style_bg_color(lua_State *L)
{
    lv_obj_t *obj = lvgl_check_obj(L, 1);
    lv_color_t color = lvgl_check_color(L, 2);
    lv_style_selector_t sel = (lv_style_selector_t)luaL_optinteger(L, 3, 0);
    if (LVGL_LOCK()) {
        lv_obj_set_style_bg_color(obj, color, sel);
        LVGL_UNLOCK();
    }
    return 0;
}

static int l_set_style_radius(lua_State *L)
{
    lv_obj_t *obj = lvgl_check_obj(L, 1);
    lv_coord_t radius = (lv_coord_t)luaL_checkinteger(L, 2);
    lv_style_selector_t sel = (lv_style_selector_t)luaL_optinteger(L, 3, 0);
    if (LVGL_LOCK()) {
        lv_obj_set_style_radius(obj, radius, sel);
        LVGL_UNLOCK();
    }
    return 0;
}

static int l_set_style_border_width(lua_State *L)
{
    lv_obj_t *obj = lvgl_check_obj(L, 1);
    lv_coord_t w = (lv_coord_t)luaL_checkinteger(L, 2);
    lv_style_selector_t sel = (lv_style_selector_t)luaL_optinteger(L, 3, 0);
    if (LVGL_LOCK()) {
        lv_obj_set_style_border_width(obj, w, sel);
        LVGL_UNLOCK();
    }
    return 0;
}

static int l_set_style_border_color(lua_State *L)
{
    lv_obj_t *obj = lvgl_check_obj(L, 1);
    lv_color_t color = lvgl_check_color(L, 2);
    lv_style_selector_t sel = (lv_style_selector_t)luaL_optinteger(L, 3, 0);
    if (LVGL_LOCK()) {
        lv_obj_set_style_border_color(obj, color, sel);
        LVGL_UNLOCK();
    }
    return 0;
}

static int l_set_style_text_color(lua_State *L)
{
    lv_obj_t *obj = lvgl_check_obj(L, 1);
    lv_color_t color = lvgl_check_color(L, 2);
    lv_style_selector_t sel = (lv_style_selector_t)luaL_optinteger(L, 3, 0);
    if (LVGL_LOCK()) {
        lv_obj_set_style_text_color(obj, color, sel);
        LVGL_UNLOCK();
    }
    return 0;
}

/* 设置文本字体：lv.set_style_text_font(obj, "puhui") 使用固件内置中文字体，
 * 其他名称/空值使用默认字体（ASCII）。解决 Lua 脚本无法显示中文的问题。 */
static int l_set_style_text_font(lua_State *L)
{
    lv_obj_t *obj = lvgl_check_obj(L, 1);
    const char *font_name = luaL_optstring(L, 2, "default");
    lv_style_selector_t sel = (lv_style_selector_t)luaL_optinteger(L, 3, 0);
    const lv_font_t *font = LV_FONT_DEFAULT;
    if (font_name && strcmp(font_name, "puhui") == 0) {
        font = &font_puhui_16_4;   /* 固件内置中文字体（16px） */
    } else if (font_name && strcmp(font_name, "puhui22") == 0) {
        font = &font_puhui_22_4;   /* 电子书阅读大字体（22px，缺失字回退 16px） */
    }
    if (LVGL_LOCK()) {
        lv_obj_set_style_text_font(obj, font, sel);
        LVGL_UNLOCK();
    }
    return 0;
}

static int l_set_style_bg_opa(lua_State *L)
{
    lv_obj_t *obj = lvgl_check_obj(L, 1);
    lv_opa_t opa = (lv_opa_t)luaL_checkinteger(L, 2);
    lv_style_selector_t sel = (lv_style_selector_t)luaL_optinteger(L, 3, 0);
    if (LVGL_LOCK()) {
        lv_obj_set_style_bg_opa(obj, opa, sel);
        LVGL_UNLOCK();
    }
    return 0;
}

static int l_set_style_pad_all(lua_State *L)
{
    lv_obj_t *obj = lvgl_check_obj(L, 1);
    lv_coord_t pad = (lv_coord_t)luaL_checkinteger(L, 2);
    lv_style_selector_t sel = (lv_style_selector_t)luaL_optinteger(L, 3, 0);
    if (LVGL_LOCK()) {
        lv_obj_set_style_pad_all(obj, pad, sel);
        LVGL_UNLOCK();
    }
    return 0;
}

static int l_set_style_line_width(lua_State *L)
{
    lv_obj_t *obj = lvgl_check_obj(L, 1);
    lv_coord_t w = (lv_coord_t)luaL_checkinteger(L, 2);
    lv_style_selector_t sel = (lv_style_selector_t)luaL_optinteger(L, 3, 0);
    if (LVGL_LOCK()) {
        lv_obj_set_style_line_width(obj, w, sel);
        LVGL_UNLOCK();
    }
    return 0;
}

static int l_set_style_line_color(lua_State *L)
{
    lv_obj_t *obj = lvgl_check_obj(L, 1);
    lv_color_t color = lvgl_check_color(L, 2);
    lv_style_selector_t sel = (lv_style_selector_t)luaL_optinteger(L, 3, 0);
    if (LVGL_LOCK()) {
        lv_obj_set_style_line_color(obj, color, sel);
        LVGL_UNLOCK();
    }
    return 0;
}

static int l_set_style_line_rounded(lua_State *L)
{
    lv_obj_t *obj = lvgl_check_obj(L, 1);
    bool rounded = lua_toboolean(L, 2);
    lv_style_selector_t sel = (lv_style_selector_t)luaL_optinteger(L, 3, 0);
    if (LVGL_LOCK()) {
        lv_obj_set_style_line_rounded(obj, rounded, sel);
        LVGL_UNLOCK();
    }
    return 0;
}

static int l_set_style_text_align(lua_State *L)
{
    lv_obj_t *obj = lvgl_check_obj(L, 1);
    lv_text_align_t align = (lv_text_align_t)luaL_checkinteger(L, 2);
    lv_style_selector_t sel = (lv_style_selector_t)luaL_optinteger(L, 3, 0);
    if (LVGL_LOCK()) {
        lv_obj_set_style_text_align(obj, align, sel);
        LVGL_UNLOCK();
    }
    return 0;
}

/* ==================== 控件 ==================== */

static int l_label_create(lua_State *L)
{
    lv_obj_t *parent = lua_isnoneornil(L, 1) ? lv_scr_act() : lvgl_check_obj(L, 1);
    lv_obj_t *obj = NULL;
    if (LVGL_LOCK()) {
        obj = lv_label_create(parent);
        LVGL_UNLOCK();
    }
    if (!obj) { lua_pushnil(L); return 1; }
    lua_lvgl_track_obj(obj);
    lvgl_push_obj(L, obj);
    return 1;
}

static int l_label_set_text(lua_State *L)
{
    lv_obj_t *label = lvgl_check_obj(L, 1);
    const char *text = luaL_checkstring(L, 2);
    if (LVGL_LOCK()) {
        lv_label_set_text(label, text);
        LVGL_UNLOCK();
    }
    return 0;
}

static int l_btn_create(lua_State *L)
{
    lv_obj_t *parent = lua_isnoneornil(L, 1) ? lv_scr_act() : lvgl_check_obj(L, 1);
    lv_obj_t *obj = NULL;
    if (LVGL_LOCK()) {
        obj = lv_btn_create(parent);
        LVGL_UNLOCK();
    }
    if (!obj) { lua_pushnil(L); return 1; }
    lua_lvgl_track_obj(obj);
    lvgl_push_obj(L, obj);
    return 1;
}

/* ==================== 画线 ==================== */

static int l_line_create(lua_State *L)
{
    lv_obj_t *parent = lua_isnoneornil(L, 1) ? lv_scr_act() : lvgl_check_obj(L, 1);
    lv_obj_t *obj = NULL;
    if (LVGL_LOCK()) {
        obj = lv_line_create(parent);
        LVGL_UNLOCK();
    }
    if (!obj) { lua_pushnil(L); return 1; }
    lua_lvgl_track_obj(obj);
    lvgl_push_obj(L, obj);
    return 1;
}

static int l_line_set_points(lua_State *L)
{
    lv_obj_t *line = lvgl_check_obj(L, 1);
    if (!lua_istable(L, 2)) return 0;

    int n = (int)lua_rawlen(L, 2);
    if (n < 2) return 0;

    lv_point_precise_t *points = (lv_point_precise_t *)malloc(n * sizeof(lv_point_precise_t));
    if (!points) return luaL_error(L, "out of memory");

    for (int i = 1; i <= n; i++) {
        lua_rawgeti(L, 2, i);
        if (lua_istable(L, -1)) {
            /* 支持两种格式：
             *   {x=40, y=100}  — 命名索引（推荐）
             *   {40, 100}      — 数字索引（兼容） */
            lua_getfield(L, -1, "x");
            if (lua_isnil(L, -1)) {
                lua_pop(L, 1);
                lua_rawgeti(L, -1, 1);
            }
            points[i-1].x = (lv_coord_t)lua_tointeger(L, -1);
            lua_pop(L, 1);

            lua_getfield(L, -1, "y");
            if (lua_isnil(L, -1)) {
                lua_pop(L, 1);
                lua_rawgeti(L, -1, 2);
            }
            points[i-1].y = (lv_coord_t)lua_tointeger(L, -1);
            lua_pop(L, 1);
        }
        lua_pop(L, 1);
    }

    if (LVGL_LOCK()) {
        lv_line_set_points(line, points, n);
        LVGL_UNLOCK();
    }
    free(points);
    return 0;
}

/* ==================== 颜色 ==================== */

static int l_color_make(lua_State *L)
{
    uint8_t r = (uint8_t)luaL_checkinteger(L, 1);
    uint8_t g = (uint8_t)luaL_checkinteger(L, 2);
    uint8_t b = (uint8_t)luaL_checkinteger(L, 3);
    lua_createtable(L, 3, 0);
    lua_pushinteger(L, r); lua_rawseti(L, -2, 1);
    lua_pushinteger(L, g); lua_rawseti(L, -2, 2);
    lua_pushinteger(L, b); lua_rawseti(L, -2, 3);
    return 1;
}

static int l_color_hex(lua_State *L)
{
    uint32_t hex = (uint32_t)luaL_checkinteger(L, 1);
    /* lv_color_hex 接受 0xRRGGBB 格式，直接拆解 */
    uint8_t r = (hex >> 16) & 0xFF;
    uint8_t g = (hex >> 8) & 0xFF;
    uint8_t b = hex & 0xFF;
    lua_createtable(L, 3, 0);
    lua_pushinteger(L, r); lua_rawseti(L, -2, 1);
    lua_pushinteger(L, g); lua_rawseti(L, -2, 2);
    lua_pushinteger(L, b); lua_rawseti(L, -2, 3);
    return 1;
}

/* ---- 主题色：游戏/电子书外壳脚本取当前主题调色板（0xRRGGBB） ---- */
static int l_theme_color(lua_State *L)
{
    const char *name = luaL_checkstring(L, 1);
    const ui_palette_t *p = ui_theme_palette();
    uint32_t c;
    if (strcmp(name, "card") == 0)             c = p->card;
    else if (strcmp(name, "card_sel") == 0)    c = p->card_sel;
    else if (strcmp(name, "border") == 0)      c = p->border;
    else if (strcmp(name, "text") == 0)        c = p->text;
    else if (strcmp(name, "text_strong") == 0) c = p->text_strong;
    else if (strcmp(name, "dim") == 0)         c = p->dim;
    else if (strcmp(name, "accent") == 0)      c = p->accent;
    else if (strcmp(name, "on_accent") == 0)   c = p->on_accent;
    else if (strcmp(name, "accent_bg") == 0)   c = p->accent_bg;
    else if (strcmp(name, "danger") == 0)      c = p->danger;
    else if (strcmp(name, "on_danger") == 0)   c = p->on_danger;
    else if (strcmp(name, "success") == 0)     c = p->success;
    else if (strcmp(name, "warn") == 0)        c = p->warn;
    else if (strcmp(name, "track") == 0)       c = p->track;
    else if (strcmp(name, "overlay") == 0)     c = p->overlay;
    else                                       c = p->bg;
    lua_pushinteger(L, (lua_Integer)c);
    return 1;
}

/* ---- 图片：从文件加载 RGB565A8 位图（游戏封面等静态图） ----
 * 文件格式：w*h*2 字节 RGB565 小端 + w*h 字节 A8 透明度平面 = w*h*3 字节
 * （与 launcher 图标位图同一格式）。像素缓存放 PSRAM，
 * 随图片对象的 LV_EVENT_DELETE 事件释放，Lua 侧无需手动管理。 */
typedef struct {
    lv_image_dsc_t dsc;
    uint8_t *pixels;
} lua_img_data_t;

static void lua_img_delete_cb(lv_event_t *e)
{
    lua_img_data_t *d = (lua_img_data_t *)lv_event_get_user_data(e);
    if (d) {
        free(d->pixels);
        free(d);
    }
}

static int l_img_create(lua_State *L)
{
    lvgl_check_obj(L, 1);
    lv_obj_t *parent = *(lv_obj_t **)lua_touserdata(L, 1);
    const char *path = luaL_checkstring(L, 2);
    int w = (int)luaL_checkinteger(L, 3);
    int h = (int)luaL_checkinteger(L, 4);
    if (w <= 0 || h <= 0 || w > 240 || h > 240) {
        return luaL_error(L, "img: 尺寸非法 %dx%d", w, h);
    }
    size_t need = (size_t)w * h * 3;

    FILE *f = fopen(path, "rb");
    if (f == NULL) {
        lua_pushnil(L);
        return 1;
    }
    uint8_t *pixels = heap_caps_malloc(need, MALLOC_CAP_SPIRAM | MALLOC_CAP_8BIT);
    if (pixels == NULL) pixels = malloc(need);
    if (pixels == NULL) {
        fclose(f);
        return luaL_error(L, "img: 内存不足");
    }
    size_t got = fread(pixels, 1, need, f);
    fclose(f);
    if (got != need) {
        free(pixels);
        lua_pushnil(L);
        return 1;
    }

    lua_img_data_t *d = malloc(sizeof(lua_img_data_t));
    if (d == NULL) {
        free(pixels);
        return luaL_error(L, "img: 内存不足");
    }
    memset(d, 0, sizeof(*d));
    d->pixels = pixels;
    d->dsc.header.magic = LV_IMAGE_HEADER_MAGIC;
    d->dsc.header.cf = LV_COLOR_FORMAT_RGB565A8;
    d->dsc.header.w = (uint32_t)w;
    d->dsc.header.h = (uint32_t)h;
    d->dsc.header.stride = (uint32_t)(w * 2);
    d->dsc.data_size = need;
    d->dsc.data = pixels;

    lv_obj_t *img = NULL;
    if (LVGL_LOCK()) {
        img = lv_image_create(parent);
        if (img) {
            lv_image_set_src(img, &d->dsc);
            lv_obj_add_event_cb(img, lua_img_delete_cb, LV_EVENT_DELETE, d);
        }
        LVGL_UNLOCK();
    }
    if (img == NULL) {
        free(pixels);
        free(d);
        lua_pushnil(L);
        return 1;
    }
    lua_lvgl_track_obj(img);
    lvgl_push_obj(L, img);
    return 1;
}

/* ==================== canvas：脚本能逐像素画的画布 ====================
 *
 * 【为什么需要】原来的路只有两条，都不好用：
 *   - lvgl.obj + label + line 拼界面：适合表单类，画不了"一帧一帧的东西"
 *     （波形、粒子、路砖滚动、像素画），几何越复杂对象越多，容易内存爆
 *   - lvgl.img：只能读"成品"裸位图文件（w*h*3 字节 RGB565+A8），AI 现场
 *     生成的脚本没法附带这种二进制，等于用不了
 *
 * 所以补上 canvas：一块在 PSRAM 里的位图，脚本拿到它就能：
 *   1. 先一次性创建，主循环里每帧 fill + 画几条线就完事 —— 不新建对象，
 *      不会像"每帧 obj()"那样几秒把内存吃光
 *   2. 用 LVGL 自己的 draw 引擎画（抗锯齿、圆角、虚线、中文字体都现成），
 *      不用另起一套光栅化，也不碰已经跑通的 flush/DMA 链路
 *
 * 【实现要点】canvas 是 LVGL 9 的正式控件（LV_USE_CANVAS=y 已在 sdkconfig 打开），
 * 画法固定为 lv_canvas_init_layer() → lv_draw_xxx() → lv_canvas_finish_layer()。
 * 所有函数都在 LVGL 锁内完成：脚本任务和 LVGL 任务不在同一个核上跑
 * （lvgl_task 在 CORE_0，lua_exec 也在 CORE_0 但仍是独立任务），不加锁会撕裂
 * 绘制中的 clip_area。
 *
 * 【内存】缓冲走 lv_draw_buf_create()，默认分配在 LVGL 的堆上（本板配了 PSRAM）；
 * 240x240 RGB565 = 115KB/块。脚本自己画一张全屏 canvas 是合理的，
 * 建多张就要自己算 —— 详见 guide 里的说明。
 */
typedef struct {
    lv_obj_t *canvas;
    int32_t w;
    int32_t h;
} lua_canvas_t;

#define CANVAS_UD_MT "lvgl.canvas"

static lua_canvas_t *canvas_check(lua_State *L, int index)
{
    return (lua_canvas_t *)luaL_checkudata(L, index, CANVAS_UD_MT);
}

static void canvas_push(lua_State *L, lv_obj_t *cv, int32_t w, int32_t h)
{
    lua_canvas_t *c = (lua_canvas_t *)lua_newuserdata(L, sizeof(lua_canvas_t));
    c->canvas = cv;
    c->w = w;
    c->h = h;
    luaL_setmetatable(L, CANVAS_UD_MT);
}

/* 把"颜色参数"解析成 lv_color_t：
 *   数字 0xRRGGBB / 0xRGB565 两种都收，用 booleans 区分不了，所以约定
 *   数字按 0xRRGGBB 解释（和 lvgl.color_hex 一致）；table {r,g,b} 也行。 */
static lv_color_t canvas_color(lua_State *L, int idx)
{
    if (lua_istable(L, idx)) {
        lua_rawgeti(L, idx, 1); int r = (int)lua_tointeger(L, -1); lua_pop(L, 1);
        lua_rawgeti(L, idx, 2); int g = (int)lua_tointeger(L, -1); lua_pop(L, 1);
        lua_rawgeti(L, idx, 3); int b = (int)lua_tointeger(L, -1); lua_pop(L, 1);
        return lv_color_make((uint8_t)r, (uint8_t)g, (uint8_t)b);
    }
    lua_Integer v = luaL_checkinteger(L, idx);
    return lv_color_make((uint8_t)((v >> 16) & 0xFF),
                         (uint8_t)((v >> 8) & 0xFF),
                         (uint8_t)(v & 0xFF));
}

/* canvas.new(parent, w, h) 或 canvas.new(w, h) —— 不给 parent 就挂在当前屏 */
static int l_canvas_new(lua_State *L)
{
    lv_obj_t *parent = NULL;
    int argn = lua_gettop(L);
    int widx, hidx;
    if (argn >= 3 && lua_isuserdata(L, 1)) {
        parent = *(lv_obj_t **)lua_touserdata(L, 1);
        widx = 2;
        hidx = 3;
    } else if (argn >= 2) {
        widx = 1;
        hidx = 2;
    } else {
        return luaL_error(L, "canvas.new(parent, w, h) 或 canvas.new(w, h)");
    }
    int32_t w = (int32_t)luaL_checkinteger(L, widx);
    int32_t h = (int32_t)luaL_checkinteger(L, hidx);
    if (w <= 0 || h <= 0 || w > 1024 || h > 1024) {
        return luaL_error(L, "canvas.new: 尺寸非法 %dx%d", (int)w, (int)h);
    }
    /* RGB565 一块全屏就要 115KB@240x240；>1024 或像素数过大挡一下，
       否则一次误调用就把 PSRAM 耗光，表现为整个 UI 卡死而不是报错 */
    if ((int64_t)w * h > 1024 * 768) {
        return luaL_error(L, "canvas.new: 太大 %dx%d（最多 1024x768 像素）", (int)w, (int)h);
    }

    lv_obj_t *cv = NULL;
    if (LVGL_LOCK()) {
        if (parent == NULL) {
            parent = lv_scr_act();
        }
        cv = lv_canvas_create(parent);
        if (cv) {
            lv_draw_buf_t *buf = lv_draw_buf_create(w, h, LV_COLOR_FORMAT_RGB565, 0);
            if (buf == NULL) {
                lv_obj_delete(cv);
                cv = NULL;
            } else {
                lv_canvas_set_draw_buf(cv, buf);
                lv_obj_remove_flag(cv, LV_OBJ_FLAG_SCROLLABLE);
                lv_obj_set_size(cv, w, h);
            }
        }
        LVGL_UNLOCK();
    }
    if (cv == NULL) {
        return luaL_error(L, "canvas.new: 内存不足（%dx%d RGB565 约需 %dKB）",
                          (int)w, (int)h, (int)((int64_t)w * h * 2 / 1024));
    }
    lua_lvgl_track_obj(cv);
    canvas_push(L, cv, w, h);
    return 1;
}

/* canvas.fill(c, 色) —— 整块刷底色（每帧第一笔） */
static int l_canvas_fill(lua_State *L)
{
    lua_canvas_t *c = canvas_check(L, 1);
    lv_color_t col = canvas_color(L, 2);
    if (LVGL_LOCK()) {
        lv_canvas_fill_bg(c->canvas, col, LV_OPA_COVER);
        LVGL_UNLOCK();
    }
    return 0;
}

/* 统一取 0~255 透明度，缺省 255 */
static lv_opa_t canvas_opa(lua_State *L, int idx, lv_opa_t def)
{
    if (lua_isnoneornil(L, idx)) {
        return def;
    }
    int v = (int)luaL_checkinteger(L, idx);
    if (v < 0) v = 0;
    if (v > 255) v = 255;
    return (lv_opa_t)v;
}

/* canvas.rect(c, x, y, w, h, 色 [, 圆角 [, 透明度]])
 * 圆角 > 0 时画圆角矩形；w/h <= 0 当空心边框宽度用没意义，一律当实心块。 */
static int l_canvas_rect(lua_State *L)
{
    lua_canvas_t *c = canvas_check(L, 1);
    int32_t x = (int32_t)luaL_checkinteger(L, 2);
    int32_t y = (int32_t)luaL_checkinteger(L, 3);
    int32_t w = (int32_t)luaL_checkinteger(L, 4);
    int32_t h = (int32_t)luaL_checkinteger(L, 5);
    lv_color_t col = canvas_color(L, 6);
    int32_t radius = lua_isnoneornil(L, 7) ? 0 : (int32_t)luaL_checkinteger(L, 7);
    lv_opa_t opa = canvas_opa(L, 8, LV_OPA_COVER);

    if (w <= 0 || h <= 0) {
        return 0;                   /* 空矩形直接跳过，别让它算出负面积去写越界 */
    }
    if (radius > (w < h ? w : h) / 2) {
        radius = (w < h ? w : h) / 2;   /* 圆角超一半 LVGL 会算出怪异形状 */
    }

    if (LVGL_LOCK()) {
        lv_layer_t layer;
        lv_canvas_init_layer(c->canvas, &layer);
        lv_draw_rect_dsc_t dsc;
        lv_draw_rect_dsc_init(&dsc);
        dsc.bg_color = col;
        dsc.bg_opa = opa;
        dsc.radius = radius;
        lv_area_t a = { x, y, x + w - 1, y + h - 1 };
        lv_draw_rect(&layer, &dsc, &a);
        lv_canvas_finish_layer(c->canvas, &layer);
        LVGL_UNLOCK();
    }
    return 0;
}

/* canvas.circle(c, cx, cy, r, 色 [, 透明度]) —— 实心圆 */
static int l_canvas_circle(lua_State *L)
{
    lua_canvas_t *c = canvas_check(L, 1);
    int32_t cx = (int32_t)luaL_checkinteger(L, 2);
    int32_t cy = (int32_t)luaL_checkinteger(L, 3);
    int32_t r = (int32_t)luaL_checkinteger(L, 4);
    lv_color_t col = canvas_color(L, 5);
    lv_opa_t opa = canvas_opa(L, 6, LV_OPA_COVER);
    if (r <= 0) {
        return 0;
    }
    if (LVGL_LOCK()) {
        lv_layer_t layer;
        lv_canvas_init_layer(c->canvas, &layer);
        lv_draw_rect_dsc_t dsc;
        lv_draw_rect_dsc_init(&dsc);
        dsc.bg_color = col;
        dsc.bg_opa = opa;
        dsc.radius = LV_RADIUS_CIRCLE;
        lv_area_t a = { cx - r, cy - r, cx + r, cy + r };
        lv_draw_rect(&layer, &dsc, &a);
        lv_canvas_finish_layer(c->canvas, &layer);
        LVGL_UNLOCK();
    }
    return 0;
}

/* canvas.line(c, x1, y1, x2, y2, 色 [, 线宽 [, 透明度]])
 * 折线用 canvas.polyline(c, {{x=,y=},...}, 色 [, 线宽])。 */
static int l_canvas_line(lua_State *L)
{
    lua_canvas_t *c = canvas_check(L, 1);
    int32_t x1 = (int32_t)luaL_checkinteger(L, 2);
    int32_t y1 = (int32_t)luaL_checkinteger(L, 3);
    int32_t x2 = (int32_t)luaL_checkinteger(L, 4);
    int32_t y2 = (int32_t)luaL_checkinteger(L, 5);
    lv_color_t col = canvas_color(L, 6);
    int32_t width = lua_isnoneornil(L, 7) ? 1 : (int32_t)luaL_checkinteger(L, 7);
    lv_opa_t opa = canvas_opa(L, 8, LV_OPA_COVER);
    if (width < 1) width = 1;

    if (LVGL_LOCK()) {
        lv_layer_t layer;
        lv_canvas_init_layer(c->canvas, &layer);
        lv_draw_line_dsc_t dsc;
        lv_draw_line_dsc_init(&dsc);
        dsc.color = col;
        dsc.opa = opa;
        dsc.width = width;
        dsc.round_start = 1;
        dsc.round_end = 1;
        dsc.p1.x = x1; dsc.p1.y = y1;
        dsc.p2.x = x2; dsc.p2.y = y2;
        lv_draw_line(&layer, &dsc);
        lv_canvas_finish_layer(c->canvas, &layer);
        LVGL_UNLOCK();
    }
    return 0;
}

/* canvas.polyline(c, {{x=1,y=2},...}, 色 [, 线宽 [, 透明度]]) —— 一次画多段
 *
 * LVGL 9.2 的 lv_draw_line 只接受单条线段（dsc 里只有 p1/p2，没有 points 数组），
 * 所以折线在 C 层逐段调用：只 init/finish layer 一次，把 N-1 条线塞进同一个
 * layer 再一次性 finish。这比脚本里循环调 canvas.line() 省 N-1 次
 * init/finish（每次都要重设 clip_area 并提交绘制任务），画波形/折线图时
 * 差别很明显。 */
static int l_canvas_polyline(lua_State *L)
{
    lua_canvas_t *c = canvas_check(L, 1);
    luaL_checktype(L, 2, LUA_TTABLE);
    lv_color_t col = canvas_color(L, 3);
    int32_t width = lua_isnoneornil(L, 4) ? 1 : (int32_t)luaL_checkinteger(L, 4);
    lv_opa_t opa = canvas_opa(L, 5, LV_OPA_COVER);
    if (width < 1) width = 1;

    int n = (int)lua_rawlen(L, 2);
    if (n < 2) {
        return 0;
    }
    /* 点数上限：1000 个点足够画波形/折线图，再多说明用法不对
       （也不该在一次调用里塞几千段线，会让单帧绘制时间超过 16ms） */
    if (n > 1000) {
        return luaL_error(L, "canvas.polyline: 点太多（%d，最多 1000）", n);
    }

    /* 先取出所有点，再进锁——避免持锁期间做 Lua 表访问（会在锁里跑 GC） */
    lv_point_precise_t *pts = malloc(sizeof(lv_point_precise_t) * (size_t)n);
    if (pts == NULL) {
        return luaL_error(L, "canvas.polyline: 内存不足");
    }
    for (int i = 0; i < n; i++) {
        lua_rawgeti(L, 2, i + 1);
        if (!lua_istable(L, -1)) {
            lua_pop(L, 1);
            free(pts);
            return luaL_error(L, "canvas.polyline: 第 %d 个点不是 {x=,y=}", i + 1);
        }
        lua_getfield(L, -1, "x");
        pts[i].x = (lv_value_precise_t)lua_tointeger(L, -1);
        lua_pop(L, 1);
        lua_getfield(L, -1, "y");
        pts[i].y = (lv_value_precise_t)lua_tointeger(L, -1);
        lua_pop(L, 1);
        lua_pop(L, 1);
    }

    if (LVGL_LOCK()) {
        lv_layer_t layer;
        lv_canvas_init_layer(c->canvas, &layer);
        lv_draw_line_dsc_t dsc;
        lv_draw_line_dsc_init(&dsc);
        dsc.color = col;
        dsc.opa = opa;
        dsc.width = width;
        dsc.round_start = 1;
        dsc.round_end = 1;
        for (int i = 0; i + 1 < n; i++) {
            dsc.p1 = pts[i];
            dsc.p2 = pts[i + 1];
            lv_draw_line(&layer, &dsc);
        }
        lv_canvas_finish_layer(c->canvas, &layer);
        LVGL_UNLOCK();
    }
    free(pts);
    return 0;
}

/* canvas.text(c, x, y, 文本 [, 色 [, 字号]])
 * 字号只认 "puhui"(16) 与 "puhui22"(22)——和 lvgl 的字体约定保持一致，
 * 别的名字静默回退 16，别让脚本以为换字号成功了。 */
static int l_canvas_text(lua_State *L)
{
    lua_canvas_t *c = canvas_check(L, 1);
    int32_t x = (int32_t)luaL_checkinteger(L, 2);
    int32_t y = (int32_t)luaL_checkinteger(L, 3);
    const char *text = luaL_checkstring(L, 4);
    lv_color_t col = lua_isnoneornil(L, 5) ? lv_color_white() : canvas_color(L, 5);
    const char *font = lua_isnoneornil(L, 6) ? "puhui" : luaL_checkstring(L, 6);

    const lv_font_t *f = &font_puhui_16_4;
    if (strcmp(font, "puhui22") == 0) {
        f = &font_puhui_22_4;
    }

    if (LVGL_LOCK()) {
        lv_layer_t layer;
        lv_canvas_init_layer(c->canvas, &layer);
        lv_draw_label_dsc_t dsc;
        lv_draw_label_dsc_init(&dsc);
        dsc.color = col;
        dsc.font = f;
        dsc.text = text;
        lv_area_t a = { x, y, c->w - 1, c->h - 1 };
        lv_draw_label(&layer, &dsc, &a);
        lv_canvas_finish_layer(c->canvas, &layer);
        LVGL_UNLOCK();
    }
    return 0;
}

/* canvas.pixel(c, x, y, 色) —— 逐像素最朴素的用法；画大量像素用 polyline/rect */
static int l_canvas_pixel(lua_State *L)
{
    lua_canvas_t *c = canvas_check(L, 1);
    int32_t x = (int32_t)luaL_checkinteger(L, 2);
    int32_t y = (int32_t)luaL_checkinteger(L, 3);
    lv_color_t col = canvas_color(L, 4);
    if (x < 0 || y < 0 || x >= c->w || y >= c->h) {
        return 0;                   /* 越界当无事发生，画倒了的边界循环不该炸掉整个应用 */
    }
    if (LVGL_LOCK()) {
        lv_canvas_set_px(c->canvas, x, y, col, LV_OPA_COVER);
        LVGL_UNLOCK();
    }
    return 0;
}

/* canvas.get(c, x, y) -> 0xRRGGBB 或 nil */
static int l_canvas_get(lua_State *L)
{
    lua_canvas_t *c = canvas_check(L, 1);
    int32_t x = (int32_t)luaL_checkinteger(L, 2);
    int32_t y = (int32_t)luaL_checkinteger(L, 3);
    if (x < 0 || y < 0 || x >= c->w || y >= c->h) {
        lua_pushnil(L);
        return 1;
    }
    lv_color32_t px = { 0 };
    if (LVGL_LOCK()) {
        px = lv_canvas_get_px(c->canvas, x, y);
        LVGL_UNLOCK();
    }
    lua_pushinteger(L, (lua_Integer)((px.red << 16) | (px.green << 8) | px.blue));
    return 1;
}

/* canvas.size(c) -> w, h */
static int l_canvas_size(lua_State *L)
{
    lua_canvas_t *c = canvas_check(L, 1);
    lua_pushinteger(L, c->w);
    lua_pushinteger(L, c->h);
    return 2;
}

/* canvas.obj(c) -> 底层 LVGL 对象
 * 想给画布加边框/阴影/位置动画时，把它当普通 obj 交给 lvgl.* 系列函数 */
static int l_canvas_obj(lua_State *L)
{
    lua_canvas_t *c = canvas_check(L, 1);
    lvgl_push_obj(L, c->canvas);
    return 1;
}

/* __gc：脚本结束/Lua 收 userdata 时把 canvas 一起删掉。
 * 必须走 lvgl 锁；对象可能已被 lua_lvgl_reset 删过，所以先查存在性。 */
static int l_canvas_gc(lua_State *L)
{
    lua_canvas_t *c = (lua_canvas_t *)luaL_checkudata(L, 1, CANVAS_UD_MT);
    if (c->canvas && lv_obj_is_valid(c->canvas)) {
        if (LVGL_LOCK()) {
            lua_lvgl_untrack_obj(c->canvas);
            lv_obj_delete(c->canvas);
            LVGL_UNLOCK();
        }
    }
    c->canvas = NULL;
    return 0;
}

static void canvas_register_meta(lua_State *L)
{
    luaL_newmetatable(L, CANVAS_UD_MT);
    lua_pushcfunction(L, l_canvas_gc);
    lua_setfield(L, -2, "__gc");
    /* __index 指向方法表：让 cv:fill(...) / cv:rect(...) 这样的冒号写法可用。
       冒号写法比 cv.fill(cv, ...) 自然，而参数位置两边完全一致（第 1 个都是 self），
       所以同一批 C 函数两用，不需要再写一份。 */
    lua_newtable(L);
    lua_pushcfunction(L, l_canvas_fill);     lua_setfield(L, -2, "fill");
    lua_pushcfunction(L, l_canvas_rect);     lua_setfield(L, -2, "rect");
    lua_pushcfunction(L, l_canvas_circle);   lua_setfield(L, -2, "circle");
    lua_pushcfunction(L, l_canvas_line);     lua_setfield(L, -2, "line");
    lua_pushcfunction(L, l_canvas_polyline); lua_setfield(L, -2, "polyline");
    lua_pushcfunction(L, l_canvas_text);     lua_setfield(L, -2, "text");
    lua_pushcfunction(L, l_canvas_pixel);    lua_setfield(L, -2, "pixel");
    lua_pushcfunction(L, l_canvas_get);      lua_setfield(L, -2, "get");
    lua_pushcfunction(L, l_canvas_size);     lua_setfield(L, -2, "size");
    lua_pushcfunction(L, l_canvas_obj);      lua_setfield(L, -2, "obj");
    lua_setfield(L, -2, "__index");
    lua_pop(L, 1);
}

/* ==================== 模块注册 ==================== */

static const struct luaL_Reg lvgl_funcs[] = {
    /* 运行时 */
    {"scr_act", l_scr_act},
    {"scr_load", l_scr_load},
    {"disp_hor_res", l_disp_hor_res},
    {"disp_ver_res", l_disp_ver_res},
    /* 对象 */
    {"obj_create", l_obj_create},
    {"obj", l_obj_create},
    {"obj_del", l_obj_del},
    {"obj_set_pos", l_obj_set_pos},
    {"obj_set_size", l_obj_set_size},
    {"obj_set_width", l_obj_set_width},
    {"obj_set_height", l_obj_set_height},
    {"obj_center", l_obj_center},
    /* 样式 */
    {"set_style_bg_color", l_set_style_bg_color},
    {"set_style_radius", l_set_style_radius},
    {"set_style_border_width", l_set_style_border_width},
    {"set_style_border_color", l_set_style_border_color},
    {"set_style_text_color", l_set_style_text_color},
    {"set_style_text_font", l_set_style_text_font},
    {"set_style_bg_opa", l_set_style_bg_opa},
    {"set_style_pad_all", l_set_style_pad_all},
    {"set_style_line_width", l_set_style_line_width},
    {"set_style_line_color", l_set_style_line_color},
    {"set_style_line_rounded", l_set_style_line_rounded},
    {"set_style_text_align", l_set_style_text_align},
    /* 控件 */
    {"label_create", l_label_create},
    {"label", l_label_create},
    {"label_set_text", l_label_set_text},
    {"btn_create", l_btn_create},
    {"btn", l_btn_create},
    /* 画线 */
    {"line_create", l_line_create},
    {"line", l_line_create},
    {"line_set_points", l_line_set_points},
    /* 颜色 */
    {"color_make", l_color_make},
    {"color_hex", l_color_hex},
    {"theme_color", l_theme_color},
    /* 图片（RGB565A8 文件） */
    {"img_create", l_img_create},
    {"img", l_img_create},
    /* 画布（脚本逐像素/逐图元绘制，每帧重绘不新建对象） */
    {"canvas_new", l_canvas_new},
    {"canvas_fill", l_canvas_fill},
    {"canvas_rect", l_canvas_rect},
    {"canvas_circle", l_canvas_circle},
    {"canvas_line", l_canvas_line},
    {"canvas_polyline", l_canvas_polyline},
    {"canvas_text", l_canvas_text},
    {"canvas_pixel", l_canvas_pixel},
    {"canvas_get", l_canvas_get},
    {"canvas_size", l_canvas_size},
    {"canvas_obj", l_canvas_obj},
    {NULL, NULL}
};

int luaopen_lvgl(lua_State *L)
{
    /* 创建元表 "lvgl.obj" */
    luaL_newmetatable(L, LVGL_UD_MT);
    /* 元表.__index = 自身（让 userdata.method 语法可用，暂不实现） */
    lua_pushvalue(L, -1);
    lua_setfield(L, -2, "__index");
    lua_pop(L, 1);

    /* canvas 的元表（含 __gc） */
    canvas_register_meta(L);

    /* 创建模块表 */
    lua_newtable(L);
    luaL_setfuncs(L, lvgl_funcs, 0);

    /* 常量 */
    lua_pushinteger(L, LV_TEXT_ALIGN_LEFT);   lua_setfield(L, -2, "LEFT");
    lua_pushinteger(L, LV_TEXT_ALIGN_CENTER); lua_setfield(L, -2, "CENTER");
    lua_pushinteger(L, LV_TEXT_ALIGN_RIGHT);  lua_setfield(L, -2, "RIGHT");

    return 1;
}

/* 独立模块入口：require("canvas")
 *
 * 和 lvgl.canvas_new 是同一批函数，但只暴露画布相关的 11 个。
 * 为什么单列一个模块名：写绘图类应用时 require("canvas") 的意图比
 * require("lvgl") 再挑出 canvas_* 清楚得多，AI 生成代码时也不容易在
 * 30 多个 lvgl 函数里选错；而且 metatable 已经共享，两种入口拿到的是
 * 同一种 userdata，可以混用（cv:obj() 交给 lvgl.* 加边框）。 */
static const struct luaL_Reg canvas_funcs[] = {
    {"new", l_canvas_new},
    {NULL, NULL}
};

int luaopen_canvas(lua_State *L)
{
    canvas_register_meta(L);        /* 已有则 luaL_newmetatable 返回 0，重复注册无害 */

    lua_newtable(L);
    luaL_setfuncs(L, canvas_funcs, 0);
    /* 也挂一份平铺函数，方便不用冒号时直接调用：
       canvas.fill(cv, ...) 与 cv:fill(...) 等价 */
    lua_pushcfunction(L, l_canvas_fill);     lua_setfield(L, -2, "fill");
    lua_pushcfunction(L, l_canvas_rect);     lua_setfield(L, -2, "rect");
    lua_pushcfunction(L, l_canvas_circle);   lua_setfield(L, -2, "circle");
    lua_pushcfunction(L, l_canvas_line);     lua_setfield(L, -2, "line");
    lua_pushcfunction(L, l_canvas_polyline); lua_setfield(L, -2, "polyline");
    lua_pushcfunction(L, l_canvas_text);     lua_setfield(L, -2, "text");
    lua_pushcfunction(L, l_canvas_pixel);    lua_setfield(L, -2, "pixel");
    lua_pushcfunction(L, l_canvas_get);      lua_setfield(L, -2, "get");
    lua_pushcfunction(L, l_canvas_size);     lua_setfield(L, -2, "size");
    lua_pushcfunction(L, l_canvas_obj);      lua_setfield(L, -2, "obj");
    return 1;
}
