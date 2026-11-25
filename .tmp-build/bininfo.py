import re, sys, pathlib

p = pathlib.Path(sys.argv[1])
data = p.read_bytes()
head = data[:256 * 1024]
pat = bytes.fromhex('3254cdab')
i = head.find(pat)
print('file :', p.name)
print('size :', len(data))
if i < 0:
    print('bin_id: NOT FOUND')
else:
    print('offset:', hex(i))
    print('bin_id:', head[i + 144:i + 176][:16].hex())
m = re.search(rb'esp-ai-fw:([\x20-\x7e]{10,200})', data)
print('sig   :', m.group(1).decode() if m else 'NOT FOUND')
