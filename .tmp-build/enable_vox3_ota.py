import sqlite3

c = sqlite3.connect('data/espai.db', timeout=10)
c.execute("UPDATE devices SET ota_enabled = 1 WHERE device_id = ?", ('28:84:85:5A:23:D4',))
c.commit()
for row in c.execute("SELECT device_id, ota_enabled, ota_bin_id FROM devices"):
    print(row)
