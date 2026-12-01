"""壁纸接口离线自测：不启动完整服务端，只挂 wallpaper 路由并伪造登录依赖。

跑法：./.venv/Scripts/python.exe _wall_mock.py
"""
import io
import json
import sys
from pathlib import Path

from fastapi import FastAPI
from fastapi.testclient import TestClient
from PIL import Image

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))

from src.infrastructure.routes import wallpaper as wp          # noqa: E402
from src.infrastructure.security_jwt import get_current_user   # noqa: E402

# 用临时目录，别污染真实壁纸库
TMP = ROOT / "_wall_tmp"
if TMP.exists():
    import shutil
    shutil.rmtree(TMP)
TMP.mkdir(parents=True)
wp.WALLPAPER_DIR = TMP
wp.GEN_DIR = TMP / "gen"
wp.INDEX_FILE = TMP / "index.json"

app = FastAPI()
app.include_router(wp.router)
app.dependency_overrides[get_current_user] = lambda: object()
c = TestClient(app)

fails = []


def check(cond, msg):
    print(("PASS  " if cond else "FAIL  ") + msg)
    if not cond:
        fails.append(msg)


# 造一张 320x200 的非方形图（检验 cover 裁剪不变形）
buf = io.BytesIO()
g = Image.new("RGB", (320, 200))
for y in range(200):
    for x in range(320):
        g.putpixel((x, y), (x * 255 // 319, y * 255 // 199, 128))
g.save(buf, format="PNG")
png = buf.getvalue()

r = c.post("/api/v1/wallpapers/upload",
           files={"file": ("sea.png", png, "image/png")},
           data={"name": "海景"})
check(r.status_code == 200, f"上传返回 200（实际 {r.status_code} {r.text[:120]}）")
wid = r.json().get("id", "")
check(bool(wid), f"返回壁纸 id: {wid}")

r = c.get("/api/v1/wallpapers")
items = r.json().get("items", [])
check(len(items) == 1 and items[0]["name"] == "海景", f"管理列表含 1 条（{items}）")

# 设备端：清单 + 两种尺寸下载
for w, h in ((240, 240), (240, 320)):
    r = c.get(f"/sdk/wallpapers?w={w}&h={h}")
    d = r.json()["data"]
    check(len(d["items"]) == 1, f"{w}x{h} 清单 1 条")
    item = d["items"][0]
    check(item["size"] == w * h * 2, f"{w}x{h} size 字段 = {w*h*2}")

    r = c.get(item["path"])
    raw = r.content
    check(r.status_code == 200 and len(raw) == w * h * 2,
          f"{w}x{h} 像素长度 {len(raw)}（期望 {w*h*2}）")
    # 抽查四角与中心：确认不是全黑/全白（转换没把通道弄错）
    def px(x, y):
        i = (y * w + x) * 2
        v = raw[i] | (raw[i + 1] << 8)
        return ((v >> 11) & 0x1F, (v >> 5) & 0x3F, v & 0x1F)
    # 原图是"横向红渐变 + 纵向绿渐变 + 固定蓝"的测试图：左上应偏暗、右下偏黄，
    # 蓝色通道在所有位置都稳定在 128>>3≈16（说明三通道没串位）
    tl, br, ct = px(2, 2), px(w - 3, h - 3), px(w // 2, h // 2)
    check(tl[0] < 12 and tl[1] < 8, f"{w}x{h} 左上偏暗 tl={tl}")
    check(br[0] > 12 and br[1] > 40, f"{w}x{h} 右下偏黄 br={br}")
    check(all(12 <= c[2] <= 20 for c in (tl, br, ct)),
          f"{w}x{h} 蓝色通道稳定（通道顺序正确）{tl} {ct} {br}")

# 同名重复上传 = 替换，且像素缓存要失效
buf2 = io.BytesIO()
Image.new("RGB", (240, 240), (10, 200, 30)).save(buf2, format="PNG")
r = c.post("/api/v1/wallpapers/upload",
           files={"file": ("sea2.png", buf2.getvalue(), "image/png")},
           data={"name": "海景"})
check(r.status_code == 200 and r.json()["id"] == wid, "同名覆盖复用同一个 id")
raw = c.get(f"/sdk/wallpaper/{wid}.bin?w=240&h=240").content
i = (120 * 240 + 120) * 2
v = raw[i] | (raw[i + 1] << 8)
r5, g6, b5 = (v >> 11) & 0x1F, (v >> 5) & 0x3F, v & 0x1F
check(g6 > 40 and r5 < 6, f"覆盖后中心变绿（缓存已失效）r={r5} g={g6} b={b5}")

# 删除
r = c.delete(f"/api/v1/wallpapers/{wid}")
check(r.status_code == 200, "删除成功")
check(c.get(f"/sdk/wallpapers?w=240&h=240").json()["data"]["items"] == [], "删完后清单为空")
check(c.get(f"/sdk/wallpaper/{wid}.bin?w=240&h=240").status_code == 404, "删完后下载 404")
check(not list(wp.GEN_DIR.glob(f"{wid}_*.bin")), "生成缓存一并清理")

print()
print("全部通过" if not fails else f"{len(fails)} 项失败: {fails}")
sys.exit(1 if fails else 0)
