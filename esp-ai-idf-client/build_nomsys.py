"""绕过 idf.py 的 MSYSTEM 检查直接调 main()。

Git Bash / 部分宿主环境里 MSYSTEM 一定存在，而 ESP-IDF 6.0 的 idf.py 在
__main__ 里写成 if MSYSTEM: 警告 elif ... else: main()——也就是说只要
MSYSTEM 存在就**根本不执行 main()**，只打印一行警告后静默退出（退出码 0，
日志里只有那一行）。这里直接 import idf 调 main()，绕开那个分支。

用法: python build_nomsys.py <idf.py 参数...>
"""
import os
import sys

# 宿主（Git Bash / WorkBuddy 外壳）会注入 MSYSTEM，ESP-IDF 6.0 见到它就直接
# 报 "MSys/Mingw is not supported" 并退出。这里在进程内先摘掉，
# 子进程（idf_tools.py / cmake / ninja）继承的就是干净环境。
os.environ.pop("MSYSTEM", None)
os.environ.pop("MSYS", None)

# C 盘只剩 300~400MB，cc1 的临时文件写到 C 盘 Temp 会在编译中途直接段错误
# （internal compiler error: Segmentation fault）。统一挪到 D 盘。
_TMPDIR = "D:/esp32-build/tmp"
os.makedirs(_TMPDIR, exist_ok=True)
for _k in ("TEMP", "TMP", "TMPDIR"):
    os.environ[_k] = _TMPDIR

idf_path = os.environ.get("IDF_PATH") or r"D:\idf\.espressif\v6.0.2\esp-idf"
sys.path.insert(0, os.path.join(idf_path, "tools"))

sys.argv = ["idf.py"] + sys.argv[1:]
import idf  # noqa: E402

idf.main()
