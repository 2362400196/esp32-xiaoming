# -*- coding: utf-8 -*-
"""多分辨率片源挑片（_pick_variant）的单元测试——不需要设备、不需要素材文件。

锁死三条不变量：
  1. 只有一个版本的老片源行为不变（原样返回 base，不因屏幕尺寸报错）；
  2. <base>.vvp 原文件就是 240x240 那一份：补了 320 版本后 1.54 寸设备仍播原文件；
  3. 2.8 寸（320x240）设备命中 <base>@320x240.vvp，尺寸对不上时明确报错、绝不硬播。
"""
import pytest

from src.plugins.video_player import plugin as vp


@pytest.fixture()
def media_dir(tmp_path, monkeypatch):
    monkeypatch.setattr(vp, "MEDIA_DIR", tmp_path)
    return tmp_path


def test_no_variant_keeps_legacy_behavior(media_dir):
    """只有一个 240x240 原文件：任何屏幕都原样播原文件（老行为）。"""
    (media_dir / "demo.vvp").write_bytes(b"x")
    assert vp._pick_variant("demo", {"demo.vvp": 1}, 240, 240) == "demo"
    assert vp._pick_variant("demo", {"demo.vvp": 1}, 320, 240) == "demo"


def test_240_device_picks_original_file(media_dir):
    """补了 320 版本后，240x240 设备必须仍命中无后缀的原文件。"""
    (media_dir / "bxc.vvp").write_bytes(b"x")
    (media_dir / "bxc@320x240.vvp").write_bytes(b"x")
    assert vp._pick_variant("bxc", {"bxc.vvp": 1, "bxc@320x240.vvp": 1}, 240, 240) == "bxc"
    # 设备 SD 清单里没有原文件（只在服务端）也一样
    assert vp._pick_variant("bxc", {}, 240, 240) == "bxc"


def test_320_device_picks_variant(media_dir):
    """2.8 寸横屏设备命中 @320x240 版本（服务端或设备 SD 上有一份即可）。"""
    (media_dir / "bxc.vvp").write_bytes(b"x")
    (media_dir / "bxc@320x240.vvp").write_bytes(b"x")
    assert vp._pick_variant("bxc", {}, 320, 240) == "bxc@320x240"
    assert vp._pick_variant("bxc", {"bxc@320x240.vvp": 1}, 320, 240) == "bxc@320x240"


def test_unknown_screen_raises_with_available_list(media_dir):
    """屏幕尺寸没有对应版本时明确报错，且列出已有版本（含原文件）。"""
    (media_dir / "bxc.vvp").write_bytes(b"x")
    (media_dir / "bxc@320x240.vvp").write_bytes(b"x")
    with pytest.raises(vp.VideoError) as exc:
        vp._pick_variant("bxc", {}, 480, 320, "熊出没第1集")
    msg = str(exc.value)
    assert "320x240" in msg and "240x240（原文件）" in msg and "480x320" in msg


def test_device_screen_defaults_to_240_square():
    """设备没上报/字段非法时按 240x240 兜底（和以前一致）。"""
    class _TM:
        device_id = ""

    assert vp._device_screen(_TM()) == (vp.FRAME_W, vp.FRAME_H)


def test_device_screen_from_handshake_picks_variant(media_dir, monkeypatch):
    """2.8 寸板握手上报 display_w=320/display_h=240 → 命中 @320x240 版本。"""
    class _Reg:
        def resolve(self, key):
            return {"device_info": {"display_w": 320, "display_h": 240,
                                    "display": "wt9932s31_tiny_2.8_lcd"}}

        def get_by_mac(self, key):
            return None

    class _TM:
        device_id = "bound_fafdcb89fd0aacdd"

    monkeypatch.setattr(vp, "get_device_registry", lambda: _Reg())
    (media_dir / "bxc.vvp").write_bytes(b"x")
    (media_dir / "bxc@320x240.vvp").write_bytes(b"x")
    screen = vp._device_screen(_TM())
    assert screen == (320, 240)
    assert vp._pick_variant("bxc", {}, screen[0], screen[1]) == "bxc@320x240"
