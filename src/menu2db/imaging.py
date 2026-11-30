"""上传图像处理：内容嗅探、EXIF 转正、PDF 渲染、压缩落盘、内存缩放与 ETag。"""

from __future__ import annotations

import hashlib
import io
import logging
from dataclasses import dataclass
from pathlib import Path
from uuid import uuid4

import pypdfium2 as pdfium
from PIL import Image, ImageOps

from .config import get_settings

logger = logging.getLogger(__name__)

# 防止解压炸弹：超过约 8000 万像素直接拒绝
Image.MAX_IMAGE_PIXELS = 80_000_000

PDF_RENDER_DPI = 200
PROCESSED_JPEG_QUALITY = 85
_MIME_BY_KIND = {
    "png": "image/png",
    "jpeg": "image/jpeg",
    "webp": "image/webp",
    "pdf": "application/pdf",
}
_EXT_BY_KIND = {"png": "png", "jpeg": "jpg", "webp": "webp", "pdf": "pdf"}


class UploadError(Exception):
    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


@dataclass(frozen=True)
class PreparedPage:
    original_name: str
    kind: str  # image | pdf
    mime: str
    width: int
    height: int
    original_bytes: bytes
    original_ext: str
    sha256: str


def sniff_kind(data: bytes) -> str | None:
    """按文件内容嗅探，不信任客户端 Content-Type / 扩展名。"""
    if not data:
        return None
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "png"
    if data.startswith(b"\xff\xd8\xff"):
        return "jpeg"
    if len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "webp"
    if b"%PDF-" in data[:1024]:
        return "pdf"
    return None


def _sniff_mime(data: bytes) -> str | None:
    kind = sniff_kind(data)
    return _MIME_BY_KIND.get(kind) if kind else None


def _to_rgb(image: Image.Image) -> Image.Image:
    """透明背景铺白，其余转 RGB；始终返回可安全修改的副本。"""
    if image.mode == "RGB":
        return image.copy()
    if image.mode in ("RGBA", "LA") or (image.mode == "P" and "transparency" in image.info):
        rgba = image.convert("RGBA")
        background = Image.new("RGB", rgba.size, (255, 255, 255))
        background.paste(rgba, mask=rgba.getchannel("A"))
        return background
    return image.convert("RGB")


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _truncate_name(name: str) -> str:
    cleaned = name.strip() or "未命名"
    return cleaned[:255]


def prepare_upload(data: bytes, original_name: str, *, max_pdf_pages: int) -> list[PreparedPage]:
    """校验并按页准备上传内容；图片 1 页，PDF 每页渲染成一张图。"""
    if not data:
        raise UploadError("empty_file", "文件内容为空")
    kind = sniff_kind(data)
    if kind is None:
        raise UploadError("unsupported_file_type", "仅支持 PNG / JPEG / WebP 图片或 PDF 文件")
    name = _truncate_name(original_name)
    if kind == "pdf":
        return _prepare_pdf(data, name, max_pdf_pages=max_pdf_pages)
    return [_prepare_image(data, name, kind)]


def _prepare_image(data: bytes, original_name: str, kind: str) -> PreparedPage:
    try:
        with Image.open(io.BytesIO(data)) as image:
            image.load()
            upright = ImageOps.exif_transpose(image)
            rgb = _to_rgb(upright)
            width, height = rgb.size
    except Exception as exc:
        raise UploadError("invalid_image", f"无法解析图片：{exc}") from exc
    return PreparedPage(
        original_name=original_name,
        kind="image",
        mime=_MIME_BY_KIND[kind],
        width=width,
        height=height,
        original_bytes=data,
        original_ext=_EXT_BY_KIND[kind],
        sha256=_sha256(data),
    )


def _prepare_pdf(data: bytes, original_name: str, *, max_pdf_pages: int) -> list[PreparedPage]:
    try:
        document = pdfium.PdfDocument(data)
    except Exception as exc:
        raise UploadError("invalid_pdf", f"无法打开 PDF：{exc}") from exc

    prepared: list[PreparedPage] = []
    try:
        count = len(document)
        if count == 0:
            raise UploadError("invalid_pdf", "PDF 没有可渲染的页面")
        if count > max_pdf_pages:
            raise UploadError(
                "pdf_too_many_pages",
                f"PDF 共 {count} 页，超过上限 {max_pdf_pages} 页，请拆分后再上传",
            )
        stem = Path(original_name).stem or "pdf"
        scale = PDF_RENDER_DPI / 72
        for index in range(count):
            try:
                pdf_page = document[index]
                try:
                    bitmap = pdf_page.render(scale=scale)
                    try:
                        rendered = bitmap.to_pil()
                    finally:
                        bitmap.close()
                finally:
                    pdf_page.close()
                rgb = _to_rgb(rendered)
                buffer = io.BytesIO()
                rgb.save(buffer, "PNG", optimize=False)
            except UploadError:
                raise
            except Exception as exc:
                raise UploadError("invalid_pdf", f"渲染 PDF 第 {index + 1} 页失败：{exc}") from exc
            raw = buffer.getvalue()
            prepared.append(
                PreparedPage(
                    original_name=_truncate_name(f"{stem}-p{index + 1}.png"),
                    kind="pdf",
                    mime="image/png",
                    width=rgb.size[0],
                    height=rgb.size[1],
                    original_bytes=raw,
                    original_ext="png",
                    sha256=_sha256(raw),
                )
            )
    finally:
        document.close()
    return prepared


def batch_dir(data_dir: str | Path, batch_id: int) -> Path:
    return Path(data_dir) / "batches" / str(batch_id)


def remove_batch_dir(data_dir: str | Path, batch_id: int) -> None:
    """把批次目录移入 trash；不在请求线程里递归删除文件。

    Windows 上递归删除大量压缩图片偶尔会触发底层驱动/杀软问题，
    连宿主 Python 进程都会被终止。改名是原子的，服务可继续运行。
    """
    directory = batch_dir(data_dir, batch_id)
    if not directory.exists():
        return
    trash = Path(data_dir) / "trash"
    try:
        trash.mkdir(parents=True, exist_ok=True)
        directory.replace(trash / f"{batch_id}-{uuid4().hex}")
    except OSError:
        logger.warning("清理批次目录失败：%s", directory, exc_info=True)


def _encode_jpeg(image: Image.Image, max_edge: int, quality: int = PROCESSED_JPEG_QUALITY) -> bytes:
    working = image.copy()
    if max_edge > 0 and (working.width > max_edge or working.height > max_edge):
        working.thumbnail((max_edge, max_edge), Image.Resampling.LANCZOS)
    buffer = io.BytesIO()
    working.save(buffer, "JPEG", quality=quality, optimize=True)
    return buffer.getvalue()


def save_prepared_page(
    prepared: PreparedPage,
    directory: str | Path,
    *,
    max_edge: int | None = None,
) -> tuple[Path, Path]:
    """原图原样落盘（UUID 命名），另存一份转正/压缩后的 JPEG 供 OCR 与校对。"""
    target = Path(directory)
    target.mkdir(parents=True, exist_ok=True)
    edge = max_edge if max_edge is not None else int(get_settings().llm_image_max_edge)

    original_path = target / f"{uuid4().hex}.{prepared.original_ext}"
    original_path.write_bytes(prepared.original_bytes)

    with Image.open(io.BytesIO(prepared.original_bytes)) as image:
        image.load()
        rgb = _to_rgb(ImageOps.exif_transpose(image))
        processed = _encode_jpeg(rgb, edge)
    processed_path = target / f"{uuid4().hex}.jpg"
    processed_path.write_bytes(processed)
    return original_path, processed_path


def read_page_image(
    page,
    *,
    variant: str = "processed",
    max_w: int | None = None,
) -> tuple[bytes, str, str]:
    """读取页面图像并（可选）按 max_w 内存缩放，返回 (bytes, mime, ETag)。"""
    path_value = page.processed_path if variant == "processed" else page.original_path
    if not path_value:
        raise UploadError("image_not_found", "图片文件不存在，可能已被清理")
    path = Path(path_value)
    if not path.is_file():
        raise UploadError("image_not_found", "图片文件不存在，可能已被清理")

    raw = path.read_bytes()
    if max_w is None or max_w <= 0:
        payload = raw
        mime = _sniff_mime(raw) or page.mime or "application/octet-stream"
    else:
        try:
            with Image.open(io.BytesIO(raw)) as image:
                image.load()
                rgb = _to_rgb(ImageOps.exif_transpose(image))
                payload = _encode_jpeg(rgb, max_w, quality=PROCESSED_JPEG_QUALITY)
        except Exception as exc:
            raise UploadError("image_invalid", f"无法读取图片：{exc}") from exc
        mime = "image/jpeg"

    etag = f'"{hashlib.sha256(payload).hexdigest()[:32]}"'
    return payload, mime, etag
