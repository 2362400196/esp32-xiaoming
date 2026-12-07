/**
 * lua_module_music.c
 * Lua music 模块 — 网络音乐播放
 *
 * 复用固件既有的网络音频通路（network_audio.c，设备本地 HTTP 流式拉取
 * MP3 并喂入扬声器解码管道），与服务端 play_music/stop_music 指令走
 * 同一套播放/歌词/音乐播放器 UI 逻辑。
 *
 *   music.play(url[, opts])   播放网络 MP3（非阻塞，立即返回）
 *                             opts: {auto_next=false} 歌曲结束后自动续播
 *                             （续播由服务端随机点歌逻辑接管）
 *   music.stop()              停止播放并清空扬声器缓冲
 *   music.is_playing()        是否正在播放
 *
 * 注意：与 TTS 播报共用扬声器，播放音乐会打断正在播的 TTS（与
 * 服务端 play_music 指令行为一致）。
 */
#include "lua_module_music.h"

#include "lauxlib.h"
#include "esp_log.h"
#include "esp_err.h"

#include "network_audio.h"
#include "config.h"          /* audio_spk_hard_stop / lyric_commands_reset / wakeup_resume */
#include "power_manager.h"   /* power_manager_set_active */
#include "eeui_port.h"       /* eeui_port_hide_music_player */

#include <string.h>

static const char *TAG = "lua_music";

/* ── music.play(url[, opts]) ───────────────────────────────────
 * 返回 true 表示已启动；URL 非法/启动失败返回 false。 */
static int l_music_play(lua_State *L)
{
    const char *url = luaL_checkstring(L, 1);
    if (!url[0]) {
        lua_pushboolean(L, 0);
        return 1;
    }

    bool auto_next = false;
    if (lua_istable(L, 2)) {
        lua_getfield(L, 2, "auto_next");
        if (lua_isboolean(L, -1)) {
            auto_next = lua_toboolean(L, -1) != 0;
        }
        lua_pop(L, 1);
    }

    /* 与 cmd_play_music 同序：先设续播标志再启动，随后恢复语音唤醒 */
    network_audio_set_auto_continue(auto_next);
    esp_err_t err = network_audio_play(url);
    if (err != ESP_OK) {
        ESP_LOGW(TAG, "network_audio_play 失败: %s", esp_err_to_name(err));
        network_audio_set_auto_continue(false);
        lua_pushboolean(L, 0);
        return 1;
    }
    /* 恢复语音唤醒：音乐长时播放无人发 session_end，wakenet 需保持可用
     * （听歌时可直接喊唤醒词/暂停音乐） */
    wakeup_resume();
    lua_pushboolean(L, 1);
    return 1;
}

/* ── 强制停止（脚本中断兜底用）────────────────────────────────
 * 只做音频停止，不碰 LVGL：本函数会在低栈任务（长按 BOOT 的 4KB
 * btn_wakeup）里经 lua_commands_stop 调用。播放任务退出时的 cleanup
 * 会自行隐藏播放器/重置歌词/回待机；未在播放时不做任何清理，
 * 避免误伤正在进行的 TTS 会话（电源状态/扬声器缓冲）。 */
void lua_module_music_force_stop(void)
{
    bool was_playing = network_audio_is_playing();
    network_audio_set_auto_continue(false);
    network_audio_stop();
    if (was_playing) {
        audio_spk_hard_stop();
    }
}

/* ── music.stop() ──────────────────────────────────────────────
 * 停止播放并完整清理（与固件 stop_music 指令同逻辑）。Lua 任务栈
 * 充足，可做完整 UI 清理。 */
static int l_music_stop(lua_State *L)
{
    network_audio_set_auto_continue(false);
    network_audio_stop();
    audio_spk_hard_stop();
    lyric_commands_reset();
    eeui_port_hide_music_player();
    power_manager_set_active(false);
    lua_pushboolean(L, 1);
    return 1;
}

/* ── music.is_playing() ──────────────────────────────────────── */
static int l_music_is_playing(lua_State *L)
{
    lua_pushboolean(L, network_audio_is_playing() ? 1 : 0);
    return 1;
}

int luaopen_music(lua_State *L)
{
    lua_newtable(L);
    lua_pushcfunction(L, l_music_play);
    lua_setfield(L, -2, "play");
    lua_pushcfunction(L, l_music_stop);
    lua_setfield(L, -2, "stop");
    lua_pushcfunction(L, l_music_is_playing);
    lua_setfield(L, -2, "is_playing");
    return 1;
}
