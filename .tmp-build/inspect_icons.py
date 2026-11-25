from PIL import Image
from collections import Counter

files = {
    "ai": r"c:\Users\23624\.trae-cn\attachments\af40108e-74ae-472e-95e5-ae8ec3237649_b08e8d5b-fb24-44ba-aa21-6b08c22ff590_人工智能.png",
    "book": r"c:\Users\23624\.trae-cn\attachments\b9589c1e-c381-4aca-adfb-a3af379e73a6_d9866d3b-5aaf-4deb-b64b-078e0209013e_电子书.png",
    "friend": r"c:\Users\23624\.trae-cn\attachments\718efa30-72e6-4bd1-ac47-e335ddbe557c_01a10923-a31c-4cd9-b96f-4e6526a0f881_好友.png",
    "game": r"c:\Users\23624\.trae-cn\attachments\079221ce-3c5c-4226-ba17-156ad84791fe_b8ebfaed-9914-47d5-b914-dcad30f5f3c7_游戏.png",
}

for k, p in files.items():
    im = Image.open(p).convert("RGBA")
    a = im.getchannel("A")
    bbox = a.getbbox()
    w, h = im.size
    c = Counter(im.getdata())
    print(k, "size=", (w, h), "alpha=", a.getextrema(), "bbox=", bbox,
          "margin=", (bbox[0], bbox[1], w - bbox[2], h - bbox[3]) if bbox else None)
    print("   top:", c.most_common(3))
