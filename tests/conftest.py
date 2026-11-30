"""pytest 公共夹具：一次性数据库、离网 provider、上传素材生成。

db.py 在 import 时会按环境变量创建全局引擎，所以这里必须先设置环境变量，
再导入任何 menu2db 模块。
"""

from __future__ import annotations

import copy
import hashlib
import io
import json
import os
import shutil
import tempfile
import uuid
from functools import lru_cache
from pathlib import Path

_TMP_ROOT = Path(tempfile.mkdtemp(prefix="menu2db-tests-"))
_DATA_DIR = _TMP_ROOT / "data"
_DB_FILE = _TMP_ROOT / "menu2db-test.db"
_SETTINGS_FILE = _DATA_DIR / "llm_settings.json"
_OCR_SETTINGS_FILE = _DATA_DIR / "ocr_settings.json"

os.environ.update(
    {
        "DATABASE_URL": f"sqlite:///{_DB_FILE.as_posix()}",
        "DATA_DIR": str(_DATA_DIR),
        "OCR_MODE": "fake",
        "LLM_PROVIDER": "fake",
        "RECOGNITION_MODE": "inline",
        "OCR_DISABLE_MKLDNN": "true",
    }
)
_FAKE_ENV_KEYS = (
    "FAKE_OCR_FIXTURE",
    "FAKE_OCR_ERROR",
    "FAKE_OCR_DELAY",
    "FAKE_LLM_FIXTURE",
    "FAKE_LLM_VISION_FIXTURE",
    "FAKE_LLM_ERROR",
    "FAKE_LLM_TEXT_ERROR",
    "FAKE_LLM_VISION_ERROR",
    "FAKE_LLM_DELAY",
)
for _key in _FAKE_ENV_KEYS:
    os.environ.pop(_key, None)

import pytest
from fastapi.testclient import TestClient
from PIL import Image, ImageDraw, ImageFont

from menu2db import pipeline
from menu2db.api import app
from menu2db.db import Base, SessionLocal, engine
from menu2db.models import Batch, Page

_FONT_CANDIDATES = (
    "C:/Windows/Fonts/msyh.ttc",
    "C:/Windows/Fonts/msyhbd.ttc",
    "C:/Windows/Fonts/simhei.ttf",
    "C:/Windows/Fonts/arial.ttf",
)


@lru_cache(maxsize=4)
def _load_font(size: int):
    for candidate in _FONT_CANDIDATES:
        path = Path(candidate)
        if path.is_file():
            try:
                return ImageFont.truetype(str(path), size)
            except OSError:
                continue
    return ImageFont.load_default()


def dump_fixture(value: object) -> str:
    return json.dumps(value, ensure_ascii=False)


def reset_ocr_provider() -> None:
    """FakeOcrProvider 在首次使用时被缓存，切换 FAKE_OCR_* 后需要重置。"""
    old = pipeline._ocr_provider
    pipeline._ocr_provider = None
    if old is not None:
        try:
            old.close()
        except Exception:  # noqa: BLE001, S110 - 清理旧 provider 不应影响测试
            pass


def clear_jobs() -> None:
    for batch_id in list(pipeline.registry._jobs):
        pipeline.registry.discard(batch_id)


def png_bytes(text: str = "宫保鸡丁 38元/份", size: tuple[int, int] = (600, 400)) -> bytes:
    image = Image.new("RGB", size, "white")
    draw = ImageDraw.Draw(image)
    draw.text((20, 20), text, fill=(20, 20, 20), font=_load_font(24))
    draw.line((20, 80, size[0] - 20, 80), fill=(80, 80, 80), width=2)
    draw.text((20, 100), "38元/份  48元", fill=(20, 20, 20), font=_load_font(20))
    buffer = io.BytesIO()
    image.save(buffer, "PNG")
    return buffer.getvalue()


def pdf_bytes(pages: int = 1, size: tuple[int, int] = (300, 400)) -> bytes:
    rendered = []
    for index in range(pages):
        image = Image.new("RGB", size, "white")
        ImageDraw.Draw(image).text((20, 20), f"第 {index + 1} 页 38元", fill="black", font=_load_font(20))
        rendered.append(image)
    buffer = io.BytesIO()
    first, rest = rendered[0], rendered[1:]
    if rest:
        first.save(buffer, "PDF", save_all=True, append_images=rest)
    else:
        first.save(buffer, "PDF")
    return buffer.getvalue()


def extraction_row(
    index: int,
    name: str,
    *,
    category: str | None = None,
    spec: str | None = None,
    price_text: str | None = None,
    price_kind: str = "unknown",
    price_min: object = None,
    price_max: object = None,
    confidence: float | None = None,
    unit: str | None = None,
    warnings: list[str] | None = None,
    description: str | None = None,
    extra: dict | None = None,
    bbox: dict | None = None,
) -> dict:
    return {
        "row_index": index,
        "category": category,
        "name": name,
        "spec": spec,
        "price_text": price_text,
        "price_kind": price_kind,
        "price_min": price_min,
        "price_max": price_max,
        "currency": "CNY",
        "unit": unit,
        "description": description or "",
        "extra": extra or {},
        "confidence": confidence,
        "warnings": list(warnings or []),
        "bbox": bbox,
    }


def extraction_doc(
    rows: list[dict],
    *,
    categories: list[dict] | None = None,
    page_index: int = 1,
    kind: str = "price_list",
    page_warnings: list[str] | None = None,
) -> dict:
    return {
        "schema_version": "1.0",
        "page": {"index": page_index, "kind": kind, "language": "zh-CN", "notes": ""},
        "categories": list(categories or []),
        "rows": rows,
        "page_warnings": list(page_warnings or []),
    }


OCR_FIXTURE = {
    "width": 600,
    "height": 400,
    "text_lines": [
        {"text": "宫保鸡丁", "confidence": 0.95, "bbox": [10, 20, 160, 40]},
        {"text": "¥38/份", "confidence": 0.92, "bbox": [400, 20, 500, 40]},
        {"text": "水煮鱼 48元", "confidence": 0.9},
    ],
}

STANDARD_EXTRACTION = extraction_doc(
    [
        extraction_row(
            1, "宫保鸡丁", category="热炒", price_text="¥38/份", price_kind="fixed",
            price_min=38, confidence=0.93, unit="份",
        ),
        extraction_row(
            2, "水煮鱼", category="热炒", price_text="48元", price_kind="fixed",
            price_min=48, confidence=0.9,
        ),
        extraction_row(
            3, "米饭", category="主食", price_text="2元", price_kind="fixed",
            price_min=2, confidence=0.95,
        ),
        extraction_row(
            4, "时令菜", category="热炒", price_text="38/48", price_kind="unknown",
            confidence=0.7,
        ),
    ],
    categories=[{"name": "热炒", "order": 1}, {"name": "主食", "order": 2}],
)

CLEAN_EXTRACTION = extraction_doc(
    [
        extraction_row(
            1, "宫保鸡丁", category="热菜", price_text="¥38/份", price_kind="fixed",
            price_min=38, confidence=0.93, unit="份",
        ),
        extraction_row(
            2, "水煮鱼", category="热菜", price_text="48元", price_kind="fixed",
            price_min=48, confidence=0.9,
        ),
    ],
    categories=[{"name": "热菜", "order": 1}],
)

DUAL_CONFLICT_EXTRACTION = extraction_doc(
    [
        extraction_row(
            1, "宫保鸡丁", category="热菜", price_text="¥42/份", price_kind="fixed",
            price_min=42, confidence=0.9, unit="份",
        ),
        extraction_row(
            2, "水煮鱼", category="热菜", price_text="48元", price_kind="fixed",
            price_min=48, confidence=0.9,
        ),
    ],
    categories=[{"name": "热菜", "order": 1}],
)

DUAL_PARTIAL_EXTRACTION = extraction_doc(
    [
        extraction_row(
            1, "宫保鸡丁", category="热菜", price_text="¥38/份", price_kind="fixed",
            price_min=38, confidence=0.93, unit="份",
        ),
    ],
    categories=[{"name": "热菜", "order": 1}],
)

DUAL_EXTRA_ROW_EXTRACTION = extraction_doc(
    [
        extraction_row(
            1, "宫保鸡丁", category="热菜", price_text="¥38/份", price_kind="fixed",
            price_min=38, confidence=0.93, unit="份",
        ),
        extraction_row(
            2, "水煮鱼", category="热菜", price_text="48元", price_kind="fixed",
            price_min=48, confidence=0.9,
        ),
        extraction_row(
            3, "拍黄瓜", category="凉菜", price_text="12元", price_kind="fixed",
            price_min=12, confidence=0.88,
        ),
    ],
    categories=[{"name": "热菜", "order": 1}, {"name": "凉菜", "order": 2}],
)

VLM_EXTRACTION = extraction_doc(
    [
        extraction_row(
            1, "宫保鸡丁", category="热菜", price_text="¥38/份", price_kind="fixed",
            price_min=38, confidence=0.91, unit="份",
        ),
        extraction_row(
            2, "水煮鱼", category="热菜", price_text="48元", price_kind="fixed",
            price_min=48, confidence=0.88,
        ),
    ],
    categories=[{"name": "热菜", "order": 1}],
)


def pytest_sessionfinish(session: pytest.Session, exitstatus: int) -> None:
    try:
        engine.dispose()
    except Exception:  # noqa: BLE001, S110
        pass
    shutil.rmtree(_TMP_ROOT, ignore_errors=True)


@pytest.fixture(autouse=True)
def isolated_state():
    """每个用例前重建表、清理任务/设置文件，保证不依赖执行顺序。"""
    reset_ocr_provider()
    clear_jobs()
    _SETTINGS_FILE.unlink(missing_ok=True)
    _OCR_SETTINGS_FILE.unlink(missing_ok=True)
    Base.metadata.drop_all(bind=engine)
    Base.metadata.create_all(bind=engine)
    yield
    _SETTINGS_FILE.unlink(missing_ok=True)
    _OCR_SETTINGS_FILE.unlink(missing_ok=True)
    reset_ocr_provider()
    clear_jobs()


@pytest.fixture
def client(isolated_state):
    with TestClient(app) as test_client:
        yield test_client


@pytest.fixture
def db_session():
    with SessionLocal() as session:
        yield session


@pytest.fixture
def data_dir() -> Path:
    return _DATA_DIR


@pytest.fixture
def make_png():
    return png_bytes


@pytest.fixture
def make_pdf():
    return pdf_bytes


@pytest.fixture
def make_row():
    return extraction_row


@pytest.fixture
def make_doc():
    return extraction_doc


@pytest.fixture
def standard_extraction():
    return copy.deepcopy(STANDARD_EXTRACTION)


@pytest.fixture
def clean_extraction():
    return copy.deepcopy(CLEAN_EXTRACTION)


@pytest.fixture
def vlm_extraction():
    return copy.deepcopy(VLM_EXTRACTION)


@pytest.fixture
def dual_conflict_extraction():
    return copy.deepcopy(DUAL_CONFLICT_EXTRACTION)


@pytest.fixture
def dual_partial_extraction():
    return copy.deepcopy(DUAL_PARTIAL_EXTRACTION)


@pytest.fixture
def dual_extra_row_extraction():
    return copy.deepcopy(DUAL_EXTRA_ROW_EXTRACTION)


@pytest.fixture
def ocr_fixture():
    return copy.deepcopy(OCR_FIXTURE)


@pytest.fixture
def reset_ocr():
    return reset_ocr_provider


@pytest.fixture
def upload(client):
    def _upload(
        *,
        name: str = "menu.png",
        data: bytes | None = None,
        files: list | None = None,
        title: str | None = "测试价目表",
        extract_mode: str | None = None,
        field: str = "files",
    ):
        if files is None:
            payload = [(field, (name, png_bytes() if data is None else data, "image/png"))]
        else:
            payload = files
        form: dict[str, str] = {}
        if title is not None:
            form["title"] = title
        if extract_mode is not None:
            form["extract_mode"] = extract_mode
        return client.post("/api/batches", files=payload, data=form)

    return _upload


@pytest.fixture
def make_batch(client, monkeypatch, upload):
    """上传一页并（默认）触发 inline 识别，返回 (batch_id, page_id)。"""

    def _make(
        *,
        text_fixture: dict | None = None,
        vision_fixture: dict | None = None,
        ocr_fixture: dict | None = None,
        mode: str | None = None,
        recognize: bool = True,
        title: str | None = "测试价目表",
        name: str = "menu.png",
    ):
        if ocr_fixture is not None:
            monkeypatch.setenv("FAKE_OCR_FIXTURE", dump_fixture(ocr_fixture))
        if text_fixture is not None:
            monkeypatch.setenv("FAKE_LLM_FIXTURE", dump_fixture(text_fixture))
        if vision_fixture is not None:
            monkeypatch.setenv("FAKE_LLM_VISION_FIXTURE", dump_fixture(vision_fixture))
        reset_ocr_provider()
        response = upload(name=name, title=title, extract_mode=mode)
        assert response.status_code == 201, response.text
        body = response.json()
        batch_id = body["batch"]["id"]
        page_id = body["pages"][0]["id"]
        if recognize:
            result = client.post(f"/api/batches/{batch_id}/recognize")
            assert result.status_code == 202, result.text
        return batch_id, page_id

    return _make


@pytest.fixture
def stored_batch(db_session, tmp_path):
    """绕过上传接口，直接写入批次与页（供 pipeline 单测使用）。"""

    def _make(
        *,
        raw_ocr: str | None = None,
        extract_mode: str = "ocr_llm",
        batch_status: str = "draft",
        page_status: str = "pending",
        with_image: bool = True,
    ):
        image = png_bytes()
        image_path = tmp_path / f"page-{uuid.uuid4().hex}.png"
        image_path.write_bytes(image)
        batch = Batch(
            title="手工批次",
            status=batch_status,
            source_kind="images",
            page_count=1,
            extract_mode=extract_mode,
        )
        db_session.add(batch)
        db_session.flush()
        page = Page(
            batch_id=batch.id,
            idx=1,
            original_name="page.png",
            original_path=str(image_path) if with_image else "",
            processed_path=str(image_path) if with_image else "",
            mime="image/png",
            width=600,
            height=400,
            sha256=hashlib.sha256(image).hexdigest(),
            status=page_status,
            raw_ocr=raw_ocr,
            extract_mode=extract_mode,
        )
        db_session.add(page)
        db_session.commit()
        return batch.id, page.id

    return _make
