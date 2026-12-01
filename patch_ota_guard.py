# -*- coding: utf-8 -*-
import sys

ROOT = r"C:/Users/23624/Desktop/esp32-xiaoming/esp-ai-idf-client/main"
n = 0

def read_norm(p):
    raw = open(p, "rb").read()
    crlf = b"\r\n" in raw
    return raw.decode("utf-8").replace("\r\n", "\n"), crlf

def write_keep(p, s, crlf):
    out = s.replace("\n", "\r\n") if crlf else s
    open(p, "wb").write(out.encode("utf-8"))

def patch(fn, old, new, tag):
    global n
    p = ROOT + "\\" + fn
    s, crlf = read_norm(p)
    if old not in s:
        print("FAIL [" + tag + "] " + fn)
        sys.exit(1)
    s = s.replace(old, new, 1)
    write_keep(p, s, crlf)
    n += 1
    print("  ok " + tag)

patch("eeui_port.h",
"""void eeui_port_set_ui_suspended(bool suspended);
""",
"""void eeui_port_set_ui_suspended(bool suspended);

/**
 * 查询后台 UI 是否处于挂起状态
 * true 表示当前正被某个全屏应用占用（开机菜单 / 游戏 / 设置 / 对讲 / 天气），
 * 此时自动 OTA 会下载完重启，把用户从当前应用踢回 AI 聊天界面，应跳过。
 */
bool eeui_port_ui_suspended(void);
""", "头文件声明")

patch("eeui_port.cpp",
"""extern "C" void eeui_port_set_ui_suspended(bool suspended)
{""",
"""extern "C" bool eeui_port_ui_suspended(void)
{
    return s_ui_suspended;
}

extern "C" void eeui_port_set_ui_suspended(bool suspended)
{""", "查询实现")

patch("websocket.c",
"""    } else if (s_server_http_base[0] == '\\0') {
        ESP_LOGW(TAG, "服务器 HTTP 地址为空，跳过 OTA 检查");
    } else {""",
"""    } else if (eeui_port_ui_suspended()) {
        /* 正在某个全屏应用里（开机菜单/游戏/设置/对讲/天气）：此刻升级会在
           下载完成后重启，把用户从当前画面踢回 AI 聊天界面。跳过本轮，
           退出应用回到主界面时由 launcher 重新触发。 */
        ESP_LOGW(TAG, "全屏应用占用中，跳过本次 OTA 检查（退出后重新检查）");
    } else if (s_server_http_base[0] == '\\0') {
        ESP_LOGW(TAG, "服务器 HTTP 地址为空，跳过 OTA 检查");
    } else {""", "OTA 守卫")

patch("launcher.c",
"""    if (choice == LAUNCHER_CHOICE_AI) {
        keys_set_game_mode(false);
        eeui_port_set_ui_suspended(false);
    }""",
"""    if (choice == LAUNCHER_CHOICE_AI) {
        keys_set_game_mode(false);
        eeui_port_set_ui_suspended(false);
        /* 全屏应用期间跳过的 OTA 检查在这里补做（任务内部自带延时，非阻塞） */
        websocket_trigger_ota_check();
    }""", "菜单选AI后补检查")

patch("launcher.c",
"""        keys_set_game_mode(false);
        eeui_port_set_ui_suspended(false);
        /* 选「AI 聊天」：补一次待机渲染（开机期间 AI 界面被挂起，""",
"""        keys_set_game_mode(false);
        eeui_port_set_ui_suspended(false);
        websocket_trigger_ota_check();   /* 补做全屏应用期间跳过的 OTA 检查 */
        /* 选「AI 聊天」：补一次待机渲染（开机期间 AI 界面被挂起，""", "兜底路径补检查")

print("OK: %d 处" % n)
