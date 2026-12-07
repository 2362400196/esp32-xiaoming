# menuconfig 配置说明

固件通过 `idf.py menuconfig` 进行编译期配置。项目自定义的配置项全部收纳在顶层菜单 **`XiaoMing Project Configuration`** 中，与 ESP-IDF 标准选项分开，打开后一眼就能找到。

## 打开与生效

```bash
idf.py menuconfig     # 打开配置界面（方向键移动，回车进入，空格切换，S 保存，Q 退出）
idf.py build          # 保存后会自动 reconfigure，直接编译即可
```

- 配置保存在项目根目录的 `sdkconfig` 文件中（**不进 git**），全部配置项的默认值来自 `sdkconfig.defaults`。
- 修改配置后**必须重新编译**，配置是编译期宏，不是运行时设置。
- 如果改动后出现奇怪的编译错误，先 `idf.py fullclean` 再 `idf.py build`。

## 菜单结构总览

```
XiaoMing Project Configuration --->    ← 项目配置（本文档重点）
    配网方式 (AP 热点配网) --->
    选择开发板型号 (ai_vox3) --->
    音频编解码器 (ES8311) --->
    [*] 启用 Lua 脚本引擎（所有固件必选）
    [*] 好友 / 语音对讲
    日志级别 (生产模式) --->
```

> 菜单标题（如 `XiaoMing Project Configuration`）必须用英文：ESP-IDF 会把菜单标题写进 `sdkconfig` 的注释行，esp-sr 组件的 movemodel.py 在 Windows 下用 GBK 编码读该文件，出现 UTF-8 中文会直接构建失败。各条目的中文显示名（prompt）不受影响。

其余顶层菜单（Build type、Partition Table、Component config 等）都是 ESP-IDF / 组件自带的标准配置，一般不需要动，个别常用项见文末。

---

## 项目配置项详解

### 1. 配网方式（`PROV_TYPE`）

设备第一次开机（或恢复出厂后）进入配网模式的方式。

| 选项 | 配置名 | 说明 |
|------|--------|------|
| BLE 蓝牙配网 (NimBLE) | `PROV_TYPE_BLE` | 手机 App / 小程序扫描屏幕二维码一键配网，体验最好 |
| AP 热点配网 | `PROV_TYPE_AP`（默认） | 设备开热点，手机连入后弹出 Captive Portal 页面填 WiFi |

> BLE 配网依赖 NimBLE 协议栈，会增加约 100KB Flash 占用；C3 板内存有限，建议 AP 配网。

### 2. 选择开发板型号（`BOARD_TYPE`）

板型决定引脚定义、屏幕驱动、按键布局等全部硬件抽象。菜单内容由 `main/boards/tools/gen_boards.py` 扫描 `boards/defs/` 自动生成（`boards/Kconfig.gen`，勿手动编辑），当前内置 5 种：

| 板型 | 芯片 | 硬件 |
|------|------|------|
| `esp32c3_supermini` | ESP32-C3 | ES8311 全双工，无屏 |
| `ai_vox3`（默认） | ESP32-S3 | ES8311 + 240x240 LCD |
| `esp32s3_breadboard` | ESP32-S3 | 面包板，无屏幕 |
| `esp32s3_breadboard_1.54_lcd` | ESP32-S3 | 面包板 + 1.54 寸 LCD |
| `esp32s3_breadboard_2.8_lcd` | ESP32-S3 | 面包板 + 2.8 寸 LCD 240x320 |

> 切换板型的完整步骤、板型差异与选择建议见 [切换开发板](/dev/client/idf-board-switch)；想接入自己的板子见 [适配自己的开发板](/dev/client/idf-board-adaptation)。

> 注意：C3 与 S3 的板型按当前 `idf.py set-target` 的芯片目标过滤显示，切芯片后需重新选板型。

### 3. 音频编解码器（`AUDIO_CODEC`）

与板型解耦的音频前端选择。

| 选项 | 配置名 | 说明 |
|------|--------|------|
| I2S 直连 (INMP441 + MAX98357) | `AUDIO_CODEC_NONE`（默认） | 麦克风、扬声器各走一路独立 I2S 总线 |
| ES8311 (全双工 I2S) | `AUDIO_CODEC_ES8311` | 单 I2S 总线全双工收音 + 放音，需要板型定义提供 `es8311_cfg` 引脚配置 |

> 选用 ES8311 前请确认所选板型定义里有 `es8311_cfg`，否则编译报缺引脚。驱动细节见 [ES8311 开发指南](/dev/client/idf-es8311)。

### 4. 启用 Lua 脚本引擎（`ENABLE_LUA`）

- 默认开启（`y`），**所有固件必选**。
- Lua 5.4 解释器与全部 Lua 模块（LVGL 绘图 / GPIO / HTTP / 线程等）是设备的基础能力，小游戏、电子书、应用商店、语音画图都依赖它。
- 关掉它游戏、电子书、商店全部失效，请保持开启。

### 5. 可选功能

唯一保留的功能开关，**关闭后对应代码不参与编译**：

| 配置项 | 菜单显示 | 默认 | 关闭后 |
|--------|----------|------|--------|
| `FEATURE_INTERCOM` | 好友 / 语音对讲 | 开 | 不编译 intercom.c（好友列表、来电弹窗、全双工对讲），显著省 Flash 与内部 RAM，相关 WebSocket 信令自动忽略 |

#### 为什么没有游戏 / 电子书 / 应用商店 / 传感器的开关？

它们**不是编译选项**，开关在运行时由应用或 Lua 脚本决定：

- **游戏 / 电子书 / 商店应用**：本体都是 Lua 应用，由服务端应用商店安装 / 卸载，内容与固件解耦；而游戏菜单、应用商店、电子书阅读器这些**入口**属于设备基础框架，始终编译进固件。
- **DHT 温湿度传感器**：`environmental_sensor` 的 DHT 后端始终编译，Lua 脚本里调 `environmental_sensor.new({type="dht", pin=4})` 就能用，不调用则零开销——**用不用是脚本说了算，不需要重新编译固件**。

```
固件（固定编译）                     应用商店 / Lua 脚本（运行时）
├── 游戏菜单入口                      ├── 贪吃蛇 / 2048 / …（商店安装）
├── 应用商店入口                      ├── 日历 / 电子书阅读包（商店安装）
├── 电子书阅读器（Lua 驱动）           └── DHT 传感器读取（脚本按需 new）
└── DHT 后端（始终编译）
```

> 想给设备加更多可选能力开关？在 `main/Kconfig.projbuild` 里加一个 `config FEATURE_XXX`，再用 `#if CONFIG_FEATURE_XXX` 包住对应代码即可。

### 6. 日志级别（`LOG_LEVEL_CHOICE`）

| 选项 | 配置名 | 说明 |
|------|--------|------|
| 生产模式 (仅 Warning + Error) | `LOG_LEVEL_PRODUCTION`（默认） | 只输出警告和错误，串口噪音最小，正式出货用 |
| 调试模式 (全部输出) | `LOG_LEVEL_DEBUG` | 输出全部 Info/Debug 日志，排查问题用 |

> 日志分级框架见 `main/log_system.h`。调试完记得切回生产模式，避免影响运行性能。

---

## ESP-IDF 标准配置速查

以下顶层菜单属于 ESP-IDF 自带配置，偶尔会用到：

| 菜单 | 常见用途 |
|------|----------|
| `Partition Table` | 分区表。项目已自带 `partitions.csv`，选 **Custom partition table CSV** 指向它，一般不动 |
| `Serial flasher config` | Flash 大小（须与实际板子一致，S3 板常用 16MB）、Flash 模式/频率 |
| `ESP Speech Recognition` | esp-sr 语音识别组件：唤醒词模型（WakeNet9）、灵敏度等。**注意**：这里的 `SR_WN_*` 模型勾选与 `main/config.h` 的唤醒词宏不联动，切换唤醒词的完整流程见 [编译固件 · 切换唤醒词](/dev/client/idf-compile) |
| `Component config → ESP-LVGL` | LVGL 显示框架参数（项目已调好，不建议改） |

## 在代码中使用配置

menuconfig 保存后，每个配置项都会生成 `CONFIG_XXX` 宏，C 代码里直接条件编译：

```c
#if CONFIG_PROV_TYPE_BLE
    // BLE 配网实现
#else
    // AP 配网实现
#endif

#if CONFIG_FEATURE_INTERCOM
    // 对讲相关代码
#endif
```

配置项定义在 `main/Kconfig.projbuild`（项目配置）与 `main/boards/Kconfig.gen`（板型菜单，自动生成）。板型相关的引脚宏来自 `boards/defs/` 一板一文件，不走 menuconfig。

## 常见场景速查

| 我想… | 操作 |
|--------|------|
| 换一块开发板 | `XiaoMing Project Configuration → 选择开发板型号`，然后 `idf.py build` |
| 改用蓝牙配网 | `配网方式 → BLE 蓝牙配网 (NimBLE)` |
| 板子用的是 ES8311 | `音频编解码器 → ES8311 (全双工 I2S)`，并确认板型提供 `es8311_cfg` |
| 固件太大 / 不需要对讲 | 关掉 `好友 / 语音对讲` 开关 |
| 看不到设备日志 | `日志级别 → 调试模式`，重编译烧录，排完切回生产模式 |
| 切换唤醒词 | menuconfig 勾选 esp-sr 对应模型 + 手动改 `main/config.h`，见 [编译固件 · 切换唤醒词](/dev/client/idf-compile) |

> 游戏和应用不是在 menuconfig 里装的——设备开机进「应用商店」，或让 AI 直接安装，见 [应用商店](/guide/features)。
