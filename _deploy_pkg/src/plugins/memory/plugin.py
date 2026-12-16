from src.use_cases.tools_system import tool
from src.use_cases._plugin_helpers import resolve_device_key, get_ltm_service, get_default_ltm_service
from src.domain.entities import MemoryItem
from src.domain.value_objects import MemoryQuery

import time


def _fmt_ts(ts: float) -> str:
    """时间戳 → 'YYYY-MM-DD'（无效时间戳返回空串）"""
    try:
        if not ts or ts <= 0:
            return ""
        return time.strftime("%Y-%m-%d", time.localtime(ts))
    except Exception:
        return ""

@tool()
async def memory_store(
    content: str,
    device_id: str = "",
    tags: str = "",
    keywords: str = "",
    tool_manager=None,
) -> str:
    """存储一条长期记忆。当用户明确要求记住或记录某个信息（如"帮我记住/记录一下我爱吃西瓜"）时，使用此工具将客观事实存入长期记忆。
    参数 content: 归一化的记忆事实（不要用用户原话，用第三人称简述）
    参数 device_id: 设备ID（可选，不填会自动从连接获取）
    参数 tags: 逗号分隔的摘要标签（1-3个，如 '饮食偏好,日常习惯'）
    参数 keywords: 逗号分隔的检索关键词（1-3个）"""

    device_id = resolve_device_key(device_id, tool_manager)
    if not device_id:
        return "错误：无法获取设备ID，请稍后再试"

    service = get_ltm_service(tool_manager)
    tag_list = [t.strip() for t in tags.split(",") if t.strip()] if tags else []
    kw_list = [k.strip() for k in keywords.split(",") if k.strip()] if keywords else []

    item = MemoryItem(
        device_id=device_id,
        content=content,
        tags=tag_list,
        keywords=kw_list,
        source="manual",
    )
    memory_id, changed = await service.store(item)
    if changed:
        return f"已记住: {content[:60]} (id={memory_id})"
    else:
        return f"该信息已存在于记忆中 (id={memory_id})"


@tool()
async def memory_recall(
    summary_labels: str = "",
    query: str = "",
    device_id: str = "",
    limit: int = 0,
    tool_manager=None,
) -> str:
    """回忆长期记忆中与某个话题相关的信息。当用户提到和以前相关的话题时，主动调用此工具。
    比如用户说"我家猫"→ 调用来回忆猫的名字。用户说"上次那个事"→ 调用来回忆上次的具体内容。
    两种用法（二选一）：
    - summary_labels: 逗号分隔的摘要标签（从标签目录中选最匹配的）
    - query: 自由文本搜索（按内容模糊匹配，适合没有合适标签时）
    参数 device_id: 设备ID（可选，不填会自动从连接获取）
    参数 limit: 最多返回条数（0 表示使用系统默认）"""

    device_id = resolve_device_key(device_id, tool_manager)
    if not device_id:
        return "错误：无法获取设备ID，请稍后再试"

    service = get_ltm_service(tool_manager)
    labels = [l.strip() for l in summary_labels.split(",") if l.strip()] if summary_labels else []
    query_obj = MemoryQuery(
        device_id=device_id,
        summary_labels=tuple(labels),
        keyword=(query or "").strip(),
        limit=limit,
    )
    items = await service.recall(query_obj)
    if not items:
        return "未找到相关记忆"

    lines = [f"找到 {len(items)} 条相关记忆："]
    for item in items:
        created = _fmt_ts(getattr(item, "created_at", 0))
        updated = _fmt_ts(getattr(item, "updated_at", 0))
        when = updated or created
        time_hint = f"（记录于 {created}，更新于 {updated}）" if created and updated and created != updated \
            else (f"（记录于 {when}）" if when else "")
        lines.append(f"- [{item.memory_id}] {item.content}{time_hint}")
        if item.tags:
            lines.append(f"  标签: {','.join(item.tags)}")
    return "\n".join(lines)


@tool()
async def memory_list(device_id: str = "", tool_manager=None) -> str:
    """列出当前设备的所有长期记忆。
    参数 device_id: 设备ID（可选，不填会自动从连接获取）"""

    device_id = resolve_device_key(device_id, tool_manager)
    if not device_id:
        return "错误：无法获取设备ID，请稍后再试"

    service = get_ltm_service(tool_manager)
    items = await service.list_all(device_id)
    if not items:
        return "暂无长期记忆"

    lines = [f"共有 {len(items)} 条长期记忆："]
    for item in items:
        when = _fmt_ts(getattr(item, "created_at", 0))
        suffix = f"（{when} 记录）" if when else ""
        lines.append(f"- [{item.memory_id}] ({item.source}) {item.content}{suffix}")
    return "\n".join(lines)


@tool()
async def memory_update(
    memory_id: str,
    device_id: str = "",
    content: str = "",
    tags: str = "",
    keywords: str = "",
    tool_manager=None,
) -> str:
    """更新一条长期记忆。先删除旧记忆，再写入新内容。
    参数 memory_id: 要更新的记忆ID
    参数 device_id: 设备ID（可选，不填会自动从连接获取）
    参数 content: 新的记忆内容（留空则保持原内容）
    参数 tags: 逗号分隔的摘要标签
    参数 keywords: 逗号分隔的检索关键词"""

    device_id = resolve_device_key(device_id, tool_manager)
    if not device_id:
        return "错误：无法获取设备ID，请稍后再试"

    service = get_ltm_service(tool_manager)
    patch = {}
    if content:
        patch["content"] = content
    if tags:
        patch["tags"] = [t.strip() for t in tags.split(",") if t.strip()]
    if keywords:
        patch["keywords"] = [k.strip() for k in keywords.split(",") if k.strip()]

    changed = await service.update(memory_id, patch, device_id)
    if changed:
        return f"记忆已更新: {memory_id}"
    else:
        return f"更新失败: 未找到记忆 {memory_id}"


@tool()
async def memory_forget(memory_id: str = "", content: str = "", device_id: str = "", tool_manager=None) -> str:
    """删除一条长期记忆。可以按记忆ID删除，也可以直接描述要忘掉的内容。
    当用户说"忘掉/删除/别记了 XXX"时，用 content 参数传入 XXX 的简述。
    参数 memory_id: 要删除的记忆ID（与 content 二选一）
    参数 content: 要忘掉的内容描述（按语义模糊匹配，可能删除多条）"""

    device_id = resolve_device_key(device_id, tool_manager)
    if not device_id:
        return "错误：无法获取设备ID，请稍后再试"

    service = get_ltm_service(tool_manager)
    if memory_id:
        item = await service.forget(memory_id, device_id)
        if item:
            return f"已删除记忆: {item.content[:60]}"
        return f"未找到记忆: {memory_id}"

    content = (content or "").strip()
    if content:
        deleted = await service.forget_by_text(device_id, content)
        if deleted:
            names = "；".join(it.content[:40] for it in deleted[:5])
            return f"已删除 {len(deleted)} 条记忆: {names}"
        return f"没有找到与「{content[:40]}」匹配的记忆"

    return "请提供 memory_id 或 content（要忘掉的内容描述）"


# ════════════════════════════════════════════════════════════
# 设备配置读写工具
# ════════════════════════════════════════════════════════════
