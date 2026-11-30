"""图像处理单测：嗅探、EXIF、PDF 渲染、压缩与 ETag。"""

from __future__ import annotations

import hashlib
import io
from types import SimpleNamespace

import pytest
from PIL import Image

from menu2db import imaging


def test_sniff_kind(make_png, make_pdf):
    png = make_png()
    assert imaging.sniff_kind(png) == "png"
    jpeg = io.BytesIO()
    Image.new("RGB", (20, 20), "white").save(jpeg, "JPEG")
    assert imaging.sniff_kind(jpeg.getvalue()) == "jpeg"
    webp = io.BytesIO()
    Image.new("RGB", (20, 20), "white").save(webp, "WEBP")
    assert imaging.sniff_kind(webp.getvalue()) == "webp"
    assert imaging.sniff_kind(make_pdf()) == "pdf"
    assert imaging.sniff_kind(b"") is None
    assert imaging.sniff_kind(b"hello world") is None


def test_prepare_upload_empty_and_unsupported():
    with pytest.raises(imaging.UploadError, match="空"):
        imaging.prepare_upload(b"", "x.png", max_pdf_pages=5)
    with pytest.raises(imaging.UploadError, match="仅支持"):
        imaging.prepare_upload(b"not-an-image", "x.png", max_pdf_pages=5)


def test_prepare_upload_invalid_image():
    with pytest.raises(imaging.UploadError, match="无法解析图片"):
        imaging.prepare_upload(b"\x89PNG\r\n\x1a\nbad", "x.png", max_pdf_pages=5)


def test_prepare_upload_png_fields(make_png):
    png = make_png()
    pages = imaging.prepare_upload(png, "菜单.png", max_pdf_pages=5)
    assert len(pages) == 1
    page = pages[0]
    assert page.kind == "image"
    assert page.mime == "image/png"
    assert page.original_ext == "png"
    assert (page.width, page.height) == (600, 400)
    assert page.sha256 == hashlib.sha256(png).hexdigest()


def test_prepare_upload_exif_transpose():
    image = Image.new("RGB", (200, 100), "white")
    exif = Image.Exif()
    exif[274] = 6
    buffer = io.BytesIO()
    image.save(buffer, "JPEG", exif=exif)
    page = imaging.prepare_upload(buffer.getvalue(), "rotated.jpg", max_pdf_pages=5)[0]
    assert (page.width, page.height) == (100, 200)


def test_prepare_upload_pdf_pages(make_pdf):
    pages = imaging.prepare_upload(make_pdf(pages=2), "menu.pdf", max_pdf_pages=5)
    assert len(pages) == 2
    assert [page.original_name for page in pages] == ["menu-p1.png", "menu-p2.png"]
    assert all(page.kind == "pdf" for page in pages)
    assert all(page.mime == "image/png" for page in pages)
    assert pages[0].width > 300


def test_prepare_upload_pdf_too_many_pages(make_pdf):
    with pytest.raises(imaging.UploadError) as exc_info:
        imaging.prepare_upload(make_pdf(pages=2), "menu.pdf", max_pdf_pages=1)
    assert exc_info.value.code == "pdf_too_many_pages"
    assert "2 页" in exc_info.value.message


def test_pdf_sniffed_by_content(make_pdf):
    pages = imaging.prepare_upload(make_pdf(), "伪装.png", max_pdf_pages=3)
    assert pages[0].kind == "pdf"


def test_save_prepared_page_compresses_long_edge(make_png, tmp_path):
    page = imaging.prepare_upload(make_png(), "menu.png", max_pdf_pages=5)[0]
    original, processed = imaging.save_prepared_page(page, tmp_path, max_edge=100)
    assert original.suffix == ".png"
    assert processed.suffix == ".jpg"
    assert original.read_bytes() == page.original_bytes
    with Image.open(processed) as resized:
        assert max(resized.size) == 100


def test_read_page_image_etag_stable(make_png, tmp_path):
    page = imaging.prepare_upload(make_png(), "menu.png", max_pdf_pages=5)[0]
    original, processed = imaging.save_prepared_page(page, tmp_path, max_edge=100)
    stub = SimpleNamespace(processed_path=str(processed), original_path=str(original), mime="image/png")
    payload, mime, etag = imaging.read_page_image(stub)
    assert mime == "image/jpeg"
    assert etag.startswith('"') and etag.endswith('"')
    payload2, mime2, etag2 = imaging.read_page_image(stub)
    assert etag == etag2
    assert payload == payload2
    assert mime2 == mime


def test_read_page_image_original_and_scaled(make_png, tmp_path):
    page = imaging.prepare_upload(make_png(), "menu.png", max_pdf_pages=5)[0]
    original, processed = imaging.save_prepared_page(page, tmp_path, max_edge=200)
    stub = SimpleNamespace(processed_path=str(processed), original_path=str(original), mime="image/png")
    payload, mime, _ = imaging.read_page_image(stub, variant="original")
    assert mime == "image/png"
    assert payload == page.original_bytes
    payload, mime, _ = imaging.read_page_image(stub, max_w=64)
    assert mime == "image/jpeg"
    with Image.open(io.BytesIO(payload)) as scaled:
        assert scaled.width == 64


def test_read_page_image_missing_file():
    stub = SimpleNamespace(processed_path="C:/no/such/file.jpg", original_path="", mime="image/jpeg")
    with pytest.raises(imaging.UploadError) as exc_info:
        imaging.read_page_image(stub)
    assert exc_info.value.code == "image_not_found"


def test_batch_dir_remove(tmp_path):
    directory = imaging.batch_dir(tmp_path, 42)
    directory.mkdir(parents=True)
    (directory / "a.png").write_bytes(b"x")
    imaging.remove_batch_dir(tmp_path, 42)
    assert not directory.exists()
    assert len(list((tmp_path / "trash").iterdir())) == 1
    imaging.remove_batch_dir(tmp_path, 99)  # 不存在也不抛错
