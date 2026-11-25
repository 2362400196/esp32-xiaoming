from PIL import Image
from collections import Counter

p = r"c:\Users\23624\.trae-cn\attachments\e153f562-2d31-4a39-8a50-f811c438eb3d_2d55681c-795a-43b5-b40d-8bd682614044_人工智能 (1).png"
im = Image.open(p).convert("RGBA")
a = im.getchannel("A")
print("size=", im.size, "alpha=", a.getextrema(), "bbox=", a.getbbox())
c = Counter(im.getdata())
print("top:", c.most_common(4))
