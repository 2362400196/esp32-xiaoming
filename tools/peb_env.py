"""读取指定 Windows 进程的环境变量块（只用于排障）。

用法: python tools/peb_env.py <pid> [关键字]
"""
import ctypes
import sys

pid = int(sys.argv[1])
needle = (sys.argv[2] if len(sys.argv) > 2 else "PROXY").upper()

k32 = ctypes.WinDLL("kernel32", use_last_error=True)
ntdll = ctypes.WinDLL("ntdll")

h = k32.OpenProcess(0x0400 | 0x0010, False, pid)
if not h:
    print("OpenProcess failed:", ctypes.get_last_error())
    sys.exit(1)


class PBI(ctypes.Structure):
    _fields_ = [
        ("Reserved1", ctypes.c_void_p),
        ("PebBaseAddress", ctypes.c_void_p),
        ("Reserved2", ctypes.c_void_p * 2),
        ("UniqueProcessId", ctypes.c_void_p),
        ("Reserved3", ctypes.c_void_p),
    ]


def rd(addr, size):
    buf = ctypes.create_string_buffer(size)
    n = ctypes.c_size_t(0)
    ok = k32.ReadProcessMemory(ctypes.c_void_p(addr), buf, size, ctypes.byref(n))
    return buf.raw[: n.value] if ok else None


pbi = PBI()
ret = ntdll.NtQueryInformationProcess(h, 0, ctypes.byref(pbi), ctypes.sizeof(pbi), None)
if ret != 0:
    print("NtQueryInformationProcess failed:", ret)
    sys.exit(1)

peb = pbi.PebBaseAddress
pp = int.from_bytes(rd(peb + 0x20, 8), "little")
env_ptr = int.from_bytes(rd(pp + 0x80, 8), "little")
env_size = int.from_bytes(rd(pp + 0x3F0, 8), "little") or 0x10000
raw = rd(env_ptr, min(env_size, 0x20000)) or b""
txt = raw.decode("utf-16-le", errors="ignore")
found = 0
for kv in txt.split("\x00"):
    if kv and needle in kv.upper():
        print(kv)
        found += 1
if not found:
    print(f"(no env var containing {needle})")
k32.CloseHandle(h)
