"""设备能力目录（控制台「能力」页 + Lua device 模块共用同一套划分）

【单一真相源】真正的指令清单在固件注册表里（commands/command_registry.c）。
设备连上后会发一条 ``{"type":"device_commands","data":[...]}`` 把清单
（id + 等级 + 占用资源 + 描述）报上来，服务端以它为准。

本文件里的 ``DEVICE_COMMANDS`` 只在两种情况生效：
  1. 设备还没连上（控制台先看兜底目录）
  2. 老固件不上报清单（向后兼容）

所以新增一条设备指令只需要改固件一处：注册时标上等级/资源，
服务端自己就会跟上，不再出现「两边清单对不上」的漂移。

等级语义与固件完全一致：

  0 只读  永不可逆（查询/读取/纯显示）
  1 常规  可逆变更（默认等级）
  2 可信  不可逆或影响可用性

params_example 只用于控制台「试运行」预填，不是校验规则 —— 真正的参数校验
在设备端 handler 里，格式错只会回空 ack，不会崩。设备上报的条目不带示例，
这里按 id 补（缺了也不影响可用，页面只是不预填）。

两个给控制台的提示位：
  expects_reply  该指令设备会回 device_state_result（亮度/音量/电量/IP/SD 操作）。
                 为 False 的是「只执行动作、不回报」的指令，页面别报「设备没反应」。
  internal       会话/播放过程中由服务端自动下发（识别回显、TTS 字级时间戳、
                 音乐流、config_updated 等）。手动点不会有可观察效果，
                 控制台应显示成不可试运行，避免误判成「指令坏了」。
"""
from __future__ import annotations

import json
from typing import Any

LEVEL_READONLY = 0
LEVEL_STANDARD = 1
LEVEL_TRUSTED = 2

LEVEL_LABELS = {LEVEL_READONLY: "只读", LEVEL_STANDARD: "常规", LEVEL_TRUSTED: "可信"}

# 参数形态，与固件 cmd_data_kind_t 的对外值一一对应
# （main/commands/command_registry.h，存储值是这里 +1，导出时会减回来）
NONE = 0    # 无参数：payload 不带 data 键
NUMBER = 1  # 单个数值：data 是 "60" 这样的裸字符串（handler atoi/atof）
STRING = 2  # 单个字符串：data 是裸字符串（路径 / 模式 / 表情名）
JSON = 3    # 结构化：data 是整串 JSON 文本（handler 自己 cJSON_Parse）

PARAM_LABELS = {NONE: "none", NUMBER: "number", STRING: "string", JSON: "json"}

RESOURCE_LABELS = {
    "display": "屏幕", "audio": "音频", "storage": "存储",
    "mic": "麦克风", "gpio": "GPIO", "net": "网络",
}


# 设备端会回 device_state_result 的指令（见固件 commands/*.c 里的 reply_state / 手写回执）
REPLY_COMMANDS = {
    "status_led", "get_brightness", "get_volume", "get_battery", "get_ip",
    "sd_list", "sd_read", "sd_write", "sd_download", "sd_delete",
}


def _c(cmd_id, level, resource, desc, params="", internal=False, param=NONE):
    return {
        "id": cmd_id,
        "level": level,
        "level_label": LEVEL_LABELS[level],
        "resource": resource,
        "resource_label": RESOURCE_LABELS.get(resource or "", ""),
        "desc": desc,
        "params_example": params,
        # param = 参数形态（与固件 cmd_data_kind_t 对外值一致）。
        # 这是 to_device_data() 唯一的依据：有它就不用猜，形态不符直接报错。
        "param": param,
        "internal": internal,
        "expects_reply": cmd_id in REPLY_COMMANDS,
    }


DEVICE_COMMANDS: list[dict[str, Any]] = [
    # 显示
    _c("set_brightness", LEVEL_STANDARD, "display", "设置屏幕亮度", '{"brightness": 60}', param=NUMBER),
    _c("get_brightness", LEVEL_READONLY, None, "读取屏幕亮度"),
    _c("screen_off", LEVEL_STANDARD, "display", "关闭背光"),
    _c("screen_on", LEVEL_STANDARD, "display", "点亮背光"),
    _c("status_led", LEVEL_STANDARD, "display", "状态灯开关", '{"state": "on"}', param=STRING),
    _c("show_card", LEVEL_STANDARD, "display", "渲染卡片（20 秒后自动消失，ttl:0 常驻）",
       '{"card": {"w": 200, "h": 90}, "items": [{"t": "label", "text": "Hi", '
       '"align": "center", "y": 30, "color": "FFFFFF", "font": "puhui"}]}', param=JSON),
    _c("set_emotion", LEVEL_STANDARD, "display", "切换表情（立即生效）", '{"emotion": "快乐"}', param=STRING),
    _c("refresh_emo", LEVEL_TRUSTED, "display", "重新下载表情包（不改当前表情）"),
    _c("set_rotation", LEVEL_TRUSTED, "display", "设置屏幕旋转 0/90/180/270", '{"rotate": 180}', param=NUMBER),
    _c("refresh_launcher", LEVEL_TRUSTED, "display", "重建桌面图标"),
    _c("clear_screen", LEVEL_READONLY, "display", "清空字幕"),
    # 音量 / 音频
    _c("set_volume", LEVEL_STANDARD, None, "设置音量（0-100）", '{"volume": 60}', param=NUMBER),
    _c("add_volume", LEVEL_STANDARD, None, "音量调大", '{"volume": 10}', param=NUMBER),
    _c("subtract_volume", LEVEL_STANDARD, None, "音量调小", '{"volume": 10}', param=NUMBER),
    _c("get_volume", LEVEL_READONLY, None, "读取音量"),
    _c("play_music", LEVEL_TRUSTED, "audio", "播放音乐", '{"url": ""}', param=STRING),
    _c("stop_music", LEVEL_STANDARD, None, "停止音乐"),
    _c("music_meta", LEVEL_READONLY, None, "音乐元信息", internal=True, param=JSON),
    _c("lyric_line", LEVEL_READONLY, None, "推送歌词行", internal=True, param=JSON),
    _c("music_end", LEVEL_STANDARD, None, "音乐播放结束", internal=True),
    # 存储
    _c("sd_list", LEVEL_READONLY, None, "列出目录", '{"path": "/"}', param=STRING),
    _c("sd_read", LEVEL_READONLY, None, "读文件", '{"path": "/sdcard/demo.txt"}', param=STRING),
    _c("sd_write", LEVEL_TRUSTED, "storage", "写文件", '{"path": "/sdcard/demo.txt", "content": "hi"}', param=JSON),
    _c("sd_download", LEVEL_TRUSTED, "storage", "下载文件到 SD", '{"url": "", "path": "/sdcard/x.bin"}', param=JSON),
    _c("sd_delete", LEVEL_TRUSTED, "storage", "删除文件（不可逆）", '{"path": "/sdcard/demo.txt"}', param=STRING),
    # 系统
    _c("get_battery", LEVEL_READONLY, None, "读取电量"),
    _c("get_ip", LEVEL_READONLY, None, "读取 IP"),
    _c("restart", LEVEL_TRUSTED, None, "重启设备"),
    _c("factory_reset", LEVEL_TRUSTED, None, "恢复出厂（不可逆）"),
    _c("ota_update", LEVEL_TRUSTED, None, "固件升级", '{"url": ""}', param=STRING),
    _c("update_config", LEVEL_TRUSTED, None, "改写设备配置", '{"key": "", "value": ""}', param=JSON),
    _c("config_updated", LEVEL_TRUSTED, None, "配置已变更（触发重连）", internal=True),
    _c("bt_speaker_connect", LEVEL_TRUSTED, "audio", "连接蓝牙音箱", param=STRING),
    _c("bt_speaker_disconnect", LEVEL_STANDARD, None, "断开蓝牙音箱"),
    # 脚本 / 游戏
    _c("execute_lua", LEVEL_TRUSTED, None, "执行 Lua 片段", '{"code": "print(1)"}', param=STRING),
    _c("execute_lua_file", LEVEL_TRUSTED, None, "执行 Lua 文件", '{"path": "/sdcard/apps/x.lua"}', param=STRING),
    _c("stop_lua", LEVEL_STANDARD, None, "停止 Lua 脚本"),
    _c("game_mode", LEVEL_TRUSTED, "display", "进入/退出游戏模式", '{"action": "exit"}', param=STRING),
    # 固件注册表里有、之前兜底漏掉的两条（安装/卸载应用，data 为裸 app id）
    _c("install_app", LEVEL_STANDARD, "storage", "安装应用到设备", '{"id": "snake"}', param=STRING),
    _c("uninstall_app", LEVEL_STANDARD, "storage", "从设备卸载应用", '{"id": "snake"}', param=STRING),
    _c("lua_ai_response", LEVEL_STANDARD, None, "回填 AI 请求结果", internal=True, param=JSON),
    _c("lua_dev_level", LEVEL_TRUSTED, None, "给 Lua 脚本授权能力等级 0/1/2", '{"level": 2}', param=NUMBER),
    # 回调 / 字幕
    _c("on_iat_cb", LEVEL_READONLY, None, "显示识别结果", '{"text": ""}', internal=True, param=STRING),
    _c("on_llm_cb", LEVEL_READONLY, None, "显示回复文本", '{"text": ""}', internal=True, param=STRING),
    _c("tts_duration", LEVEL_READONLY, None, "TTS 时长同步", internal=True, param=NUMBER),
    _c("tts_subtitle", LEVEL_READONLY, None, "TTS 字级时间戳", internal=True, param=JSON),
    _c("on_tool_status", LEVEL_READONLY, None, "工具状态提示", '{"message": ""}', internal=True, param=STRING),
    _c("music_gen_ing", LEVEL_READONLY, None, "音乐生成中", internal=True, param=JSON),
    # 绑定 / 微信
    _c("show_bind_code", LEVEL_STANDARD, "display", "显示绑定码"),
    _c("show_wx_qrcode", LEVEL_STANDARD, "display", "显示微信二维码"),
    _c("show_wx_bind_qr", LEVEL_STANDARD, "display", "显示微信绑定码"),
    _c("wechat_msg", LEVEL_STANDARD, "display", "显示微信消息", param=STRING),
    _c("wechat_bind_success", LEVEL_STANDARD, "display", "微信绑定成功提示"),
    _c("intercom_iat_result", LEVEL_STANDARD, "mic", "对讲识别结果", internal=True, param=STRING),
    # 常驻脚本（固件 daemon_* 指令）
    _c("daemon_start", LEVEL_TRUSTED, None, "把脚本转为常驻执行",
       '{"name": "demo", "path": "/sdcard/apps/demo.lua"}', param=STRING),
    _c("daemon_stop", LEVEL_STANDARD, None, "停止常驻脚本", '{"name": "demo"}', param=STRING),
    _c("daemon_list", LEVEL_READONLY, None, "列出常驻脚本"),
]

DEVICE_COMMAND_IDS = {c["id"] for c in DEVICE_COMMANDS}

# 只用于展示的补充信息（不是真相）：设备上报的清单只带 id/等级/资源/描述，
# 参数示例、是否内部指令这些服务端侧的知识从内置兜底表派生。
_PARAM_HINTS = {c["id"]: c.get("params_example", "") for c in DEVICE_COMMANDS if c.get("params_example")}
_INTERNAL_IDS = {c["id"] for c in DEVICE_COMMANDS if c.get("internal")}
# 设备上报没带 param 时（老固件）退回这里的声明
_PARAM_HINTS_KIND = {c["id"]: c.get("param", NONE) for c in DEVICE_COMMANDS}


# ══════════════════════════════════════════════════════════════
# 设备上报清单 → 目录条目
# ══════════════════════════════════════════════════════════════

def commands_from_report(report: list) -> list[dict[str, Any]]:
    """把设备握手上报的精简清单转成控制台/工具用的目录条目。

    设备上报格式（固件 command_registry_export_json）：
        [{"id":"set_volume","lv":1,"param":1,"desc":"设置音量"}, ...]
    未知/格式不完整的条目直接跳过，不让一条脏数据把整页弄挂。

    param 缺省（老固件不上报）时退回兜底表的声明，兜底表也没有就按 NONE：
    NONE 会让 to_device_data 拒绝任何参数，比默默猜错安全。
    """
    out: list[dict[str, Any]] = []
    seen: set[str] = set()
    for item in report or []:
        if not isinstance(item, dict):
            continue
        cid = str(item.get("id") or "").strip()
        if not cid or cid in seen:
            continue
        try:
            level = int(item.get("lv", LEVEL_STANDARD))
        except (TypeError, ValueError):
            level = LEVEL_STANDARD
        level = min(max(level, LEVEL_READONLY), LEVEL_TRUSTED)
        res = item.get("res") or None
        if res is not None and not isinstance(res, str):
            res = None
        desc = str(item.get("desc") or "").strip()
        # 参数形态：设备优先，其次兜底表，最后 NONE
        param: int | None = None
        raw_param = item.get("param")
        if raw_param is not None:
            try:
                p = int(raw_param)
                if NONE <= p <= JSON:
                    param = p
            except (TypeError, ValueError):
                param = None
        if param is None:
            param = _PARAM_HINTS_KIND.get(cid, NONE)
        seen.add(cid)
        out.append({
            "id": cid,
            "level": level,
            "level_label": LEVEL_LABELS[level],
            "resource": res,
            "resource_label": RESOURCE_LABELS.get(res or "", ""),
            "desc": desc or cid,
            "params_example": _PARAM_HINTS.get(cid, ""),
            "param": param,
            "internal": cid in _INTERNAL_IDS,
            "expects_reply": cid in REPLY_COMMANDS,
        })
    return out


def resolve_commands(report: list | None = None) -> list[dict[str, Any]]:
    """取当前生效的指令目录。

    优先用设备上报的清单（固件注册表 = 真相），没有则回退内置兜底：
    设备未连上、或老固件不上报时都能给出可用目录。
    """
    if report:
        cmds = commands_from_report(report)
        if cmds:
            return cmds
    return DEVICE_COMMANDS


def resolve_command_ids(report: list | None = None) -> set[str]:
    """当前生效的指令 id 集合（用于合法性校验）。"""
    return {c["id"] for c in resolve_commands(report)}

GROUP_HINTS = {
    LEVEL_READONLY: "只看不动，任何时候都安全",
    LEVEL_STANDARD: "可逆的日常操作，默认等级即可使用",
    LEVEL_TRUSTED: "不可逆或影响可用性，需要设备端把等级调到 2",
}


def as_groups(commands: list[dict[str, Any]] | None = None) -> list[dict[str, Any]]:
    """按等级分组，控制台直接渲染。传 commands 时用设备上报的清单。"""
    cmds = commands if commands is not None else DEVICE_COMMANDS
    return [
        {
            "level": lv,
            "label": LEVEL_LABELS[lv],
            "hint": GROUP_HINTS[lv],
            "items": [c for c in cmds if c["level"] == lv],
        }
        for lv in (LEVEL_READONLY, LEVEL_STANDARD, LEVEL_TRUSTED)
    ]

# ══════════════════════════════════════════════════════════════
# 参数形态适配：把「人类/LLM 友好的参数」转成固件协议要的 data
# ══════════════════════════════════════════════════════════════

class DeviceDataError(ValueError):
    """参数形态与指令声明不符 —— 宁可整条指令失败，也不把错数据送进设备。"""


# 各指令「唯一参数键」的别名表：脚本/LLM 写 {"path": ...} 还是 {"file": ...} 都认，
# 但只用来**取那个值**，不改变形态判断（形态由 param 决定，不靠键名猜）。
_MAIN_KEYS = ("path", "file", "dir", "src", "dst", "value", "val", "text", "code",
              "content", "url", "name", "id", "state", "action", "emotion", "mode",
              "level", "speed", "volume", "brightness", "rotate", "message")


def _as_number(v: Any, cid: str) -> str:
    if isinstance(v, bool):
        raise DeviceDataError(f"{cid} 需要数值参数，收到布尔值 {v!r}")
    if isinstance(v, (int, float)):
        # 整数值不带 .0：60.0 → "60"
        return str(int(v)) if float(v).is_integer() else str(v)
    if isinstance(v, str):
        s = v.strip()
        try:
            f = float(s)
        except ValueError as e:
            raise DeviceDataError(f"{cid} 需要数值参数，收到 {v!r}") from e
        return str(int(f)) if f.is_integer() else str(f)
    raise DeviceDataError(f"{cid} 需要数值参数，收到 {type(v).__name__}")


def _unwrap_scalar(data: Any, want: int | None = None) -> Any:
    """把 {"volume": 60} / [60] / 60 / "60" 统一成标量 60。

    多键字典（{"brightness": 60, "fade": true}）按两步取值，全程不做
    「看着像数字就当数字」的猜测：
      1. 键名命中主键表（volume/brightness/path…）→ 取那个值
      2. 否则按 want 指定的形态挑**唯一**符合类型的值，挑不出来就原样返回，
         让调用方按形态报错。

    这样 {"brightness": 60, "fade": true} 在 NUMBER 指令下取到 60（第二个键是
    附加选项），而 {"a": "x", "b": "y"} 在 NUMBER 指令下会报错，不会被蒙对。
    """
    if isinstance(data, dict):
        if len(data) == 1:
            return next(iter(data.values()))
        for key in _MAIN_KEYS:
            if key in data:
                return data[key]
        if want is not None:
            def match(v: Any) -> bool:
                if isinstance(v, bool):
                    return False
                if want == NUMBER:
                    return isinstance(v, (int, float))
                if want == STRING:
                    return isinstance(v, str)
                return False
            hits = [v for v in data.values() if match(v)]
            if len(hits) == 1:
                return hits[0]
        return data
    if isinstance(data, (list, tuple)) and len(data) == 1:
        return data[0]
    return data


def to_device_data(data: Any, cmd_id: str = "", param: int | None = None) -> str | None:
    """把参数对象转成设备端协议要求的 data 形态。

    依据是**指令注册表声明的 param**，不是「参数有几个键」的启发式：

      NONE    无线参数/给了也没有意义 → 返回 None（payload 不带 data 键）
      NUMBER  单个数值 → "60"（固件 atoi/atof 直接吃）
      STRING  单个字符串 → "/sdcard"、"on"、"90"
      JSON    结构化 → 整串 JSON 文本（固件 cJSON_Parse）

    【为什么不再猜】旧实现靠「单键裸值、多键 JSON」推断形态，两处事故：
      - {"path": "/"} 被整串当路径 → 设备回 sd_list=error:Invalid argument
      - {"brightness": 60} 被整串当数字 → atoi 得 0 写进 NVS，屏幕黑屏且重启也不亮；
        更隐蔽的是 {"volume": 60, "fade": true} 双键 → 整串 JSON → 音量跑满 100。
      形态是**指令的固有属性**，只有注册表知道；猜出来的东西迟早会错，而且错了
      是静默的（错误数据被当成合法参数执行）。现在形态声明不符就抛 DeviceDataError，
      宁可这条指令失败也不让设备执行错误动作。

    param 为 None / 未知指令时返回 None（不给参数），调用方若确实要带参数
    必须先把它声明出来——和固件「未标注 data_kind = NONE」的归一化一致。

    cmd_id 只用于错误信息，方便定位是哪条指令的参数写错了。
    """
    if param is None or param == NONE:
        # NONE 类指令：无参数。若调用方硬塞了参数，不报错也不传——很多内部
        # 指令（music_end / config_updated）会顺手带个上下文，丢了无影响。
        return None

    cid = cmd_id or "<unknown>"

    if param == JSON:
        if data is None:
            return None
        if isinstance(data, str):
            s = data.strip()
            # 已经是 JSON 文本就原样透传（调用方自己 json.dumps 过了）
            if s[:1] in ("{", "[") or s[:1] in ("\"",) or s in ("true", "false", "null"):
                return data
            try:
                json.loads(s)
                return data
            except Exception:
                # 纯字符串交给了 JSON 类指令 → 报错而不是替它包一层
                raise DeviceDataError(f"{cid} 需要 JSON 参数，收到字符串 {data!r}")
        return json.dumps(data, ensure_ascii=False)

    if param == NUMBER:
        if data is None:
            return None
        return _as_number(_unwrap_scalar(data, NUMBER), cid)

    if param == STRING:
        if data is None:
            return None
        v = _unwrap_scalar(data, STRING)
        if isinstance(v, str):
            return v
        if isinstance(v, bool):
            return "true" if v else "false"
        if isinstance(v, (int, float)):
            return _as_number(v, cid)
        # dict/list 交给 STRING 类指令只会把设备搞糊涂（当路径用必失败）
        raise DeviceDataError(f"{cid} 需要单值参数，收到 {type(v).__name__}")

    raise DeviceDataError(f"{cid} 的 param 声明非法: {param!r}")


def resolve_param(commands: list[dict[str, Any]] | None, cmd_id: str) -> int | None:
    """从当前生效的目录里查某条指令的参数形态；查不到返回 None。"""
    for c in commands or DEVICE_COMMANDS:
        if c.get("id") == cmd_id:
            p = c.get("param")
            return p if isinstance(p, int) else None
    return None


def agent_safe_commands(commands: list[dict[str, Any]] | None = None) -> dict[str, dict[str, Any]]:
    """Agent 可以自主调用的指令子集：排除内部自动下发与可信（危险）指令。

    内部指令（tts_subtitle/on_iat_cb…）由会话流程自己发，手动调用没有任何效果；
    可信指令（restart/ota_update/sd_delete…）不可逆，不能交给 Agent 自由触发。

    传 commands 时按设备上报的真实清单过滤（这样固件新增的指令不用在服务端登记
    也能被 Agent 用上）；不传则用内置兜底清单。
    """
    cmds = commands if commands is not None else DEVICE_COMMANDS
    return {
        c["id"]: c
        for c in cmds
        if not c.get("internal") and c["level"] <= LEVEL_STANDARD
    }
