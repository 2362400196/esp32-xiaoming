import json
p = r"c:\Users\23624\Desktop\esp32-xiaoming\esp-ai-server\data\firmware_meta.json"
d = json.load(open(p, encoding="utf-8"))
for name, m in d.items():
    if "memfix1" in name and "vox3" in name:
        print(name, "bin_id=", m.get("bin_id"), "active=", m.get("active"), "type=", m.get("fw_type"), "board=", (m.get("fw_sig") or {}).get("board"))
print("--- active ---")
for name, m in d.items():
    if m.get("active"):
        print(name, m.get("bin_id"), m.get("fw_type"), (m.get("fw_sig") or {}).get("board"))
