import sqlite3
conn = sqlite3.connect(r"esp-ai-server\data\espai.db")
conn.row_factory = sqlite3.Row
cur = conn.cursor()
print("== short_term rows by device ==")
for r in cur.execute("SELECT device_id, COUNT(*) n, MAX(datetime(timestamp,'unixepoch','localtime')) last FROM short_term_memories GROUP BY device_id"):
    print(dict(r))
print("\n== users table ==")
try:
    for r in cur.execute("SELECT * FROM users"):
        d = dict(r)
        for k in list(d):
            if "password" in k or "token" in k or "secret" in k:
                d[k] = "***"
        print(d)
except Exception as e:
    print("users err:", e)
conn.close()
