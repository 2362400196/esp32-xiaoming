import sqlite3, json
conn = sqlite3.connect(r"esp-ai-server\data\espai.db")
conn.row_factory = sqlite3.Row
cur = conn.cursor()
for dev in ("bound_6b393bc9e342a461", "bound_b8047083fc51384c"):
    print(f"\n===== {dev} all active memories =====")
    rows = cur.execute(
        "SELECT memory_id, content, tags, source, datetime(updated_at,'unixepoch','localtime') t "
        "FROM long_term_memory_records WHERE device_id=? AND deleted=0 ORDER BY updated_at DESC",
        (dev,)
    ).fetchall()
    for r in rows:
        print(f"[{r['t']}] ({r['source']}) {r['content']}  tags={r['tags']}")
conn.close()
