"""图像生成模块（OpenAI 兼容 /v1/images/generations 接口）

用于绘本插画生成：LLM 生成故事 → 逐页调用图像模型出 JPEG → 上传服务端托管 →
返回图片 URL，供 show_image 指令下发到设备显示。

配置优先级：
1. 设备级 LLM 配置里的 image_api_key/image_base_url/image_model
2. 全局 settings.llm 的 image_* 字段
3. 留空时复用 llm.api_key/base_url/model（多数厂商文本/图像共用一套凭据）

支持 OpenAI 官方 images/generations 协议，以及兼容该协议的国产厂商
（通义万相、智谱、火山 Seedream、硅基流动等）。
"""
from __future__ import annotations

import asyncio
import base64
import io
import os
import time
import uuid
from typing import Optional

import httpx

from src.infrastructure.logging import get_logger

logger = get_logger(__name__)


# 绘本插画的默认尺寸：方形，适配设备屏幕
DEFAULT_SIZE = "1024x1024"
# 豆包 Seedream 系列要求输出图片面积至少 921600 像素（960x960），
# 512x512（262144）/768x768（589824）会被拒绝：HTTP 400 InvalidParameter。
MIN_IMAGE_AREA = 921600
MAX_IMAGE_SIDE = 4096

# 设备屏幕是 240x240（固件 board_get_config().display_width/height），
# 插画必须在服务端缩到这个尺度再下发——设备端 show_image 是把 JPEG
# **整帧**解码成 RGB565 放进 PSRAM、再用 LVGL 每帧软件缩放的：
#   1024x1024 → 像素缓冲 2MB，光下载 460KB 就要 11.6s，
#   串口实测单帧刷新从 47ms 掉到 93~191ms，同时 TTS 音频欠载
#   （"I2S 写入间隔 211ms / 播放断流 10000ms"），播到第二三页后
#   内部 RAM/PSRAM 吃紧，设备直接重启（rst:0xc SW_CPU_RESET）。
# 240x240 JPEG 约 15~25KB：下载 <1s、解码缓冲 115KB、缩放比为 1:1。
DEVICE_IMAGE_MAX_SIDE = 240
# 重编码质量：扁平卡通插画 82 已经看不出损失，再高只是白占带宽
DEVICE_IMAGE_QUALITY = 82


def _resize_jpeg_for_device(img_bytes: bytes, max_side: int,
                            quality: int = DEVICE_IMAGE_QUALITY) -> bytes:
    """把生成的插画缩到设备屏幕尺度，重编码成基线 JPEG。

    必须显式 progressive=False：设备用的 esp_new_jpeg 不支持渐进式 JPEG。
    缩图失败/没变小就原样返回——宁可发一张大图，也不能让整页插画消失。
    """
    try:
        from PIL import Image
    except ImportError:
        logger.warning("[ImageGen] 未安装 Pillow，跳过按设备尺寸缩图")
        return img_bytes
    try:
        with Image.open(io.BytesIO(img_bytes)) as im:
            im = im.convert("RGB")
            if max(im.size) <= max_side:
                return img_bytes
            im.thumbnail((max_side, max_side), Image.LANCZOS)
            out = io.BytesIO()
            im.save(out, format="JPEG", quality=quality, optimize=True,
                    progressive=False)
        data = out.getvalue()
        return data if data and len(data) < len(img_bytes) else img_bytes
    except Exception as e:
        logger.warning(f"[ImageGen] 按设备尺寸缩图失败（原图下发）: {e}")
        return img_bytes



def normalize_size(size: str | None) -> str:
    """把尺寸规范成生图模型普遍接受的值。

    面积小于 MIN_IMAGE_AREA（如 512x512、768x768）时统一提升到
    DEFAULT_SIZE（1024x1024）；无法解析时也回退 DEFAULT_SIZE。
    """
    raw = (size or "").strip().lower()
    try:
        w_str, h_str = raw.split("x", 1)
        w, h = int(w_str), int(h_str)
    except Exception:
        return DEFAULT_SIZE
    if w <= 0 or h <= 0:
        return DEFAULT_SIZE
    # 超出上限时等比缩小到边长上限内
    if max(w, h) > MAX_IMAGE_SIDE:
        scale = MAX_IMAGE_SIDE / max(w, h)
        w = int(w * scale)
        h = int(h * scale)
    if w * h < MIN_IMAGE_AREA:
        return DEFAULT_SIZE
    # 偶数尺寸兼容性最好（部分厂商要求能被 8/16 整除）
    w += w % 2
    h += h % 2
    return f"{w}x{h}"


class ImageGenerator:
    """OpenAI 兼容图像生成客户端"""

    def __init__(
        self,
        api_key: str = "",
        base_url: str = "",
        model: str = "",
        size: str = DEFAULT_SIZE,
    ):
        self.api_key = api_key or ""
        self.base_url = (base_url or "https://api.openai.com/v1").rstrip("/")
        # 不默认 dall-e-3：未配置 IMAGE_MODEL 时应明确报错，而不是拿文本模型的
        # base_url 去请求一个错误的图像模型名（DeepSeek 等没有生图接口）
        self.model = model or ""
        self.size = size

    def _resolve_config(
        self,
        device_llm_config: dict | None = None,
    ) -> tuple[str, str, str]:
        """解析最终使用的 api_key / base_url / model。

        设备级配置优先，留空字段回退到构造时传入的全局配置。
        """
        from src.infrastructure.config import get_settings

        settings = get_settings()
        llm = settings.llm

        d_key = (device_llm_config or {}).get("image_api_key") or ""
        d_url = (device_llm_config or {}).get("image_base_url") or ""
        d_model = (device_llm_config or {}).get("image_model") or ""

        api_key = d_key or llm.image_api_key or llm.api_key or self.api_key
        base_url = d_url or llm.image_base_url or llm.base_url or self.base_url
        # 注意：不拿 llm.model（文本模型名）当图像模型——DeepSeek 等纯文本模型调
        # /images/generations 会 404。必须显式配置图像模型。
        model = d_model or llm.image_model or self.model

        return api_key, base_url.rstrip("/"), model

    async def generate(
        self,
        prompt: str,
        device_llm_config: dict | None = None,
        size: str | None = None,
    ) -> tuple[Optional[bytes], Optional[str]]:
        """生成一张图片，返回 (JPEG 字节, 错误信息)。

        prompt: 画面描述
        device_llm_config: 设备级 LLM 配置（含 image_* 字段则优先用）
        size: 图片尺寸，默认 DEFAULT_SIZE
        """
        api_key, base_url, model = self._resolve_config(device_llm_config)
        if not api_key:
            return None, "未配置图像生成 API Key（支持 IMAGE_API_KEY 或复用 LLM Key）"
        if not model:
            return None, "未配置图像生成模型（请设 IMAGE_MODEL，如 gpt-image-1 / wanx / seedream）"

        raw_size = size or self.size
        req_size = normalize_size(raw_size)
        if req_size != raw_size:
            logger.warning(
                f"[ImageGen] 尺寸 {raw_size} 低于模型最小面积要求"
                f"（{MIN_IMAGE_AREA} 像素），自动调整为 {req_size}")
        url = f"{base_url}/images/generations"
        headers = {
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json",
        }
        payload = {
            "model": model,
            "prompt": prompt,
            "n": 1,
            "size": req_size,
            "response_format": "b64_json",
        }

        try:
            async with httpx.AsyncClient(timeout=60.0) as client:
                resp = await client.post(url, json=payload, headers=headers)
                # 兜底：个别模型/厂商对最小面积的要求大于上面的通用下限，
                # 提示 "image area must be at least N pixels" 时换 1024x1024 重试一次
                if (resp.status_code == 400
                        and "at least" in resp.text
                        and "pixel" in resp.text
                        and req_size != DEFAULT_SIZE):
                    logger.warning(
                        f"[ImageGen] 尺寸 {req_size} 被模型拒绝，改用 "
                        f"{DEFAULT_SIZE} 重试: {resp.text[:160]}")
                    payload["size"] = DEFAULT_SIZE
                    resp = await client.post(url, json=payload, headers=headers)
                if resp.status_code != 200:
                    err = f"HTTP {resp.status_code}: {resp.text[:200]}"
                    logger.warning(f"[ImageGen] 生成失败: {err}")
                    return None, err
                data = resp.json()
        except Exception as e:
            logger.error(f"[ImageGen] 请求异常: {e}", exc_info=True)
            return None, str(e)

        # 解析返回：OpenAI 兼容格式 {"data": [{"b64_json": "..."}]}
        try:
            items = data.get("data", [])
            if not items:
                return None, "返回数据为空"
            item = items[0]
            # 优先 b64_json，部分厂商返回 url
            b64 = item.get("b64_json")
            if b64:
                img_bytes = base64.b64decode(b64)
                return img_bytes, None
            img_url = item.get("url", "")
            if img_url:
                async with httpx.AsyncClient(timeout=30.0) as client:
                    img_resp = await client.get(img_url)
                    if img_resp.status_code == 200:
                        return img_resp.content, None
                    return None, f"下载图片失败: HTTP {img_resp.status_code}"
            return None, "返回数据无 b64_json 或 url"
        except Exception as e:
            logger.error(f"[ImageGen] 解析返回异常: {e}", exc_info=True)
            return None, str(e)

    async def generate_and_save(
        self,
        prompt: str,
        save_dir: str | None = None,
        device_llm_config: dict | None = None,
        size: str | None = None,
        max_side: int = 0,
    ) -> tuple[Optional[str], Optional[str]]:
        """生成图片并保存到服务端，返回 (图片 URL, 错误信息)。

        save_dir: 服务端保存目录（默认 src/data/picture_book_images，
                  与 web.py 挂载的 /picture_book_images 静态目录一致）
        device_llm_config: 设备级配置（image_api_key/image_base_url/image_model）
        size: 生成尺寸，留空用默认 1024x1024
        max_side: 存盘前把图缩到最长边不超过该值（像素）。设备下发一律传
                  DEVICE_IMAGE_MAX_SIDE，留 0 表示保持模型原始尺寸。
        返回的 URL 是相对路径 /picture_book_images/<filename>，
        供 show_image 指令下发到设备（设备通过服务端 HTTP 下载）。
        """
        img_bytes, err = await self.generate(prompt, device_llm_config, size=size)
        if err:
            return None, err

        if max_side and img_bytes:
            # Pillow 是同步 CPU 密集操作，放到线程里，别堵事件循环
            img_bytes = await asyncio.to_thread(
                _resize_jpeg_for_device, img_bytes, max_side)

        if not save_dir:
            # __file__ = src/use_cases/image_generator.py → 上两级是 src/
            _src_dir = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
            save_dir = os.path.join(_src_dir, "data", "picture_book_images")
        os.makedirs(save_dir, exist_ok=True)
        filename = f"img_{uuid.uuid4().hex[:12]}.jpg"
        filepath = os.path.join(save_dir, filename)
        try:
            with open(filepath, "wb") as f:
                f.write(img_bytes)
            logger.info(f"[ImageGen] 图片已保存: {filepath} ({len(img_bytes)} bytes)")
            return f"/picture_book_images/{filename}", None
        except Exception as e:
            logger.error(f"[ImageGen] 图片保存失败: {e}", exc_info=True)
            return None, f"图片保存失败: {e}"


_image_generator: ImageGenerator | None = None


def get_image_generator() -> ImageGenerator:
    """获取全局图像生成器单例"""
    global _image_generator
    if _image_generator is None:
        from src.infrastructure.config import get_settings

        settings = get_settings()
        _image_generator = ImageGenerator(
            api_key=settings.llm.image_api_key or settings.llm.api_key,
            base_url=settings.llm.image_base_url or settings.llm.base_url,
            # 不把文本模型名当图像模型：必须显式配 IMAGE_MODEL
            model=settings.llm.image_model,
        )
    return _image_generator
