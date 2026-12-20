# 自动收集 commands/ 目录中的所有 .c 文件
# 注意：ESP-IDF 组件 CMakeLists 会被 component_get_requirements 以 script 模式解析，
# 该模式不支持 CONFIGURE_DEPENDS，故不能添加；新增 .c 文件后需触发重新配置
# （idf.py reconfigure 或修改本文件）才会被 GLOB 收集到。
#
# 2026-12-17: 新增 commands/video_commands.c（固件视频播放）。如果你用的是
# 之前就存在的 build 目录，GLOB 不会自动发现新文件，会出现
# `undefined reference to register_video_commands`；本行改动会触发 CMake
# 重新配置，正常的 `idf.py build` 即可。仍报错时执行 `idf.py reconfigure`
# 或删掉 build 目录后重编。
file(GLOB COMMAND_SOURCES "${CMAKE_CURRENT_SOURCE_DIR}/commands/*.c")
# 显式再挂一次视频指令源文件（REMOVE 去重）：即使某个构建脚本用旧的源列表，
# 只要重新配置过就一定能编进来。
set(VIDEO_COMMAND_SRC "${CMAKE_CURRENT_SOURCE_DIR}/commands/video_commands.c")
list(REMOVE_ITEM COMMAND_SOURCES "${VIDEO_COMMAND_SRC}")
list(APPEND COMMAND_SOURCES "${VIDEO_COMMAND_SRC}")
# 2026-12-18: 新增 commands/avi_player.c（SD 卡 AVI：MJPEG + PCM）。
# 与上面同理，显式挂一次并触发重新配置，避免旧 build 目录 GLOB 漏文件导致
# `undefined reference to register_avi_commands`。
set(AVI_COMMAND_SRC "${CMAKE_CURRENT_SOURCE_DIR}/commands/avi_player.c")
list(REMOVE_ITEM COMMAND_SOURCES "${AVI_COMMAND_SRC}")
list(APPEND COMMAND_SOURCES "${AVI_COMMAND_SRC}")

# 部分外设 Lua 驱动模块仅在特定芯片可用，按目标条件加入（S3 保持不变，C3 等自动剔除）：
# - touch:    ESP32 / S2 / S3 / C2 / C6 支持（C3/C5/P4 无 touch 外设）
# - mcpwm:    ESP32 / S2 / S3 / C6 / P4 支持（C3/C2 无 MCPWM 外设）
# - pcnt:     ESP32 / S2 / S3 / P4 支持（C3/C2/C6 无 PCNT 外设）
set(EXTRA_LUA_DRIVER_SRCS)
set(EXTRA_LUA_DRIVER_REQS)
if(IDF_TARGET MATCHES "^(esp32|esp32s2|esp32s3|esp32c2|esp32c6)$")
    list(APPEND EXTRA_LUA_DRIVER_SRCS "lua/modules/lua_driver_touch.c")
    list(APPEND EXTRA_LUA_DRIVER_REQS esp_driver_touch_sens)
endif()
if(IDF_TARGET MATCHES "^(esp32|esp32s2|esp32s3|esp32c6|esp32p4)$")
    list(APPEND EXTRA_LUA_DRIVER_SRCS "lua/modules/lua_driver_mcpwm.c")
    list(APPEND EXTRA_LUA_DRIVER_REQS esp_driver_mcpwm)
endif()
set(LUA_PCNT_SRCS "lua/modules/lua_driver_pcnt.c")
set(LUA_PCNT_REQS esp_driver_pcnt)
if(NOT IDF_TARGET MATCHES "^(esp32|esp32s2|esp32s3|esp32s31|esp32p4)$")
    set(LUA_PCNT_SRCS)
    set(LUA_PCNT_REQS)
endif()

# 中文字库按目标选择：C3（4MB flash、无屏）用空壳版省 2.1MB，其余目标用全量版
if(IDF_TARGET STREQUAL "esp32c3")
    set(FONT_PUHUI_SRC "fonts/font_puhui_16_4_stub.c")
    set(FONT_PUHUI_22_SRC)   # C3 不带阅读大字体
else()
    set(FONT_PUHUI_SRC "fonts/font_puhui_16_4.c")
    set(FONT_PUHUI_22_SRC "fonts/font_puhui_22_4.c")   # 电子书阅读 22px 大字体（常用字集 + 16px fallback）
endif()

# ==================== Lua 脚本引擎（功能裁剪）====================
# 默认关闭；需要语音画图 / execute_lua 时在 menuconfig 打开。
# 注意：本文件也会被 component_get_requirements 以 script 模式解析（无 CONFIG_*），
# 因此这里直接读 sdkconfig 判断，不能使用 if(CONFIG_xxx)。
# 构建目录不一定在工程内（如 -B D:/build/x）。component_get_requirements 以 script 模式
# 包含本文件时，CMAKE_CURRENT_SOURCE_DIR / CMAKE_CURRENT_LIST_DIR 都指向「构建目录」，
# 拼 ../sdkconfig 会读到构建目录的父目录里去。IDF 会把工程侧信息写进 SDKCONFIG 和
# PROJECT_DIR 两个变量（script 模式下同样可用），优先用它们定位。
if(SDKCONFIG AND IS_ABSOLUTE "${SDKCONFIG}" AND EXISTS "${SDKCONFIG}")
    set(_SDKCONFIG_FILE "${SDKCONFIG}")
elseif(SDKCONFIG AND EXISTS "${PROJECT_DIR}/${SDKCONFIG}")
    set(_SDKCONFIG_FILE "${PROJECT_DIR}/${SDKCONFIG}")
else()
    set(_SDKCONFIG_FILE "${PROJECT_DIR}/sdkconfig")
endif()
# set-target 首次配置时 sdkconfig 尚未生成，file(STRINGS) 会直接报错；
# 此时按默认（Lua 关闭）处理即可。
set(_LUA_ENABLED)
if(EXISTS "${_SDKCONFIG_FILE}")
    file(STRINGS "${_SDKCONFIG_FILE}" _LUA_ENABLED REGEX "^CONFIG_ENABLE_LUA=y$")
endif()
set(LUA_SRCS)
if(_LUA_ENABLED)
    set(DHT_REQUIRES dht)
    list(APPEND LUA_SRCS
        "lua/all.c"
        "lua/runtime/lua_runtime.c"
        "lua/lua_lvgl.c"
        "lua/modules/lua_module_delay.c"
        "lua/modules/lua_module_system.c"
        "lua/modules/lua_module_json.c"
        "lua/modules/lua_module_gpio.c"
        "lua/modules/lua_module_led.c"
        "lua/modules/lua_module_environmental_sensor.c"
        "lua/modules/lua_driver_adc.c"
        "lua/modules/lua_driver_uart.c"
        "lua/modules/lua_module_ledc.c"
        "lua/modules/lua_module_storage.c"
        "lua/modules/lua_driver_i2c.c"
        "lua/modules/lua_module_button.c"
        "lua/modules/lua_module_keys.c"
        "lua/modules/lua_module_sound.c"
        "lua/modules/lua_driver_rmt.c"
        "lua/modules/lua_module_http.c"
        "lua/modules/lua_module_net.c"
        "lua/modules/lua_module_sci.c"
        "lua/modules/lua_module_thread.c"
        "lua/modules/thread_job.c"
        "lua/modules/thread_sync.c"
        "lua/modules/cap_lua_jobs.c"
        "lua/modules/lua_module_ai.c"
        "lua/modules/lua_module_music.c"
        "lua/modules/lua_module_device.c"
        ${LUA_PCNT_SRCS}
        ${EXTRA_LUA_DRIVER_SRCS}
    )
else()
    # Lua 关闭时不再依赖 lua 驱动组件与 DHT 传感器组件
    set(EXTRA_LUA_DRIVER_SRCS)
    set(EXTRA_LUA_DRIVER_REQS)
    set(LUA_PCNT_SRCS)
    set(LUA_PCNT_REQS)
    set(DHT_REQUIRES)
endif()

# 蓝牙配网（NimBLE）仅在 BLE 版固件中链接；AP 版不引入 bt 组件，省 Flash/RAM
set(_PROV_BLE_ENABLED)
if(EXISTS "${_SDKCONFIG_FILE}")
    file(STRINGS "${_SDKCONFIG_FILE}" _PROV_BLE_ENABLED REGEX "^CONFIG_PROV_TYPE_BLE=y$")
endif()
set(PROV_REQUIRES)
if(_PROV_BLE_ENABLED)
    list(APPEND PROV_REQUIRES bt)
endif()

# ==================== 可选功能模块（menuconfig 编译期选择）====================
# 与 Lua 一样，这里直接读 sdkconfig，兼容 component_get_requirements 的 script 模式。
# 注意：游戏中心/应用商店/电子书已不是编译选项，game_mode.c 与对应桌面入口
# 始终编译（游戏与电子书本体是 Lua 应用，由应用商店安装/卸载）。
set(_FEATURE_INTERCOM_ENABLED)
if(EXISTS "${_SDKCONFIG_FILE}")
    file(STRINGS "${_SDKCONFIG_FILE}" _FEATURE_INTERCOM_ENABLED REGEX "^CONFIG_FEATURE_INTERCOM=y$")
endif()

# 好友/对讲关闭时用空实现替代，并移除对应指令注册
set(INTERCOM_SRC "intercom.c")
set(INTERCOM_COMMAND_SRC "${CMAKE_CURRENT_SOURCE_DIR}/commands/intercom_commands.c")
if(NOT _FEATURE_INTERCOM_ENABLED)
    set(INTERCOM_SRC "intercom_stub.c")
    list(REMOVE_ITEM COMMAND_SOURCES "${INTERCOM_COMMAND_SRC}")
endif()

# 可选功能对应的启动器图标（游戏/商店/电子书入口固定编译，图标固定加入）
set(LAUNCHER_OPTIONAL_ICONS)
if(_FEATURE_INTERCOM_ENABLED)
    list(APPEND LAUNCHER_OPTIONAL_ICONS "assets/launcher_friend_icon.c")
endif()

idf_component_register(
    SRCS "main.c" "device_id.c" "wifi.c" "websocket.c" "audio.c" "wakeup.c"
         "provisioning.c" "captive_portal.c"
         "hardware_io.c" "network_audio.c" "ota_update.c"
         "power_manager.c"
         "battery.c" "keys.c" "sdcard.c" "game_mode.c" "launcher.c" "launcher_apps.c" ${INTERCOM_SRC}
         "bt_speaker.c"   # 蓝牙音箱 A2DP 输出（S31 经典蓝牙，其他目标编译为空壳）
         # 板级包核心（board_select.h 自动选择板型，无需手动添加板型源文件）
         "boards/board.c"
         # 板级扩展组件（extras，各板型按需挂载到 BOARD_CONFIG.extras）
         "boards/extras/extras_led.c"
         "boards/extras/extras_status_led.c"
         # 显示模块（驱动架构）
         "displays/display.c"
         "displays/display_lcd.cpp"
         "displays/display_uart.c"
         # EEUI 移植层
         "eeui_port.cpp" "gif_downloader.cpp"
         # 菜单图标位图（阿里图标库 PNG 转 LVGL RGB565A8 数组）
         "assets/launcher_ai_icon.c"
         "assets/launcher_settings_icon.c"
         "assets/launcher_weather_icon.c"
         "assets/launcher_calendar_icon.c"
         # 游戏 / 应用商店 / 电子书入口固定编译（本体是商店安装的 Lua 应用）
         "assets/launcher_games_icon.c"
         "assets/launcher_store_icon.c"
         "assets/launcher_ebook_icon.c"
         ${LAUNCHER_OPTIONAL_ICONS}
         # 关于页抖音二维码（200x200 RGB565 不透明）
         "assets/about_qr.c"
         # 设置页（WiFi 网络 / 关于）与 WiFi 记录持久化
         "settings_mode.c"
         "wifi_store.c"
         # 天气应用（全屏页面，数据来自服务端 /sdk/weather）
         "weather_app.c"
         # 天气页背景插画（240x240 RGB565 不透明，整图铺满；
         # 天气状态靠染色 + 代码叠加雨雪实现，不再按状态各存一张图）
         "assets/weather_bg.c"
         # 系统配色主题（深色薄荷青 / 米白浅色 / 纯黑极简）
         "ui_theme.c"
         # 系统壁纸（竖向渐变预设 + NVS 持久化）
         "ui_wallpaper.c"
         # 统一样式基础件（头部 / 列表行 / 卡片 / 弹窗 / 状态集群）
         "ui_kit.c"
         # 中文字库按目标选择：4MB flash 无屏板型（C3）用空壳版省 2.1MB
         ${FONT_PUHUI_SRC}
         ${FONT_PUHUI_22_SRC}
         "fonts/weather_icons.c"
         # 夜间月亮（32x32，月牙）
         "fonts/weather_icon_moon.c"
         # 天气页超大温度数字（72px，0-9 ° - .）
         "fonts/font_weather_num_72.c"
         # 音频编解码器（menuconfig → 音频编解码器 选择，未选 ES8311 时函数不被调用）
         "audio_codec/es8311.c"
         ${COMMAND_SOURCES}
         # Lua 5.4 解释器（CONFIG_ENABLE_LUA 控制，默认不编译）
         ${LUA_SRCS}
         # MP3 解码器
         "helix_mp3/mp3dec.c" "helix_mp3/bitstream.c" "helix_mp3/buffers.c"
         "helix_mp3/dct32.c" "helix_mp3/dequant.c" "helix_mp3/dqchan.c"
         "helix_mp3/huffman.c" "helix_mp3/hufftabs.c" "helix_mp3/imdct.c"
         "helix_mp3/mp3tabs.c" "helix_mp3/polyphase.c" "helix_mp3/scalfact.c"
         "helix_mp3/stproc.c" "helix_mp3/subband.c" "helix_mp3/trigtabs.c"
         "helix_mp3/mp3_decoder_wrapper.c"
    INCLUDE_DIRS "." "helix_mp3" "boards" "boards/extras" "emos" "fonts" "commands" "displays"
                 "audio_codec"
                 "lua" "lua/include" "lua/runtime" "lua/modules"
    REQUIRES esp_wifi esp_event nvs_flash esp_netif esp_http_client esp_coex
             esp_websocket_client esp_lcd esp_timer cjson esp-sr esp_http_server
             bt
             espressif__esp_new_jpeg
             esp_driver_jpeg
             ${PROV_REQUIRES}
             esp_adc app_update spiffs
             fatfs sdmmc esp_driver_sdmmc
             esp_driver_gpio esp_driver_i2s esp_driver_spi esp_driver_ledc esp_driver_rmt esp_driver_uart
             esp_driver_usb_serial_jtag
             esp_ringbuf
             ${EXTRA_LUA_DRIVER_REQS} ${DHT_REQUIRES} esp_driver_i2c
             esp_driver_pcnt
            )

# esp_driver_pcnt 已直接加入上方 REQUIRES 列表（v6.1.1 下 REQUIRES_APPEND 在
# script 模式不生效，会导致头文件路径不传递、driver/pulse_cnt.h 找不到）。

# Kconfig.gen 由 gen_boards.py 自动生成，通过 Kconfig.projbuild source 引入

# ==================== 板型定义自动生成 ====================
# 当 boards/defs/ 目录中的板型定义文件变化时，自动重新生成 Kconfig.gen 和 board_select.h
# 添加新板型只需在 defs/ 下创建 .h 文件，然后 idf.py reconfigure 即可
set(GEN_BOARDS_SCRIPT "${CMAKE_CURRENT_SOURCE_DIR}/boards/tools/gen_boards.py")
file(GLOB BOARD_DEF_FILES "${CMAKE_CURRENT_SOURCE_DIR}/boards/defs/*.h")

add_custom_command(
    OUTPUT "${CMAKE_CURRENT_SOURCE_DIR}/boards/Kconfig.gen"
           "${CMAKE_CURRENT_SOURCE_DIR}/boards/board_select.h"
    COMMAND python ${GEN_BOARDS_SCRIPT}
    DEPENDS ${GEN_BOARDS_SCRIPT} ${BOARD_DEF_FILES}
    WORKING_DIRECTORY "${CMAKE_CURRENT_SOURCE_DIR}/boards"
    COMMENT "扫描 boards/defs/ 生成 Kconfig.gen 和 board_select.h"
    VERBATIM
)

add_custom_target(gen_boards DEPENDS
    "${CMAKE_CURRENT_SOURCE_DIR}/boards/Kconfig.gen"
    "${CMAKE_CURRENT_SOURCE_DIR}/boards/board_select.h"
)
add_dependencies(${COMPONENT_LIB} gen_boards)

# ==================== 固件版本串（仅用于展示）====================
# git 只用于生成固件签名里的 ver= 展示串（仓库不可用时回退 unknown）。
# 固件 ID（bin_id）不再和 git 绑定：改为取 ESP-IDF 写入镜像的
# app_elf_sha256（内容哈希），见 board_get_bin_id()。
execute_process(
    COMMAND git rev-parse --short=12 HEAD
    WORKING_DIRECTORY ${CMAKE_CURRENT_SOURCE_DIR}
    OUTPUT_VARIABLE GIT_COMMIT_SHORT
    OUTPUT_STRIP_TRAILING_WHITESPACE
    ERROR_QUIET
    RESULT_VARIABLE GIT_COMMIT_RESULT
)
if(NOT GIT_COMMIT_RESULT EQUAL 0 OR GIT_COMMIT_SHORT STREQUAL "")
    set(GIT_COMMIT_SHORT "unknown")
endif()

# 检测当前选中的板卡（CONFIG_BOARD_<NAME>=y）
set(ACTIVE_BOARD_NAME "unknown")
foreach(_def ${BOARD_DEF_FILES})
    get_filename_component(_name ${_def} NAME)
    # 只去掉末尾 .h，保留文件名内部点号（如 esp32s3_breadboard_1.54_lcd）。
    # CMake 4.x 的 NAME_WE 会在第一个点处截断，导致与 Kconfig 符号（点→下划线）不匹配
    string(REGEX REPLACE "\\.h$" "" _base "${_name}")
    string(TOUPPER "${_base}" _base_upper)
    string(REPLACE "." "_" _cfg "${_base_upper}")
    if(CONFIG_BOARD_${_cfg})
        set(ACTIVE_BOARD_NAME "${_base}")
    endif()
endforeach()

# 配网类型参与固件签名：BLE / WiFi(AP) 版固件分别登记，
# 服务端 OTA 按类型分槽激活，互不干扰
if(CONFIG_PROV_TYPE_AP)
    set(PROV_TAG "wifi")
else()
    set(PROV_TAG "ble")
endif()

# ==================== 固件结构化签名（esp-ai-fw:）====================
# 编译期注入签名串 "esp-ai-fw:prov=wifi;board=xxx;display=st7789_240;ver=062438e-dirty"，
# 服务端收到上传的固件 bin 后直接扫描二进制提取标识，不再依赖文件名——
# 用户用 idf.py 自己编译的产物（esp-ai-idf-client.bin）上传后也能正确归入
# BLE/WiFi 激活槽位并自动登记版本号。
# 可扩展：将来加屏幕型号之外的标识（音频芯片、flash 大小等）直接追加 ;key=value，
# 服务端按 k=v 解析、未知键原样保留，向后兼容。
# 显示型号标识：从激活板卡 def 文件的 BOARD_DISPLAY_* 宏推断
set(FW_DISPLAY_TAG "none")
foreach(_def ${BOARD_DEF_FILES})
    get_filename_component(_name ${_def} NAME)
    string(REGEX REPLACE "\\.h$" "" _base "${_name}")
    if(_base STREQUAL ACTIVE_BOARD_NAME)
        file(READ "${_def}" _def_content)
        if(_def_content MATCHES "BOARD_DISPLAY_ST7789")
            set(FW_DISPLAY_TAG "st7789_240")
        elseif(_def_content MATCHES "BOARD_DISPLAY_ILI9341")
            set(FW_DISPLAY_TAG "ili9341_320x240")
        elseif(_def_content MATCHES "BOARD_DISPLAY_SSD1306")
            set(FW_DISPLAY_TAG "ssd1306_128x64")
        endif()
        break()
    endif()
endforeach()
# 完整版本号（git describe，与设备 OTA 上报的 FIRMWARE_VERSION 口径一致；失败回退 commit 短哈希）
execute_process(
    COMMAND git describe --tags --always --dirty
    WORKING_DIRECTORY ${CMAKE_CURRENT_SOURCE_DIR}
    OUTPUT_VARIABLE GIT_DESCRIBE
    OUTPUT_STRIP_TRAILING_WHITESPACE
    ERROR_QUIET
    RESULT_VARIABLE GIT_DESCRIBE_RESULT
)
if(NOT GIT_DESCRIBE_RESULT EQUAL 0 OR GIT_DESCRIBE STREQUAL "")
    set(GIT_DESCRIBE "${GIT_COMMIT_SHORT}")
endif()
set(ESP_AI_FW_SIG "esp-ai-fw:prov=${PROV_TAG};board=${ACTIVE_BOARD_NAME};display=${FW_DISPLAY_TAG};ver=${GIT_DESCRIBE}")
message(STATUS "固件签名: ${ESP_AI_FW_SIG}")
# 固件版本号（OTA 上报 + 与服务端版本比对）。顶层 CMakeLists 的 add_definitions
# 在 IDF 组件子目录里不生效，main 组件一直拿的是 config.h 的兜底 "1.0.0"，
# 导致设备上报的版本与服务端登记版本无法比对（同版本也会被判成新版本）。
if(NOT DEFINED GIT_FIRMWARE_VERSION OR GIT_FIRMWARE_VERSION STREQUAL "")
    set(GIT_FIRMWARE_VERSION "1.0.0")
endif()
add_definitions("-DFIRMWARE_VERSION=\"${GIT_FIRMWARE_VERSION}\"")
# 签名串中的 ';' 是 CMake 的 list 分隔符，必须转义后才能传入 add_definitions，
# 否则编译命令行被拆散、后续编译参数被当成源文件名导致 cc1 fatal error
string(REPLACE ";" "\\;" ESP_AI_FW_SIG_ESC "${ESP_AI_FW_SIG}")
add_definitions("-DESP_AI_FW_SIG=\"${ESP_AI_FW_SIG_ESC}\"")