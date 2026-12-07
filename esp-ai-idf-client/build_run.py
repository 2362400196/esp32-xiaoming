"""idf.py 包装器：子进程方式跑 idf.py，并把它的 stdout/stderr 全部落到日志文件。

为什么要这个：本机的 PowerShell 会话把 native 程序的 stderr 当成
NativeCommandError，一旦 idf.py 往 stderr 打一行 NOTE（Kconfig 警告），
外层脚本就被中断，编译停在 CMake 配置阶段。这里让 Python 作为父进程，
用 subprocess 把子进程的两个流都重定向到文件，外壳就再也看不到 stderr。

用法：
    python build_run.py <log> <idf.py 的其余参数...>
"""
import os
import subprocess
import sys

if len(sys.argv) < 3:
    sys.stderr.write("usage: build_run.py <log> <idf args...>\n")
    raise SystemExit(2)

log_path = os.path.abspath(sys.argv[1])
idf_args = sys.argv[2:]
idf_py = os.path.join(os.environ["IDF_PATH"], "tools", "idf.py")

with open(log_path, "wb") as log:
    rc = subprocess.call([sys.executable, idf_py] + idf_args,
                         stdout=log, stderr=log, cwd=os.getcwd())
raise SystemExit(rc)
