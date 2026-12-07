"""
WeChat Binding Manager — 微信绑定关系管理

管理微信用户与 ESP-AI 设备之间的绑定关系，以及通过 WebSocket
向设备发送指令。数据统一存储在 wechat_bot_data.json 中。
"""

from __future__ import annotations

import json
import logging
import secrets
import time
from dataclasses import dataclass
from typing import Optional

from src.use_cases.wechat_bot import _load_wechat_data, _save_wechat_data

logger = logging.getLogger(__name__)


@dataclass
class WeChatBinding:
    """微信用户与设备的绑定关系"""
    wechat_chat_id: str          # 微信聊天 ID（个人或群）
    wechat_user_id: str          # 微信用户 ID
    device_key: str              # ESP-AI 设备标识
    device_mac: str = ""         # 设备 MAC 地址
    bound_at: float = 0.0        # 绑定时间戳
    wechat_group_id: str = ""    # 群聊 ID（如果是群聊绑定）
    alias: str = ""              # 设备别名


class WeChatBindingManager:
    """微信绑定关系管理器（JSON 持久化）"""

    def __init__(self):
        self._bindings: dict[str, WeChatBinding] = {}  # device_key → WeChatBinding
        self._by_wechat: dict[str, str] = {}            # wechat_chat_id → device_key
        self._by_group: dict[str, str] = {}             # wechat_group_id → device_key
        self._load()

    # ── 持久化 ──────────────────────────────

    def _load(self) -> None:
        """从统一数据文件加载绑定关系。"""
        if self._bindings:
            return
        try:
            data = _load_wechat_data()
            for item in data.get("bindings", []):
                binding = WeChatBinding(**item)
                self._bindings[binding.device_key] = binding
                self._by_wechat[binding.wechat_chat_id] = binding.device_key
                if binding.wechat_group_id:
                    self._by_group[binding.wechat_group_id] = binding.device_key
        except Exception as e:
            logger.warning(f"[WeChatBind] 加载失败: {e}")

    def _save(self) -> None:
        """保存绑定关系到统一数据文件。"""
        try:
            data = _load_wechat_data()
            data["bindings"] = [
                {
                    "wechat_chat_id": b.wechat_chat_id,
                    "wechat_user_id": b.wechat_user_id,
                    "device_key": b.device_key,
                    "device_mac": b.device_mac,
                    "bound_at": b.bound_at,
                    "wechat_group_id": b.wechat_group_id,
                    "alias": b.alias,
                }
                for b in self._bindings.values()
            ]
            _save_wechat_data(data)
        except Exception as e:
            logger.warning(f"[WeChatBind] 保存失败: {e}")

    # ── 绑定操作 ─────────────────────────────

    def bind(self, wechat_chat_id: str, wechat_user_id: str, device_key: str,
             device_mac: str = "", wechat_group_id: str = "", alias: str = "") -> WeChatBinding:
        """绑定微信用户到设备"""
        binding = WeChatBinding(
            wechat_chat_id=wechat_chat_id,
            wechat_user_id=wechat_user_id,
            device_key=device_key,
            device_mac=device_mac,
            bound_at=time.time(),
            wechat_group_id=wechat_group_id,
            alias=alias or device_mac or device_key,
        )
        # 移除旧绑定
        old_key = self._by_wechat.get(wechat_chat_id)
        if old_key:
            self._bindings.pop(old_key, None)
        old_by_key = self._bindings.get(device_key)
        if old_by_key:
            self._by_wechat.pop(old_by_key.wechat_chat_id, None)

        self._bindings[device_key] = binding
        self._by_wechat[wechat_chat_id] = device_key
        if wechat_group_id:
            self._by_group[wechat_group_id] = device_key
        self._save()
        logger.info(f"[WeChatBind] 绑定成功: wechat={wechat_chat_id[:16]} → device={device_key[:16]}")
        return binding

    def unbind(self, device_key: str) -> bool:
        """解绑设备"""
        binding = self._bindings.pop(device_key, None)
        if binding:
            self._by_wechat.pop(binding.wechat_chat_id, None)
            if binding.wechat_group_id:
                self._by_group.pop(binding.wechat_group_id, None)
            self._save()
            logger.info(f"[WeChatBind] 解绑成功: device={device_key[:16]}")
            return True
        return False

    def unbind_by_wechat(self, wechat_chat_id: str) -> bool:
        """通过微信 chat_id 解绑"""
        device_key = self._by_wechat.pop(wechat_chat_id, None)
        if device_key:
            self._bindings.pop(device_key, None)
            self._save()
            logger.info(f"[WeChatBind] 解绑成功: wechat={wechat_chat_id[:16]}")
            return True
        return False

    # ── 查询 ────────────────────────────────

    def get_by_device_key(self, device_key: str) -> Optional[WeChatBinding]:
        """通过设备 key 获取绑定"""
        self._load()
        return self._bindings.get(device_key)

    def find_binding(self, device_id: str) -> Optional[WeChatBinding]:
        """统一查找绑定：同时匹配 device_key、MAC 地址、registry key"""
        self._load()
        binding = self._bindings.get(device_id)
        if binding:
            return binding
        for b in self._bindings.values():
            if b.device_mac == device_id:
                return b
        # 通过 registry 的 mac 索引再试一次
        try:
            from src.infrastructure.web import get_device_registry
            registry = get_device_registry()
            if registry:
                entry = registry.resolve(device_id)
                if entry:
                    mac = entry.get("mac", "") or entry.get("device_id", "")
                    if mac and mac != device_id:
                        binding = self._bindings.get(mac)
                        if binding:
                            return binding
                        for b in self._bindings.values():
                            if b.device_mac == mac:
                                return b
        except Exception as e:
            logger.debug(f"[WeChatBind] registry 查找设备异常: {e}")
        return None

    def get_by_wechat(self, wechat_chat_id: str) -> Optional[WeChatBinding]:
        """通过微信 chat_id 获取绑定（先查私聊，再查群聊）"""
        self._load()
        device_key = self._by_wechat.get(wechat_chat_id) or self._by_group.get(wechat_chat_id)
        if device_key:
            return self._bindings.get(device_key)
        return None

    def get_all_bindings(self) -> list[WeChatBinding]:
        """获取所有绑定关系"""
        return list(self._bindings.values())

    def is_bound(self, device_key: str) -> bool:
        """检查设备是否已绑定微信"""
        return device_key in self._bindings

    # ── 发送指令给设备 ──────────────────────

    async def send_instruct_to_device(self, device_key: str, command_id: str, data: str = "") -> bool:
        """通过 WebSocket 向设备发送 instruct 指令"""
        from src.infrastructure.web import get_device_registry

        registry = get_device_registry()
        if not registry:
            logger.warning("[WeChatBind] 设备注册表不可用")
            return False

        # 用 find_binding 统一查找（兼容 key 和 MAC）
        binding = self.find_binding(device_key)
        if not binding:
            logger.warning(f"[WeChatBind] 设备未绑定: {device_key}")
            return False

        session = registry.resolve(binding.device_mac)

        if not session or not session.get('channel'):
            if registry:
                all_ids = registry.get_all_ids()
                logger.warning(f"[WeChatBind] 设备 {device_key[:16]} 不在线，"
                              f"注册表中有 {len(all_ids)} 个设备: {[k[:20] for k in all_ids[:5]]}")
            return False

        msg = {
            "type": "instruct",
            "command_id": command_id,
            "data": data,
        }
        channel = session.get('channel') or session.get('session')
        if not channel:
            logger.warning(f"[WeChatBind] 设备 {device_key[:16]} 无可用 channel")
            return False
        try:
            channel.send_queue.put_nowait({"kind": "json", "data": msg})
            logger.info(f"[WeChatBind] 已发送指令 {command_id} 到设备 {device_key[:16]}")
            return True
        except Exception as e:
            logger.error(f"[WeChatBind] 发送指令失败: {e}")
            return False

    async def send_text_to_device(self, device_key: str, text: str) -> bool:
        """发送文本消息到设备（显示在屏幕上）"""
        return await self.send_instruct_to_device(device_key, "show_text", text)

    async def send_wechat_message_to_device(self, device_key: str, wechat_chat_id: str,
                                            wechat_user_id: str, text: str) -> bool:
        """将微信消息转发给设备，并记录 WeChat reply 上下文"""
        payload = json.dumps({
            "chat_id": wechat_chat_id,
            "user_id": wechat_user_id,
            "text": text,
        }, ensure_ascii=False)
        ok = await self.send_instruct_to_device(device_key, "wechat_msg", payload)
        if ok:
            # 在设备 session 上记录 WeChat reply 上下文，方便 LLM 回复后回传
            self._set_wechat_context(device_key, wechat_chat_id)
        return ok

    def _set_wechat_context(self, device_key: str, chat_id: str) -> None:
        """在设备 session 上设置 WeChat reply 上下文"""
        try:
            from src.infrastructure.web import get_device_registry
            registry = get_device_registry()
            if registry:
                session = registry.resolve(device_key)
                if session:
                    session['wechat_reply_context'] = {
                        'chat_id': chat_id,
                        'timestamp': time.time(),
                    }
        except Exception as e:
            logger.debug(f"[WeChatBind] 设置 WeChat 上下文失败: {e}")


# 全局单例
_binding_manager: Optional[WeChatBindingManager] = None


def get_wechat_binding_manager() -> WeChatBindingManager:
    """获取全局微信绑定管理器单例"""
    global _binding_manager
    if _binding_manager is None:
        _binding_manager = WeChatBindingManager()
    return _binding_manager


# ── 配对码（微信绑定安全流程，内存态，重启即失效） ──────────

# {code: (device_key, 过期时间戳)}
_pairing_codes: dict[str, tuple[str, float]] = {}

PAIRING_CODE_TTL_SECONDS = 600  # 配对码默认有效期（10 分钟）


def create_pairing_code(device_key: str, ttl_seconds: int = PAIRING_CODE_TTL_SECONDS) -> str:
    """为设备生成 6 位随机配对码（secrets 生成，ttl 秒内有效，一次性使用）"""
    # 顺带清理已过期的配对码，避免内存无限增长
    now = time.time()
    for c in [c for c, (_, exp) in _pairing_codes.items() if exp <= now]:
        _pairing_codes.pop(c, None)

    code = f"{secrets.randbelow(1000000):06d}"
    _pairing_codes[code] = (device_key, now + ttl_seconds)
    logger.info(f"[WeChatBind] 生成配对码: device={device_key[:16]}, ttl={ttl_seconds}s")
    return code


def consume_pairing_code(code: str) -> Optional[str]:
    """校验并消费配对码：有效且未过期返回 device_key（一次性，用后即删），否则返回 None"""
    item = _pairing_codes.pop(str(code).strip(), None)
    if item is None:
        logger.info(f"[WeChatBind] 配对码无效: 未找到或不一致")
        return None
    device_key, expires = item
    if time.time() > expires:
        logger.info(f"[WeChatBind] 配对码已过期")
        return None
    logger.info(f"[WeChatBind] 配对码消费成功: device={device_key[:16]}")
    return device_key


# ── 设备端「微信绑定」设置项 ─────────────────────────────────
# 设备设置页新增「微信绑定」入口：设备发 wechat_bind_request，
# 服务端检查微信集成插件启用与 bot 登录态，正常则生成配对码并下发
# show_wx_bind_qr，设备屏幕本地渲染「绑定 XXXXXX」二维码，
# 用户微信扫码复制后发给机器人即完成绑定（复用配对码文本流程）。


def _send_instruct_raw(device_key: str, command_id: str, data: str) -> bool:
    """不依赖绑定关系，直接按 device_key 找在线设备发 instruct 指令。

    send_instruct_to_device 要求设备已绑定（find_binding），而设备绑定
    流程本身也需要下发指令，所以这里绕过绑定检查直连 channel。
    """
    from src.infrastructure.web import get_device_registry

    registry = get_device_registry()
    if not registry:
        logger.warning("[WeChatBind] 设备注册表不可用")
        return False
    session = None
    for key in (device_key,):
        try:
            session = registry.resolve(key)
        except Exception:
            session = None
        if session:
            break
    if not session:
        session = registry.get_by_mac(device_key) if hasattr(registry, "get_by_mac") else None
    channel = (session or {}).get("channel")
    if not channel:
        logger.warning(f"[WeChatBind] 设备 {device_key[:16]} 不在线，无法下发 {command_id}")
        return False
    try:
        channel.send_queue.put_nowait({
            "kind": "json",
            "data": {"type": "instruct", "command_id": command_id, "data": data},
        })
        return True
    except Exception as e:
        logger.error(f"[WeChatBind] 下发 {command_id} 失败: {e}")
        return False


async def handle_device_wechat_bind_request(device_key: str, tool_manager=None) -> None:
    """处理设备设置页发起的微信绑定请求（instruct: wechat_bind_request）。

    设备端可独立完成绑定，两种路径：
    - bot 已登录 → 配对码流程：生成 6 位配对码（10 分钟有效），下发
      show_wx_bind_qr {ok, mode:"pairing", code, text:"绑定 XXXXXX"}，
      设备本地渲染二维码，微信扫码复制发给机器人完成绑定。
    - bot 未登录 → 设备引导登录流程（esp-claw 同款）：服务端向 ilink 云
      申请登录二维码（get_bot_qrcode），返回的 qrcode_img_content 是一个
      纯文本 URL（非图片），直接下发 {ok, mode:"qr_login", text:<URL>}，
      设备用本地 qrcodegen 渲染；用户扫码确认后云端下发 bot_token，
      服务端自动激活并绑定扫码人到该设备（见 finish_device_wechat_bind）。
    - 插件未启用 → 提示错误。
    """
    ok = False
    mode = ""
    code = ""
    qr_text = ""
    reason = ""
    try:
        # 1) 插件启用检查：_enabled_plugins 为 None = 不限制（全部启用）
        enabled = True
        if tool_manager is not None:
            ep = getattr(tool_manager, "_enabled_plugins", None)
            if ep is not None and "wechat_bot" not in ep:
                enabled = False
        if not enabled:
            reason = "微信集成插件未开启，请在 Web 控制台启用后再试"
        else:
            from src.use_cases.sdk.infrastructure import get_wechat_bot
            bot = get_wechat_bot()
            if bot and getattr(getattr(bot, "state", None), "configured", False):
                # bot 已登录：配对码流程（原路径）
                code = create_pairing_code(device_key)
                mode = "pairing"
                qr_text = f"绑定 {code}"
                ok = True
            elif bot:
                # bot 未登录：设备引导扫码登录（设备端独立完成绑定）
                qr = await bot.qr_login_start(
                    account_id=f"device-bind", force=True,
                    bind_device_key=device_key)
                if qr.qr_data_url:
                    mode = "qr_login"
                    qr_text = qr.qr_data_url   # ilink 返回的确认 URL，纯文本
                    ok = True
                    logger.info(
                        f"[WeChatBind] 设备 {device_key[:16]} 引导登录二维码已下发"
                        f"（qrcode={qr.qrcode[:12]}...）")
                else:
                    reason = qr.message or "获取登录二维码失败，请稍后再试"
            else:
                reason = "微信集成插件未加载，请重启服务端后再试"
    except Exception as e:
        logger.warning(f"[WeChatBind] 设备绑定请求处理失败: {e}")
        reason = "服务端处理失败，请稍后再试"

    payload = json.dumps({
        "ok": ok,
        "mode": mode,
        "code": code,
        "text": qr_text,
        "msg": reason,
    }, ensure_ascii=False)

    sent = _send_instruct_raw(device_key, "show_wx_bind_qr", payload)
    logger.info(
        f"[WeChatBind] 设备 {device_key[:16]} 绑定请求: ok={ok}, mode={mode}, sent={sent}"
        + (f", reason={reason}" if not ok else ""))


async def finish_device_wechat_bind(device_key: str, ilink_user_id: str) -> None:
    """设备引导扫码登录的收尾：绑定扫码人 + 通知设备绑定成功。

    由 wechat_bot._qr_poll_loop 在 QR confirmed 且 token 激活成功后调用。
    """
    if not ilink_user_id:
        logger.warning("[WeChatBind] 设备绑定收尾：扫码人 user_id 为空，跳过绑定")
        return
    try:
        bind_mgr = get_wechat_binding_manager()
        if bind_mgr.get_by_wechat(ilink_user_id):
            logger.info(f"[WeChatBind] 扫码人已有绑定关系，更新到设备 {device_key[:16]}")
        bind_mgr.bind(ilink_user_id, ilink_user_id, device_key)
        logger.info(
            f"[WeChatBind] 设备引导登录绑定完成: user={ilink_user_id[:16]} "
            f"→ device={device_key[:16]}")
        # 尽力给扫码人发一条确认消息（chat_id 与 ilink_user_id 同一命名空间）
        try:
            from src.use_cases.sdk.infrastructure import get_wechat_bot
            bot = get_wechat_bot()
            if bot and getattr(getattr(bot, "state", None), "configured", False):
                await bot.send_text(ilink_user_id, "绑定成功，现在可以开始对话了")
        except Exception:
            pass
    except Exception as e:
        logger.warning(f"[WeChatBind] 绑定写入失败: {e}")

    _notify_device_bind_stage(device_key, "", success=True)


def _notify_device_bind_stage(device_key: str, stage_msg: str,
                              success: bool = False) -> None:
    """向设备推送绑定进度/结果（设备绑定页实时刷新）。"""
    if success:
        _send_instruct_raw(device_key, "wechat_bind_success", "")
    elif stage_msg:
        payload = json.dumps({
            "ok": True,
            "mode": "qr_login",
            "stage": "scanned",
            "text": "",
            "msg": stage_msg,
        }, ensure_ascii=False)
        _send_instruct_raw(device_key, "show_wx_bind_qr", payload)