# -*- coding: utf-8 -*-
"""从 build.ninja 里摘掉 "Re-running CMake" 的 build 语句及其后续缩进行
（pool/desc 等），让 ninja 不再触发 cmake --regenerate-during-build。"""
import io, os, shutil, sys

P = r"C:\Users\23624\Desktop\esp32-xiaoming\esp-ai-idf-client\build_vox3\build.ninja"
BAK = P + ".bak-noregen"

# 优先从备份恢复干净版本
src = BAK if os.path.exists(BAK) else P
lines = io.open(src, encoding="utf-8", errors="replace").read().splitlines(True)
print("来源:", os.path.basename(src), "行数:", len(lines))

out, removed, i = [], 0, 0
while i < len(lines):
    ln = lines[i]
    if ln.startswith("build build.ninja") and ": RERUN_CMAKE" in ln:
        i += 1
        # 连带吃掉紧随其后的缩进行（pool = console 等）
        while i < len(lines) and lines[i][:1] in (" ", "\t"):
            i += 1
        removed += 1
        continue
    out.append(ln)
    i += 1

if removed == 0:
    print("未找到 regen 语句")
    sys.exit(0)

try:
    os.chmod(P, 0o666)
except OSError:
    pass
io.open(P, "w", encoding="utf-8", newline="\n").writelines(out)
print(f"OK: 删除 {removed} 条 regen 语句（含缩进属性），行数 {len(out)}")
