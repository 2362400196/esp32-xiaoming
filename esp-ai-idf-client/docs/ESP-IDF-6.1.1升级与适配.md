# ESP-IDF 升级到 v6.1.1 与项目适配记录

> 升级时间：2026-12-09
> 目标芯片：ESP32-S3（16MB Flash / 8MB PSRAM，OTA 双分区各 5MB）

## 1. 结果

| 项目 | 升级前 | 升级后 |
|------|--------|--------|
| ESP-IDF | v6.0.2 | **v6.1.1** |
| 交叉编译器 | xtensa-esp-elf 15.2.0_20251204 | 同版本（6.1.1 未换编译器） |
| clang | esp-19.1.2 | **esp-21.1.3_20260408** |
| OpenOCD | v0.12.0-20251215 | v0.12.0-20260831 |
| GDB | 16.3_20250913 | 17.1_20260402 |
| CMake / Ninja | 4.0.3 / 1.12.1 | 同版本 |
| 全量编译 | ✅ | ✅ `esp-ai-idf-client.bin` 4,599,152 B（5MB 分区余 12%） |

**结论：源码零改动即可在 6.1.1 上编译通过。** 本次适配工作集中在工具链安装与构建脚本路径。

## 2. 安装位置

```
D:\idf\.espressif\v6.1.1\esp-idf                        ESP-IDF 源码（v6.1.1）
D:\idf\.espressif\v6.1.1\tools\python\v6.1.1\venv        IDF 专用 Python 环境
D:\idf\.espressif\v6.1.1\tools\xtensa-esp-elf\...        xtensa 交叉编译器
D:\idf\.espressif\v6.1.1\tools\esp-clang\...             clang 工具链
D:\idf\.espressif\v6.1.1\espidf.constraints.v6.1.txt    Python 依赖约束（idf.py 检查用）
```

旧的 `D:\idf\.espressif\v6.0.2` 已删除（约 11 GB，D 盘当时只剩 1.9 GB，
编译必然失败）。重装所需的 EIM 配置仍保留在 `D:\idf\eim_config.toml`。

## 3. 构建脚本改动

- `build.ps1`：
  - 路径全部指向 `v6.1.1`；ninja/ccache/cmake 改用 `v6.1.1\tools` 下的副本（原来借用 `C:\Espressif\tools`）。
  - 新增 `Set-Location $PSScriptRoot`：可从任意目录调用（之前必须在工程根目录执行）。
  - 默认构建目录改到 `D:\esp32-build\build`（用户显式传 `-B` 时以用户为准）。
  - 调用 idf.py 期间把 `$ErrorActionPreference` 临时切成 `Continue`：idf.py 会把 Kconfig
    的 `NOTE` 打到 stderr，PowerShell 在 `Stop` 下会把它当终止性错误，编译刚开始就中断。
- `build_firmware.py`：`IDF6_ROOT/IDF6_VENV/NINJA/CCACHE` 同步到 6.1.1，新增 `BUILD_DIR`
  常量（`D:\esp32-build\build`），编译与打包读同一目录。
- `build_nomsys.py`：`IDF_PATH` 兜底默认值改为 `v6.1.1`。
- `.cursor/mcp.json`：esp-idf-mcp 指向新 venv / idf.py，并补 `IDF_TOOLS_PATH`
  与 `IDF_PYTHON_ENV_PATH`。

验证结果（2026-12-09）：
- `.\build.ps1 build` 从空目录全量编译 → `Project build complete`，退出码 0，耗时 10m37s；
- `python build_firmware.py --no-build` 打包 → OTA 固件 4.39 MB / 全量固件 4.76 MB。

## 4. 三个必须知道的坑（否则编译一定失败）

### 4.1 `IDF_TOOLS_PATH` 要指到版本目录，不能带 `tools`

`idf_tools.py` 内部按 `$IDF_TOOLS_PATH\tools\<name>\<version>` 查找工具，
同时 `idf.py` 又按 `$IDF_TOOLS_PATH\espidf.constraints.v6.x.txt` 查找依赖约束。
因此唯一正确的值是：

```
IDF_TOOLS_PATH = D:\idf\.espressif\v6.1.1
```

EIM 生成的激活脚本（`C:\Espressif\tools\Microsoft.v6.1.1.*.ps1`）把它写成了
`...\v6.1.1\tools`，用该脚本会找不到任何工具（`idf_tools check` 全报
"no version found"）。若在终端里手敲，请用上面的值。

### 4.2 有 7 个工具 EIM 没装进新版本目录

EIM 检测到全局目录 `C:\Espressif\tools` 里已有同版本工具，就跳过了复制，
但激活脚本只把 `v6.1.1\tools` 加进 PATH → 编译时找不到编译器。已手工补齐：
`xtensa-esp-elf`、`esp32ulp-elf`、`cmake`、`ninja`、`idf-exe`、`ccache`、`dfu-util`
（`riscv32-esp-elf-gdb` 用 `idf_tools.py install` 单独装）。

**注意目录层级**：`xtensa-esp-elf` 的包内多一层同名目录，
正确结构是 `tools\xtensa-esp-elf\esp-15.2.0_20251204\xtensa-esp-elf\bin`。

### 4.3 C 盘空间不足会伪装成编译错误

C 盘只剩 1.3 GB。`build_nomsys.py` / `run_idf611.py` 已把
`TEMP/TMP/TMPDIR` 指向 `D:\esp32-build\tmp`，否则 cc1 会在编译中途
报 `internal compiler error: Segmentation fault`（临时文件写满）。

## 5. sdkconfig 迁移

`idf.py reconfigure` 已自动迁移，用户配置零丢失：

- 新增 332 行（6.1 新增的 Kconfig 选项，含 BLE Profiles / WiFi CSI 等）；
- 仅移除 1 项：`CONFIG_ESP_TLS_USE_SECURE_ELEMENT`（6.1 已删除该选项）；
- 备份：`sdkconfig.v602.bak`（升级前的 6.0.2 版本）。

## 6. 6.0 → 6.1 破坏性变更评估

官方迁移指南（`docs/en/migration-guides/release-6.x/6.1/`）只有四类：

| 变更 | 对本项目影响 |
|------|--------------|
| LCD：`on_refresh_done` 回调废弃，改用 `on_frame_buf_complete` | 无（未使用 DPI 面板） |
| UART：`uart_set/get_wakeup_threshold` 废弃，改用 `uart_wakeup_setup` | 无（未使用） |
| `idf.py flash` 默认改为差量烧录（`-a/--all` 强制全量） | 无（脚本调 `idf.py flash`，差量更快） |
| Bluedroid `BT_ENC_KEY_SIZE_CTRL_ENABLED` 废弃 | 无（Kconfig 默认值） |

编译时的 `Deprecation notice: hex literal '0' without '0x' prefix` 全部来自
IDF 自身 Kconfig，与本项目无关。

## 7. 编译命令

```powershell
# 项目自带脚本（推荐）
.\build.ps1                     # 编译
.\build.ps1 flash               # 编译 + 烧录（COM3，可 -p COM5 覆盖）

# 手工激活环境
$env:IDF_PATH = "D:\idf\.espressif\v6.1.1\esp-idf"
$env:IDF_TOOLS_PATH = "D:\idf\.espressif\v6.1.1"
$env:IDF_PYTHON_ENV_PATH = "D:\idf\.espressif\v6.1.1\tools\python\v6.1.1\venv"
```

## 8. 未验证项

- ESP32-C3 目标（4MB Flash、字体裁剪版）未重新编译：`set-target` 会改写
  sdkconfig，需要单独一份配置时再验证。
- 实机烧录与运行未验证（本次只做编译验证）。

## 9. 遗留清理（需在普通终端执行）

**9.1 三个旧构建目录**（`build`、`build_old3`、`build_locked`）里还留着指向已删除
v6.0.2 的 CMakeCache。沙箱环境因文件完整性标签无法删除它们，请手动清理：

```powershell
cd C:\Users\23624\Desktop\esp32-xiaoming\esp-ai-idf-client
Remove-Item build, build_old3, build_locked -Recurse -Force
```

新的构建目录是 `D:\esp32-build\build`，删掉这三个不影响编译。

**9.2 C 盘 ccache 缓存（约 0.8GB）**：第一次全量编译时 ccache 用了默认目录
`C:\Users\23624\AppData\Local\ccache`，把 C 盘吃到只剩 100 多 MB。现在两个构建脚本都已
设置 `CCACHE_DIR=D:\esp32-build\ccache`，以后不会再往 C 盘写；旧缓存请手动删除：

```powershell
Remove-Item "$env:LOCALAPPDATA\ccache" -Recurse -Force
```
