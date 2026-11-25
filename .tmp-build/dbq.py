import sqlite3, json, sys
p = r"c:\Users\23624\Desktop\esp32-xiaoming\esp-ai-server\data\espai.db"
c = sqlite3.connect(p)
c.row_factory = sqlite3.Row
tables = [r[0] for r in c.execute("select name from sqlite_master where type='table'")]
print("TABLES:", tables)
for t in tables:
    if any(k in t.lower() for k in ("device", "firmware", "ota")):
        print("==", t)
        rows = c.execute(f"select * from {t}").fetchall()
        for r in rows[:20]:
            print(dict(r))
