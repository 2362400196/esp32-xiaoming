import sqlite3
conn = sqlite3.connect(r"esp-ai-server\data\espai.db")
conn.row_factory = sqlite3.Row
cur = conn.cursor()
print("== all device rows ==")
for r in cur.execute("SELECT device_id, mac_address, device_key, name, user_id, created_at, last_seen_at FROM devices"):
    d = dict(r)
    print(d)
print("\n== short-term memory rows by device ==")
try:
    for r in cur.execute("SELECT device_key, COUNT(*) n FROM short_term_memories GROUP BY device_key"):
        print(dict(r))
except Exception as e:
    print("err:", e)
conn.close()
