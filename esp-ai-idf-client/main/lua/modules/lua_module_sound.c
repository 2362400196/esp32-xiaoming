/**
 * lua_module_sound.c
 * Lua sound 模块 — 游戏音效
 *
 * 所有音效由固件本地合成方波，不占用网络、不依赖 TTS。
 * 每个音都是阻塞的（时长 + 约 25ms），游戏里在得分/受击等事件点调用即可。
 */
#include "lua_module_sound.h"

#include "config.h"
#include "lauxlib.h"

#include <string.h>

typedef struct {
    int freq;
    int ms;
} note_t;

static const note_t SEQ_SCORE[] = { {988, 45} };
static const note_t SEQ_KEY[]   = { {660, 30} };
static const note_t SEQ_JUMP[]  = { {620, 35}, {880, 35} };
static const note_t SEQ_MISS[]  = { {180, 90} };
static const note_t SEQ_HIT[]   = { {330, 60}, {220, 70} };
static const note_t SEQ_OVER[]  = { {523, 110}, {392, 110}, {262, 180} };
static const note_t SEQ_START[] = { {523, 70}, {659, 70}, {784, 120} };
static const note_t SEQ_LEVEL[] = { {784, 50}, {988, 50}, {1175, 60} };

static void play_seq(const note_t *seq, int n)
{
    for (int i = 0; i < n; i++) {
        audio_play_tone(seq[i].freq, seq[i].ms, 0);
    }
}

static int l_sound_play(lua_State *L)
{
    const char *id = luaL_checkstring(L, 1);
    if (strcmp(id, "score") == 0) {
        play_seq(SEQ_SCORE, 1);
    } else if (strcmp(id, "key") == 0) {
        play_seq(SEQ_KEY, 1);
    } else if (strcmp(id, "jump") == 0) {
        play_seq(SEQ_JUMP, 2);
    } else if (strcmp(id, "miss") == 0) {
        play_seq(SEQ_MISS, 1);
    } else if (strcmp(id, "hit") == 0) {
        play_seq(SEQ_HIT, 2);
    } else if (strcmp(id, "over") == 0) {
        play_seq(SEQ_OVER, 3);
    } else if (strcmp(id, "start") == 0) {
        play_seq(SEQ_START, 3);
    } else if (strcmp(id, "level") == 0) {
        play_seq(SEQ_LEVEL, 3);
    } else {
        lua_pushboolean(L, 0);
        return 1;
    }
    lua_pushboolean(L, 1);
    return 1;
}

static int l_sound_beep(lua_State *L)
{
    int freq = (int)luaL_optinteger(L, 1, 880);
    int ms = (int)luaL_optinteger(L, 2, 50);
    lua_pushboolean(L, audio_play_tone(freq, ms, 0) == ESP_OK);
    return 1;
}

int luaopen_sound(lua_State *L)
{
    lua_newtable(L);
    lua_pushcfunction(L, l_sound_play);
    lua_setfield(L, -2, "play");
    lua_pushcfunction(L, l_sound_beep);
    lua_setfield(L, -2, "beep");
    return 1;
}
