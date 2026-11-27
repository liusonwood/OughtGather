"""
图片处理器模块
负责图片下载、压缩和嵌入
"""

import io
import os
import threading
from typing import List, Tuple, Optional
from urllib.parse import urlparse
import httpx
from PIL import Image

from src.utils.logger import get_logger
from src.utils.safe_url import validate_url
from src.utils.safe_http import create_safe_client, SafeTransport

# Set Pillow decompression bomb threshold (25 megapixels)
Image.MAX_IMAGE_PIXELS = 25_000_000

ALLOWED_IMAGE_FORMATS = {"JPEG", "PNG", "WEBP", "GIF"}
ALLOWED_MIME_TYPES = {"image/jpeg", "image/jpg", "image/png", "image/webp", "image/gif"}


def is_valid_image_header(data: bytes) -> bool:
    """Verify image magic bytes against supported raster formats."""
    if not data or len(data) < 12:
        return False
    # JPEG: starts with \xff\xd8\xff
    if data.startswith(b"\xff\xd8\xff"):
        return True
    # PNG: starts with \x89PNG\r\n\x1a\n
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return True
    # GIF: starts with GIF87a or GIF89a
    if data.startswith((b"GIF87a", b"GIF89a")):
        return True
    # WEBP: starts with RIFF and has WEBP at bytes 8-12
    if data.startswith(b"RIFF") and data[8:12] == b"WEBP":
        return True
    return False


class ImageProcessor:
    """图片处理器"""

    MAX_SIZE_KB = 600  # 单张图片最大大小（KB）- 提高以保留更多细节
    MAX_WIDTH = 1200  # 最大宽度 - 适配 modern Kindle (300 ppi) 和大屏阅读器
    MAX_HEIGHT = 1800  # 最大高度 - 适配常见阅读器视口
    MAX_DOWNLOAD_SIZE = 10 * 1024 * 1024  # 单张图片原始响应最大 10 MB
    MAX_IMAGE_PIXELS = 25_000_000  # 最大解压像素数 (25 MP)
    JPEG_QUALITY = 88  # JPEG 质量 - 提高以获得更清晰的图片
    MIN_WIDTH = 120  # 最小宽度（过滤头像、图标、表情等装饰性小图）
    MIN_HEIGHT = 120  # 最小高度

    # --- 严格压缩模式（体积/数量超限时自动启用）---
    STRICT_MAX_SIZE_KB = 150
    STRICT_MAX_WIDTH = 800
    STRICT_MAX_HEIGHT = 1200
    STRICT_JPEG_QUALITY = 55

    # 触发严格压缩的阈值
    # Gmail 等常见 SMTP 限制总邮件 <= 25 MB；Base64 编码约膨胀 37%，
    # 因此 EPUB 裸文件需控制在 ~17 MB 以内，图片总体积预算约为 14 MB。
    TRIGGER_TOTAL_MB = 14.0
    TRIGGER_IMAGE_COUNT = 120
    TARGET_TOTAL_MB = 14.0

    def __init__(self):
        """初始化图片处理器"""
        self.logger = get_logger()
        self.processed_images: List[Tuple[str, bytes]] = []  # (filename, data)
        self._lock = threading.Lock()

    def download_and_process(self, url: str, base_url: Optional[str] = None) -> Optional[Tuple[str, bytes]]:
        """
        下载并处理图片

        Args:
            url: 图片 URL
            base_url: 基础 URL（用于处理相对路径）

        Returns:
            Tuple[str, bytes]: (文件名, 图片数据)
        """
        try:
            # 处理相对 URL
            full_url = self._resolve_url(url, base_url)

            # 下载图片
            self.logger.debug(f"Downloading image: {full_url}")
            response = self._download_image(full_url, base_url=base_url)

            if not response:
                return None

            # 处理图片
            result = self._process_image(response, url)
            if not result:
                return None

            filename, image_data = result
            with self._lock:
                self.processed_images.append((filename, image_data))
            size_kb = len(image_data) / 1024
            self.logger.info(f"Successfully processed image: {filename} ({size_kb:.1f}KB) from {url}")
            return result

        except Exception as e:
            self.logger.error(f"Failed to process image {url}: {e}")
            return None

    def _resolve_url(self, url: str, base_url: Optional[str] = None) -> str:
        """
        解析 URL（处理相对路径）

        Args:
            url: 图片 URL
            base_url: 基础 URL

        Returns:
            str: 完整的 URL
        """
        from urllib.parse import urljoin
        
        if not base_url:
            if url.startswith('//'):
                return 'https:' + url
            return url
            
        return urljoin(base_url, url)

    def _download_image(self, url: str, base_url: Optional[str] = None) -> Optional[bytes]:
        """
        下载图片

        Args:
            url: 图片 URL
            base_url: 来源文章 URL，用于防盗链请求的 Referer
        Returns:
            Optional[bytes]: 图片数据
        """
        try:
            if not validate_url(url):
                self.logger.warning(f"Blocked unsafe image URL: {url}")
                return None

            headers = {
                "User-Agent": (
                    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                    "AppleWebKit/537.36 (KHTML, like Gecko) "
                    "Chrome/120.0.0.0 Safari/537.36"
                ),
                "Accept": "image/jpeg,image/png,image/webp,image/gif;q=0.9,*/*;q=0.1",
            }
            if base_url:
                parsed_base_url = urlparse(base_url)
                if parsed_base_url.scheme in ("http", "https") and parsed_base_url.netloc:
                    headers["Referer"] = base_url

            # Use SafeTransport for SSRF & DNS rebinding protection
            with httpx.Client(timeout=8, follow_redirects=False, transport=SafeTransport()) as client:
                with client.stream("GET", url, headers=headers) as response:
                    response.raise_for_status()

                    # Verify Content-Type if present
                    content_type = response.headers.get("Content-Type", "").split(";")[0].strip().lower()
                    if content_type:
                        if content_type in ("image/svg+xml", "text/html", "text/plain", "application/xhtml+xml"):
                            self.logger.warning(f"Rejected unsupported image Content-Type '{content_type}': {url}")
                            return None

                    content_length = response.headers.get("Content-Length")
                    if content_length:
                        try:
                            if int(content_length) > self.MAX_DOWNLOAD_SIZE:
                                self.logger.warning(f"Image exceeds download limit: {url}")
                                return None
                        except ValueError:
                            self.logger.warning(f"Invalid Content-Length for image: {url}")

                    chunks = []
                    total_size = 0
                    for chunk in response.iter_bytes():
                        total_size += len(chunk)
                        if total_size > self.MAX_DOWNLOAD_SIZE:
                            self.logger.warning(f"Image exceeds download limit: {url}")
                            return None
                        chunks.append(chunk)
                    return b"".join(chunks)

        except Exception as e:
            self.logger.error(f"Failed to download image from {url}: {e}")
            return None

    def _process_image(self, image_data: bytes, original_url: str) -> Optional[Tuple[str, bytes]]:
        """
        处理图片（压缩、转换格式）

        Args:
            image_data: 原始图片数据
            original_url: 原始 URL

        Returns:
            Tuple[str, bytes]: (文件名, 处理后的图片数据)
        """
        try:
            # 校验魔数 (Magic Bytes)
            if not is_valid_image_header(image_data):
                self.logger.warning(f"Invalid image magic bytes/format: {original_url}")
                return None

            # 打开图片并校验格式与解压像素
            try:
                img = Image.open(io.BytesIO(image_data))
            except (Image.DecompressionBombError, Image.DecompressionBombWarning) as e:
                self.logger.warning(f"Decompression bomb rejected for image {original_url}: {e}")
                return None

            if img.format not in ALLOWED_IMAGE_FORMATS:
                self.logger.warning(f"Disallowed image format '{img.format}': {original_url}")
                return None

            width, height = img.size
            if (width * height) > self.MAX_IMAGE_PIXELS:
                self.logger.warning(
                    f"Image dimensions ({width}x{height} = {width*height} px) exceed MAX_IMAGE_PIXELS ({self.MAX_IMAGE_PIXELS}): {original_url}"
                )
                return None

            # 跳过过小的图片（头像、图标、表情等装饰性小图）
            if width < self.MIN_WIDTH or height < self.MIN_HEIGHT:
                self.logger.debug(f"Skipping small image ({width}x{height}): {original_url}")
                return None

            # 转换为 RGB：对透明/半透明像素，先以白色背景合成
            if img.mode in ('RGBA', 'LA', 'PA') or 'A' in img.mode or 'transparency' in img.info:
                # 先转为 RGBA 保证透明通道完整（避免 mode P 含透明度时直接转 RGB 触发 UserWarning）
                rgba_img = img.convert('RGBA') if img.mode != 'RGBA' else img
                white_bg = Image.new('RGB', rgba_img.size, (255, 255, 255))
                white_bg.paste(rgba_img, mask=rgba_img.split()[3])
                img = white_bg
            elif img.mode != 'RGB':
                img = img.convert('RGB')

            # 调整尺寸
            img = self._resize_image(img)

            # 压缩并转换为 JPEG
            compressed_data = self._compress_image(img)

            # 生成文件名
            filename = self._generate_filename(original_url)

            return (filename, compressed_data)

        except (Image.DecompressionBombError, Image.DecompressionBombWarning) as e:
            self.logger.warning(f"Decompression bomb detected: {e}")
            return None
        except Exception as e:
            self.logger.error(f"Failed to process image: {e}")
            return None

    def _resize_image(
        self,
        img: Image.Image,
        max_width: int = None,
        max_height: int = None,
    ) -> Image.Image:
        """
        调整图片尺寸

        Args:
            img: PIL Image 对象
            max_width: 最大宽度
            max_height: 最大高度

        Returns:
            Image.Image: 调整后的图片
        """
        max_width = max_width if max_width is not None else self.MAX_WIDTH
        max_height = max_height if max_height is not None else self.MAX_HEIGHT

        width, height = img.size

        # 如果尺寸在限制内，不调整
        if width <= max_width and height <= max_height:
            return img

        # 计算缩放比例
        ratio = min(max_width / width, max_height / height)
        new_size = (int(width * ratio), int(height * ratio))

        # 调整尺寸（使用高质量重采样）
        return img.resize(new_size, Image.Resampling.LANCZOS)

    def _compress_image(
        self,
        img: Image.Image,
        max_size_kb: int = None,
        jpeg_quality: int = None,
    ) -> bytes:
        """
        压缩图片

        Args:
            img: PIL Image 对象
            max_size_kb: 最大大小（KB）
            jpeg_quality: JPEG 质量

        Returns:
            bytes: 压缩后的图片数据
        """
        max_size_kb = max_size_kb if max_size_kb is not None else self.MAX_SIZE_KB
        quality = jpeg_quality if jpeg_quality is not None else self.JPEG_QUALITY

        # 逐步降低质量，直到满足大小要求
        while quality >= 20:
            buffer = io.BytesIO()
            img.save(buffer, format='JPEG', quality=quality, optimize=True)
            data = buffer.getvalue()

            # 检查大小
            size_kb = len(data) / 1024
            if size_kb <= max_size_kb:
                return data

            # 降低质量
            quality -= 5

        # 如果仍然太大，逐步缩小尺寸直至满足要求（设置最小边长和迭代上限）
        self.logger.warning("Image still too large after quality reduction, resizing further")
        for _ in range(4):
            width, height = img.size
            new_width = max(1, int(width * 0.7))
            new_height = max(1, int(height * 0.7))
            if new_width < 64 or new_height < 64:
                break
            img = img.resize((new_width, new_height), Image.Resampling.LANCZOS)

            buffer = io.BytesIO()
            img.save(buffer, format='JPEG', quality=25, optimize=True)
            data = buffer.getvalue()
            if len(data) / 1024 <= max_size_kb:
                return data

        return data

    def recompress_jpeg_bytes(
        self,
        data: bytes,
        max_width: int,
        max_height: int,
        max_size_kb: int,
        jpeg_quality: int,
    ) -> bytes:
        """
        基于现有 JPEG 字节数据进行缩放与再压缩。

        Args:
            data: 原始图片字节
            max_width: 最大宽度
            max_height: 最大高度
            max_size_kb: 目标单图上限（KB）
            jpeg_quality: 起始 JPEG 质量

        Returns:
            bytes: 再压缩后的 JPEG 字节（若未变小则保留原图字节）
        """
        img = Image.open(io.BytesIO(data))
        if img.mode != 'RGB':
            img = img.convert('RGB')

        img = self._resize_image(img, max_width=max_width, max_height=max_height)
        new_data = self._compress_image(
            img,
            max_size_kb=max_size_kb,
            jpeg_quality=jpeg_quality,
        )
        return new_data if len(new_data) <= len(data) else data

    def needs_strict_compression(self) -> bool:
        """图片总大小或数量超限时返回 True"""
        with self._lock:
            count = len(self.processed_images)
        total_mb = self.get_total_size_mb()
        return (
            total_mb > self.TRIGGER_TOTAL_MB
            or count > self.TRIGGER_IMAGE_COUNT
        )

    def recompress_all_strict(self, target_total_mb: Optional[float] = None) -> dict:
        """
        用严格参数渐进式重新压缩已处理图片，确保总大小尽量控制在目标上限内。
        不重新下载，直接基于现有 JPEG 再压。

        Args:
            target_total_mb: 目标图片总大小上限（MB），默认使用 TARGET_TOTAL_MB

        Returns:
            dict: {filename: new_bytes}，便于调用方更新引用
        """
        target_mb = self.TARGET_TOTAL_MB if target_total_mb is None else target_total_mb
        mapping = {}
        with self._lock:
            current_list = list(self.processed_images)
            count = max(len(current_list), 1)
            budget_kb_t2 = max(15, min(80, int((target_mb * 1024 * 0.9) / count)))
            budget_kb_t3 = max(10, min(40, int((target_mb * 1024 * 0.85) / count)))

            tiers = [
                (self.STRICT_MAX_WIDTH, self.STRICT_MAX_HEIGHT, self.STRICT_MAX_SIZE_KB, self.STRICT_JPEG_QUALITY, False),
                (640, 960, budget_kb_t2, 45, True),
                (480, 720, budget_kb_t3, 35, True),
            ]

            for tier_idx, (max_w, max_h, max_kb, quality, skip_small) in enumerate(tiers, start=1):
                new_list = []
                for filename, data in current_list:
                    if skip_small and (len(data) / 1024) <= max_kb:
                        new_list.append((filename, data))
                        mapping[filename] = data
                        continue
                    try:
                        new_data = self.recompress_jpeg_bytes(
                            data,
                            max_width=max_w,
                            max_height=max_h,
                            max_size_kb=max_kb,
                            jpeg_quality=quality,
                        )
                        new_list.append((filename, new_data))
                        mapping[filename] = new_data

                        old_kb = len(data) / 1024
                        new_kb = len(new_data) / 1024
                        if new_kb < old_kb:
                            self.logger.info(
                                f"Strict recompress (tier {tier_idx}) {filename}: {old_kb:.1f}KB → {new_kb:.1f}KB"
                            )
                    except Exception as e:
                        self.logger.error(f"Strict recompress failed for {filename}: {e}")
                        new_list.append((filename, data))
                        mapping[filename] = data

                current_list = new_list
                self.processed_images = current_list
                current_total_mb = sum(len(d) for _, d in current_list) / (1024 * 1024)
                if current_total_mb <= target_mb:
                    break
                if tier_idx < len(tiers):
                    self.logger.warning(
                        f"Total images size ({current_total_mb:.2f} MB) still exceeds target "
                        f"({target_mb:.2f} MB) after tier {tier_idx}; applying tighter compression..."
                    )

        self.logger.info(
            f"Strict recompression done. Total images size: {self.get_total_size_mb():.2f} MB"
        )
        return mapping

    def _generate_filename(self, url: str) -> str:
        """
        生成文件名

        Args:
            url: 原始 URL

        Returns:
            str: 文件名
        """
        # 使用 URL 的哈希作为文件名
        import hashlib
        url_hash = hashlib.md5(url.encode('utf-8')).hexdigest()[:12]
        return f"image_{url_hash}.jpg"

    def get_total_size(self) -> int:
        """
        获取所有已处理图片的总大小

        Returns:
            int: 总大小（字节）
        """
        with self._lock:
            return sum(len(data) for _, data in self.processed_images)

    def get_total_size_mb(self) -> float:
        """
        获取所有已处理图片的总大小（MB）

        Returns:
            float: 总大小（MB）
        """
        return self.get_total_size() / (1024 * 1024)

    def clear(self):
        """清除已处理的图片"""
        with self._lock:
            self.processed_images.clear()
