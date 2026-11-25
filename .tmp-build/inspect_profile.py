import sqlite3, json
conn = sqlite3.connect(r"esp-ai-server\data\espai.db")
conn.row_factory = sqlite3.Row
cur = conn.cursor()
print("== tables with profile/diary ==")
for r in cur.execute("SELECT name FROM sqlite_master WHERE type='table' AND (name LIKE '%profile%' OR name LIKE '%diary%' OR name LIKE '%growth%')"):
    print(dict(r))
try:
    print("\n== user_profiles ==")
    for r in cur.execute("SELECT * FROM user_profiles"):
        d = dict(r)
        print({k: (str(v)[:120]) for k, v in d.items()})
except Exception as e:
    print("err:", e)
conn.close()
