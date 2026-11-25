import sqlite3
conn = sqlite3.connect(r"esp-ai-server\data\espai.db")
conn.row_factory = sqlite3.Row
cur = conn.cursor()
print("== all device rows ==")
for r in cur.execute("SELECT * FROM devices"):
    d = dict(r)
    d.pop("asr_config", None); d.pop("tts_config", None); d.pop("music_config", None)
    d.pop("wakeup_config", None); d.pop("mcp_servers", None); d.pop("plugin_configs", None)
    d.pop("llm_system_prompt", None); d.pop("asr_provider", None)
    print(d)
print("\n== tables like memory ==")
for r in cur.execute("SELECT name FROM sqlite_master WHERE type='table' AND (name LIKE '%memory%' OR name LIKE '%short%')"):
    print(dict(r))
conn.close()
