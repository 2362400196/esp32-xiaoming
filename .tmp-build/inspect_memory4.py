import sqlite3, json
conn = sqlite3.connect(r"esp-ai-server\data\espai.db")
conn.row_factory = sqlite3.Row
cur = conn.cursor()
print("== short_term_memories schema ==")
for r in cur.execute("PRAGMA table_info(short_term_memories)"):
    print(r["name"], r["type"])
print("\n== short_term rows by device ==")
for r in cur.execute("SELECT device_key, COUNT(*) n, MAX(updated_at) last FROM short_term_memories GROUP BY device_key"):
    print(dict(r))
print("\n== users table ==")
try:
    for r in cur.execute("SELECT * FROM users"):
        d = dict(r)
        for k in list(d):
            if k in ("password_hash","password","api_key","token"):
                d[k] = "***"
        print(d)
except Exception as e:
    print("users err:", e)
conn.close()
