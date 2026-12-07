#!/usr/bin/env python3
"""项目卫生清理：只删日志、缓存、临时文件，不碰源码与配置。

用法：
    python tools/clean_project.py            # 预演，只打印
    python tools/clean_project.py --apply    # 真正删除
"""
import glob
import os
import shutil
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
os.chdir(ROOT)

APPLY = "--apply" in sys.argv

# 正在被后端进程写、删不掉的文件
KEEP = {"server.out.log", "server.err.log"}

stats = []
skipped = []


def human(n):
    for u in ("B", "KB", "MB", "GB"):
        if n < 1024:
            return "%.1f%s" % (n, u)
        n /= 1024.0
    return "%.1fTB" % n


def rm_file(p):
    try:
        sz = os.path.getsize(p)
    except OSError:
        return 0, 0
    if not APPLY:
        return 1, sz
    try:
        os.remove(p)
        return 1, sz
    except OSError as e:
        skipped.append((p, str(e)[:70]))
        return 0, 0


def rm_tree(d):
    if not os.path.isdir(d):
        return 0, 0
    n = b = 0
    for base, _dirs, files in os.walk(d):
        for f in files:
            fp = os.path.join(base, f)
            try:
                b += os.path.getsize(fp)
                n += 1
            except OSError:
                pass
    if not APPLY:
        return n, b
    try:
        shutil.rmtree(d)
        return n, b
    except OSError as e:
        skipped.append((d, str(e)[:70]))
        return 0, 0


def stage(name, patterns=(), trees=(), skip=()):
    """patterns: 文件通配；trees: 目录；skip: 排除名"""
    n = b = 0
    for pat in patterns:
        for f in sorted(glob.glob(pat)):
            if os.path.isdir(f) or os.path.basename(f) in skip or f in skip:
                continue
            c, s = rm_file(f)
            n += c
            b += s
    for d in trees:
        c, s = rm_tree(d)
        n += c
        b += s
    stats.append((name, n, b))


# 1. 根目录日志与文本输出
stage("根目录日志/文本", patterns=["*.log", "*.txt"], skip=KEEP)

# 2. 根目录 .tmp-* 临时文件与目录
stage(".tmp-* 临时", patterns=[".tmp-*"], trees=[".tmp-build"])

# 3. 根目录 tmp_* 临时文件与目录（tmp_shots 单列）
stage("tmp_* 临时", patterns=["tmp_*", "tmpn8qbdlki"], trees=[])

# 4. tmp_shots 调试截图
stage("tmp_shots 截图", trees=["tmp_shots"])

# 5. 服务端 __pycache__
pyc_dirs = []
for base, dirs, _files in os.walk("esp-ai-server"):
    p = base.replace("\\", "/")
    if "/.venv" in p or "node_modules" in p:
        dirs[:] = []
        continue
    if os.path.basename(base) == "__pycache__":
        pyc_dirs.append(base)
stage("服务端 __pycache__", trees=pyc_dirs)

# 6. pytest / ruff 缓存
stage("pytest/ruff 缓存", trees=["esp-ai-server/.pytest_cache", "esp-ai-server/.ruff_cache"])

# 7. 服务端 data/*.bak-*
stage("服务端 data/*.bak-*", patterns=["esp-ai-server/data/*.bak*"])

# 8. 固件端根目录日志与 .tmp-*
stage("固件端日志/.tmp-*", patterns=["esp-ai-idf-client/*.log",
                                     "esp-ai-idf-client/*.txt",
                                     "esp-ai-idf-client/.tmp-*"])

# 9. 服务端根目录日志（跳过被占用）
stage("服务端根目录日志", patterns=["esp-ai-server/*.log"], skip=KEEP)

# 10. 未被 firmware_meta 引用的旧 OTA 包
stage("无引用旧 OTA 包", patterns=["esp-ai-server/src/firmware/ai-vox3-wifi.old-*.bin"])

total_n = sum(s[1] for s in stats)
total_b = sum(s[2] for s in stats)

print("%-24s %8s %10s" % ("项目", "文件数", "大小"))
print("-" * 46)
for name, n, b in stats:
    print("%-24s %8d %10s" % (name, n, human(b)))
print("-" * 46)
print("%-24s %8d %10s" % ("合计", total_n, human(total_b)))
if skipped:
    print("\n跳过 %d 项（被占用/权限）:" % len(skipped))
    for p, e in skipped[:8]:
        print("  %s -> %s" % (p, e))
print("\n%s" % ("已删除" if APPLY else "预演模式，未删除；加 --apply 执行"))
