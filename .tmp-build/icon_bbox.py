import re, sys, pathlib

for name in ["launcher_ai_icon", "launcher_games_icon", "launcher_ebook_icon",
             "launcher_friend_icon", "launcher_settings_icon"]:
    p = pathlib.Path("main/assets") / (name + ".c")
    txt = p.read_text(encoding="utf-8")
    body = txt.split("_map[] = {", 1)[1].split("};", 1)[0]
    vals = bytes(int(x, 16) for x in re.findall(r"0x([0-9a-fA-F]{2})", body))
    alpha = vals[56 * 56 * 2:56 * 56 * 2 + 56 * 56]
    xs = [i % 56 for i, a in enumerate(alpha) if a > 8]
    ys = [i // 56 for i, a in enumerate(alpha) if a > 8]
    if not xs:
        print(name, "EMPTY")
        continue
    w = max(xs) - min(xs) + 1
    h = max(ys) - min(ys) + 1
    print("%-24s content %2dx%-2d  bbox x%d..%d y%d..%d  ratio %.2f" %
          (name, w, h, min(xs), max(xs), min(ys), max(ys), w / h))
