# -*- coding: utf-8 -*-
# 生成内嵌游戏脚本数据 games_payload.c/.h：zlib 压缩，S3 ROM tinfl 解压
import os, zlib, glob, io

SRC = r"C:\Users\23624\Desktop\esp32-xiaoming\esp-ai-server\src\plugins\games\lua"
OUT_DIR = r"C:\Users\23624\Desktop\esp32-xiaoming\esp-ai-idf-client\main\games"

files = sorted(glob.glob(os.path.join(SRC, "*.lua")))
if not files:
    raise SystemExit("no lua files found")

out = io.StringIO()
out.write("""/**
 * games_payload.c - 内嵌游戏脚本（由 .tmp-build/gen_games_payload.py 自动生成）
 *
 * 无 SD 卡的板型：开机把这里的脚本解压到 /spiffs/games（SD 卡有游戏时跳过）。
 * 数据用 zlib 压缩（ESP32-S3 ROM 自带 tinfl 解压），源文件来自
 * esp-ai-server/src/plugins/games/lua/*.lua。更新游戏后重新生成此文件并编译固件。
 */
#include "games_payload.h"

""")
total_gz = 0
entries = []
for f in files:
    name = os.path.basename(f)
    raw = open(f, "rb").read()
    gz = zlib.compress(raw, 9)
    total_gz += len(gz)
    var = "game_gz_" + name.replace(".", "_").replace("-", "_")
    entries.append((name, var, len(gz), len(raw)))
    out.write("/* %s: %d -> %d bytes (zlib) */\n" % (name, len(raw), len(gz)))
    out.write("const unsigned char %s[] = {" % var)
    out.write(",".join(str(b) for b in gz))
    out.write("};\n\n")

out.write("/* 索引表：文件名 -> zlib 数据 */\n")
out.write("const embedded_game_file_t embedded_games[] = {\n")
for name, var, gz_len, raw_len in entries:
    out.write('    { "%s", %s, %d, %d },\n' % (name, var, gz_len, raw_len))
out.write("};\n\n")
out.write("const int embedded_games_count = %d;\n" % len(entries))

os.makedirs(OUT_DIR, exist_ok=True)
with open(os.path.join(OUT_DIR, "games_payload.c"), "w", newline="\n") as fp:
    fp.write(out.getvalue())

with open(os.path.join(OUT_DIR, "games_payload.h"), "w", newline="\n") as fp:
    fp.write("""/**
 * games_payload.h - 内嵌游戏脚本索引（生成文件见 games_payload.c）
 */
#pragma once
#include <stdint.h>

#ifdef __cplusplus
extern "C" {
#endif

typedef struct {
    const char *name;              /* 文件名，如 "menu.lua" */
    const unsigned char *gz_data;  /* zlib 压缩数据 */
    const uint32_t gz_size;        /* 压缩后大小 */
    const uint32_t raw_size;       /* 解压后大小 */
} embedded_game_file_t;

extern const embedded_game_file_t embedded_games[];
extern const int embedded_games_count;

#ifdef __cplusplus
}
#endif
""")

print("files:", len(entries), "gzip total:", total_gz, "bytes =", round(total_gz/1024, 1), "KB")
