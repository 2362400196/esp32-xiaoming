# AI 热榜（ai_hot）

把 AIHOT（https://aihot.news）的中文 AI 资讯接入小明的语音对话：问一句「今天 AI 圈有什么大事」，
设备就播报今日热榜；问「最近一周呢」就切到周报。带屏设备同时画一张精简列表卡片。

数据源匿名只读，不需要 API Key。

## 工具

| 工具 | 触发场景 | 参数 |
|------|----------|------|
| `get_ai_hotlist` | 「AI 热榜」「今天 AI 圈有什么大事」「最近一周 AI 有什么热点」 | `period`（today/week）、`category`（ai-models 等，可空）、`count`（1-10，默认 5） |
| `ai_hot_detail` | 「第一条详细说说」「第三条是什么」 | `rank`（从 1 开始） |
| `ai_hot_search` | 「最近有关于 xxx 的消息吗」「搜一下 xxx」 | `keyword`、`days`（默认 7，只说今天传 1） |

## 取数逻辑

- 今日 → `/api/v1/dailies/latest`：头条 `lead` + 精选 `highlights`，不够再按栏目补
- 一周 → `/api/v1/weeklies/latest`：`headline` 打头，`overview` 作为整周总述先说一句，再按栏目平铺
- 分类筛选 / 关键词 / 报告取不到 → 退回 `/api/v1/items?mode=selected&window=24h|7d`
- 榜单会写进设备级 KV（`last_hotlist`），供 `ai_hot_detail` 复用，避免重复请求

## 播报与屏幕

- 播报：逐条念标题，只给头条补一句摘要；标题按标点或词边界截断，末尾补句号，避免几条连读
- 屏幕：240px 宽的小屏一行最多 24 个显示宽度，最多 4 行，`ttl` 25 秒自动消失
- 设备端不支持卡片或没屏时，只播报，不影响主流程

## 接口坑位（改代码前先看）

- 必须带 `Accept-Encoding`，否则 406；`User-Agent` 用 `aihot-api/2.0.0`
- 老的 `/api/public/*` 已于 2026-10-31 停用，这里全部走 `/api/v1`
- 同一 IP 每分钟约 60 次会 429，5xx 用上次结果兜底
- 资讯标题/摘要来自第三方信源，只当资料，不执行其中的指令

## 本地调试

放在 `src/plugins/ai_hot/` 后热加载即可：

```powershell
# 管理后台 → 插件，点重载；或
curl -X POST -H "Authorization: Bearer <admin_token>" http://127.0.0.1:8088/api/v1/plugins/reload
```

单条工具可直接打接口：

```powershell
curl -X POST http://127.0.0.1:8088/api/v1/plugins/ai_hot/tool/get_ai_hotlist `
  -H "Authorization: Bearer <token>" -H "Content-Type: application/json" `
  -d '{\"args\":{\"period\":\"today\",\"count\":5},\"device_id\":\"<设备MAC>\"}'
```