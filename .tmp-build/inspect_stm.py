import sqlite3
conn = sqlite3.connect(r"esp-ai-server\data\espai.db")
conn.row_factory = sqlite3.Row
cur = conn.cursor()
for dev in ("bound_6b393bc9e342a461", "bound_b8047083fc51384c"):
    print(f"\n===== {dev} recent short-term history =====")
    rows = cur.execute(
        "SELECT datetime(timestamp,'unixepoch','localtime') t, role, substr(content,1,60) c "
        "FROM short_term_memories WHERE device_id=? ORDER BY timestamp DESC LIMIT 20",
        (dev,)
    ).fetchall()
    for r in rows:
        print(f"[{r['t']}] {r['role']}: {r['c']}")
conn.close()
