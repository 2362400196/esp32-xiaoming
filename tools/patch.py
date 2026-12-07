#!/usr/bin/env python3
"""精确字符串打补丁：读 JSON 里的 [[old, new], ...]，逐个断言唯一命中后写回。"""
import io
import json
import sys


def main():
    if len(sys.argv) != 3:
        print("usage: patch.py <file> <patch.json>")
        return 2
    target, patch = sys.argv[1], sys.argv[2]
    with io.open(patch, "r", encoding="utf-8") as f:
        pairs = json.load(f)
    with io.open(target, "r", encoding="utf-8", newline="") as f:
        src = f.read()
    for i, (old, new) in enumerate(pairs):
        n = src.count(old)
        if n != 1:
            print("FAIL #%d: 命中 %d 次（要求 1）\n---\n%s\n---" % (i, n, old[:400]))
            return 1
        src = src.replace(old, new, 1)
        print("ok #%d" % i)
    with io.open(target, "w", encoding="utf-8", newline="") as f:
        f.write(src)
    print("written %s (%d 处)" % (target, len(pairs)))
    return 0


if __name__ == "__main__":
    sys.exit(main())
