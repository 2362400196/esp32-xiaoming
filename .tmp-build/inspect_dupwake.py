import sqlite3
conn = sqlite3.connect(r"esp-ai-server\data\espai.db")
conn.row_factory = sqlite3.Row
cur = conn.cursor()
A = "bound_6b393bc9e342a461"  # 面包板（测试）
B = "bound_b8047083fc51384c"  # vox3
ra = cur.execute("SELECT timestamp, role, content FROM short_term_memories WHERE device_id=? AND role='user'", (A,)).fetchall()
rb = cur.execute("SELECT timestamp, role, content FROM short_term_memories WHERE device_id=? AND role='user'", (B,)).fetchall()
print("两台设备在同一时刻（±5 秒）记录到的同一条用户语音：")
matched = 0
for a in ra:
    for b in rb:
        if abs(a["timestamp"] - b["timestamp"]) <= 5:
            matched += 1
            t = __import__("time").strftime("%m-%d %H:%M:%S", __import__("time").localtime(a["timestamp"]))
            print(f"  [{t}] 面包板: {a['content'][:40]!r}  |  vox3: {b['content'][:40]!r}")
print(f"\n共 {matched} 对同刻语音（仅统计短期记忆表现存 20 条/设备的窗口内数据）")
conn.close()
