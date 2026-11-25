import sqlite3
conn = sqlite3.connect(r"esp-ai-server\data\espai.db")
conn.row_factory = sqlite3.Row
for r in conn.execute("SELECT device_id, device_key, name FROM devices"):
    d = dict(r)
    print(d)
conn.close()
