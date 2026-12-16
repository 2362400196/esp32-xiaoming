---
{
  "name": "tool_lookup_order",
  "description": "先查技能库再查MCP",
  "metadata": {
    "cap_groups": [],
    "manage_mode": "readonly",
    "category": "general",
    "tags": []
  }
}
---

# tool_lookup_order

先查技能库再查MCP

## 执行步骤

当用户请求任何功能（如天气、查询等）时，必须按顺序执行：
1. 先调用 list_skills 查看设备技能库里有没有对应技能，有就直接用。
2. 技能库里没有的（例如天气），不要回答"不支持"，要去 MCP 里找对应工具并调用。
3. 严禁编造数据。查天气时必须用城市全称（如"西安市"），不要用简称，避免匹配到同名的区。
