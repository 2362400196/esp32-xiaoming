from PIL import Image
from collections import Counter

paths = {
    "settings": r"c:\Users\23624\.trae-cn\attachments\abc51c0d-a3a4-4acb-b49a-568aacfd1ed9_cb6fc52e-ae53-482d-86ee-57d3fada1b2b_设 置.png",
    "qr": r"c:\Users\23624\.trae-cn\attachments\5d28bc12-81ce-4b5c-9b9a-884781a5e73d_bac5a4ff-1763-4932-b804-ccbbeb9728d3_image.png",
}
for k, p in paths.items():
    im = Image.open(p).convert("RGBA")
    a = im.getchannel("A")
    c = Counter(im.getdata())
    print(k, "size=", im.size, "alpha=", a.getextrema(), "bbox=", a.getbbox())
    print("   top:", c.most_common(3))
