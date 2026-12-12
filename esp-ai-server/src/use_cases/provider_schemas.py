"""内置 provider 的配置字段声明（schema）。

用途有两个：

1. **前端渲染兜底**：插件的 manifest 若没有声明 ``config_schema``
   （旧插件/系统内置插件漏写），设置页仍能按这里的声明把字段渲染出来，
   不会出现"引擎有了、但一个字都填不了"。
2. **字段语义的唯一定义处**：插件作者想加字段就在 manifest 里声明，
   字段 key 与这里保持同一套命名，后端（ASR/TTS 插件读 config[key]）不用改。

字段格式（插件 manifest 的 ``config_schema`` 用同一套）::

    {
      "key": "api_key",          # 配置键名，前端写入 config 块时用它
      "label": "API Key",        # 显示名
      "type": "password",        # text|password|number|toggle|select|textarea
      "placeholder": "...",      # 输入提示
      "help": "...",             # 字段下方的说明
      "secret": true,            # 敏感字段：回显打码、不在日志里出现
      "required": true,          # 必填
      "default": "",             # 设备未配置时的默认值
      "options": [{"label": "…", "value": "…"}],   # type=select 时使用
      "min": 0, "max": 100, "step": 1,             # type=number 时使用
      "group": "超时与连接池",    # 可选分组，前端折叠展示
    }
"""
from __future__ import annotations

from typing import Any


def _field(key: str, label: str, type_: str = "text", **kw: Any) -> dict:
    f = {"key": key, "label": label, "type": type_}
    f.update({k: v for k, v in kw.items() if v is not None})
    return f


_ASR_POOL_GROUP = "超时与连接池"
_TTS_POOL_GROUP = "超时与连接池"

_ASR_VOLCENGINE = [
    _field("api_key", "API Key", "password", secret=True, required=True,
           placeholder="火山引擎语音识别 API Key",
           help="控制台「语音技术 → 语音识别大模型」里创建的应用 API Key"),
    _field("resource_id", "资源 ID", "text",
           placeholder="volc.bigasr.sauc.duration",
           help="留空使用服务端默认；按时长/并发计费的资源 ID 不同"),
    _field("no_speech_timeout", "无人说话超时（秒）", "number", min=1, max=120,
           placeholder="5（留空用全局默认）", group=_ASR_POOL_GROUP,
           help="ASR 启动后无识别结果时退出"),
    _field("silence_timeout", "说话后静默超时（秒）", "number", min=1, max=30,
           placeholder="2（留空用全局默认）", group=_ASR_POOL_GROUP,
           help="用户说完话后静默多久进入 LLM"),
    _field("max_concurrency", "最大并发数", "number", min=1, max=500,
           placeholder="100（留空用全局默认）", group=_ASR_POOL_GROUP),
    _field("enable_pool", "启用连接池", "toggle", default=True, group=_ASR_POOL_GROUP,
           help="复用 ASR WebSocket 连接，降低首字延迟"),
    _field("pool_max_size", "池最大连接数", "number", min=1, max=500,
           placeholder="100", group=_ASR_POOL_GROUP),
    _field("pool_min_size", "池最小连接数", "number", min=0, max=100,
           placeholder="2", group=_ASR_POOL_GROUP),
    _field("pool_heartbeat_interval", "心跳间隔（秒）", "number", min=5, max=300,
           placeholder="30", group=_ASR_POOL_GROUP),
    _field("pool_idle_timeout", "空闲超时（秒）", "number", min=10, max=3600,
           placeholder="300", group=_ASR_POOL_GROUP),
    _field("pool_connection_timeout", "连接超时（秒）", "number", min=1, max=60,
           placeholder="15", group=_ASR_POOL_GROUP),
]

_ASR_TENCENT = [
    _field("app_id", "App ID", "text", required=True, placeholder="腾讯云 App ID"),
    _field("secret_id", "Secret ID", "text", required=True, placeholder="腾讯云 Secret ID"),
    _field("secret_key", "Secret Key", "password", secret=True, required=True,
           placeholder="腾讯云 Secret Key"),
]

_TTS_VOLCENGINE = [
    _field("api_key", "API Key", "password", secret=True, required=True,
           placeholder="火山引擎语音合成 API Key"),
    _field("resource_id", "模型", "select", default="seed-tts-2.0",
           options=[
               {"label": "Seed TTS 1.0", "value": "seed-tts-1.0"},
               {"label": "Seed TTS 2.0", "value": "seed-tts-2.0"},
               {"label": "Seed TTS 3.0", "value": "seed-tts-3.0"},
               {"label": "声音复刻", "value": "seed-icl-2.0"},
           ],
           help="3.0 走 HTTP 流式接口，音色不能与 1.0/2.0 混用"),
    _field("voice_type", "音色", "text", placeholder="zh_female_vv_uranus_bigtts"),
    _field("speed_ratio", "语速", "number", min=0.2, max=3, step=0.05, default=1.0),
    _field("volume_ratio", "音量", "number", min=0.1, max=3, step=0.05, default=1.0),
    _field("pitch_ratio", "音调", "number", min=0.1, max=3, step=0.05, default=1.0),
    _field("explicit_dialect", "方言", "select", default="",
           options=[
               {"label": "不指定", "value": ""},
               {"label": "北京话", "value": "beijing"},
               {"label": "东北话", "value": "dongbei"},
               {"label": "河南话", "value": "henan"},
               {"label": "陕西话", "value": "shaanxi"},
               {"label": "上海话", "value": "shanghai"},
               {"label": "四川话", "value": "sichuan"},
               {"label": "天津话", "value": "tianjin"},
               {"label": "粤语", "value": "yue"},
           ]),
    _field("enable_pool", "启用连接池", "toggle", default=True, group=_TTS_POOL_GROUP),
    _field("pool_max_size", "池最大连接数", "number", min=1, max=500,
           placeholder="100", group=_TTS_POOL_GROUP),
    _field("pool_min_size", "池最小连接数", "number", min=0, max=100,
           placeholder="2", group=_TTS_POOL_GROUP),
    _field("pool_heartbeat_interval", "心跳间隔（秒）", "number", min=5, max=300,
           placeholder="30", group=_TTS_POOL_GROUP),
    _field("pool_idle_timeout", "空闲超时（秒）", "number", min=10, max=3600,
           placeholder="300", group=_TTS_POOL_GROUP),
    _field("pool_connection_timeout", "连接超时（秒）", "number", min=1, max=60,
           placeholder="15", group=_TTS_POOL_GROUP),
]

_LLM_OPENAI = [
    _field("api_key", "API Key", "password", secret=True, required=True,
           placeholder="sk-..."),
    _field("base_url", "接口地址", "text",
           placeholder="https://api.deepseek.com/v1",
           help="兼容 OpenAI 协议的服务地址"),
    _field("model", "模型", "text", placeholder="deepseek-v4-flash"),
]

# {服务类型: {provider: 字段声明}}
BUILTIN_SCHEMAS: dict[str, dict[str, list[dict]]] = {
    "asr": {
        "volcengine": _ASR_VOLCENGINE,
        "tencent": _ASR_TENCENT,
    },
    "tts": {
        "volcengine": _TTS_VOLCENGINE,
    },
    "llm": {
        "openai": _LLM_OPENAI,
    },
}

# 各服务类型合法的字段类型（插件声明时校验）
FIELD_TYPES = frozenset({"text", "password", "number", "toggle", "select", "textarea"})


def get_builtin_schema(kind: str, provider: str) -> list[dict]:
    """取内置 schema；没有该 provider 时返回空列表。"""
    return list(BUILTIN_SCHEMAS.get(kind, {}).get(provider) or [])


def schema_keys(schema: list[dict] | None) -> set[str]:
    """列出 schema 里声明的字段 key（保存时做白名单校验用）。"""
    return {str(f.get("key")) for f in (schema or []) if f.get("key")}
