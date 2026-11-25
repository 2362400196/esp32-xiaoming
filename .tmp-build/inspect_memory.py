import sqlite3, json
conn = sqlite3.connect(r"esp-ai-server\data\espai.db")
conn.row_factory = sqlite3.Row
cur = conn.cursor()

print("== LTM rows by device ==")
try:
    for r in cur.execute("SELECT device_id, COUNT(*) n, MIN(datetime(created_at,'unixepoch','localtime')) first, MAX(datetime(updated_at,'unixepoch','localtime')) last FROM long_term_memory_records WHERE deleted=0 GROUP BY device_id"):
        print(dict(r))
except Exception as e:
    print("ltm err:", e)

print("\n== sample LTM rows ==")
try:
    for r in cur.execute("SELECT memory_id, device_id, content, tags, source FROM long_term_memory_records WHERE deleted=0 ORDER BY updated_at DESC LIMIT 12"):
        print(dict(r))
except Exception as e:
    print("err:", e)

print("\n== devices table ==")
for r in cur.execute("SELECT device_id, device_key, name, user_id FROM devices"):
    print(dict(r))
conn.close()
