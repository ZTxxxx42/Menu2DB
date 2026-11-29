"""识别编排单测：双读合并、模式校验、restructure 复用 raw_ocr。"""

from __future__ import annotations

import json

import pytest

from menu2db import llm, pipeline
from menu2db.config import Settings, get_settings
from menu2db.db import SessionLocal
from menu2db.models import Page
from menu2db.schemas import ExtractionPage, WarningCode


def _page(doc: dict) -> ExtractionPage:
    return ExtractionPage.model_validate(doc)


def _dump(doc: dict) -> str:
    return json.dumps(doc, ensure_ascii=False)


def test_merge_dual_consistent_takes_min_confidence(make_doc, make_row):
    primary = _page(
        make_doc(
            [make_row(1, "宫保鸡丁", category="热菜", price_text="¥38/份", price_kind="fixed", price_min=38, confidence=0.9)],
            categories=[{"name": "热菜", "order": 1}],
        )
    )
    secondary = _page(
        make_doc(
            [make_row(1, "宫保鸡丁", category="热菜", price_text="¥38/份", price_kind="fixed", price_min=38, confidence=0.7)],
            categories=[{"name": "热菜", "order": 1}],
        )
    )
    merged, extra = pipeline.merge_dual_pages(primary, secondary)
    assert merged.rows[0].confidence == 0.7
    assert merged.rows[0].price_min == 38
    assert extra == {}


def test_merge_dual_conflict_uses_text_route_price(make_doc, make_row):
    primary = _page(
        make_doc(
            [make_row(1, "宫保鸡丁", category="热菜", price_text="¥38/份", price_kind="fixed", price_min=38, confidence=0.9)],
            categories=[{"name": "热菜", "order": 1}],
        )
    )
    secondary = _page(
        make_doc(
            [make_row(1, "宫保鸡丁", category="热菜", price_text="¥48/份", price_kind="fixed", price_min=48, confidence=0.8)],
            categories=[{"name": "热菜", "order": 1}],
        )
    )
    merged, extra = pipeline.merge_dual_pages(primary, secondary)
    row = merged.rows[0]
    assert row.price_min == 38
    assert row.confidence == pytest.approx(0.48)
    warning = extra[1][0]
    assert warning[0] == WarningCode.DUAL_READ_CONFLICT.value
    assert "¥38/份" in warning[1]
    assert "¥48/份" in warning[1]


def test_merge_dual_single_row_both_directions(make_doc, make_row):
    primary = _page(
        make_doc(
            [make_row(1, "宫保鸡丁", category="热菜", price_text="¥38/份", price_kind="fixed", price_min=38, confidence=0.9)],
            categories=[{"name": "热菜", "order": 1}],
        )
    )
    secondary = _page(
        make_doc(
            [make_row(1, "拍黄瓜", category="凉菜", price_text="12元", price_kind="fixed", price_min=12, confidence=0.8)],
            categories=[{"name": "凉菜", "order": 1}],
        )
    )
    merged, extra = pipeline.merge_dual_pages(primary, secondary)
    assert [row.name for row in merged.rows] == ["宫保鸡丁", "拍黄瓜"]
    assert "仅 OCR+文本模型" in extra[1][0][1]
    assert "仅视觉模型" in extra[2][0][1]


def test_merge_dual_spec_mismatch_does_not_pair(make_doc, make_row):
    primary = _page(
        make_doc(
            [make_row(1, "宫保鸡丁", spec="大份", category="热菜", price_text="¥38/份", price_kind="fixed", price_min=38, confidence=0.9)],
            categories=[{"name": "热菜", "order": 1}],
        )
    )
    secondary = _page(
        make_doc(
            [make_row(1, "宫保鸡丁", spec="小份", category="热菜", price_text="¥28/份", price_kind="fixed", price_min=28, confidence=0.9)],
            categories=[{"name": "热菜", "order": 1}],
        )
    )
    merged, extra = pipeline.merge_dual_pages(primary, secondary)
    assert len(merged.rows) == 2
    assert [row.row_index for row in merged.rows] == [1, 2]
    assert all(item[0] == WarningCode.DUAL_READ_SINGLE.value for value in extra.values() for item in value)


def test_merge_dual_name_fallback_when_one_spec_missing(make_doc, make_row):
    primary = _page(
        make_doc(
            [make_row(1, "宫保鸡丁", category="热菜", price_text="¥38/份", price_kind="fixed", price_min=38, confidence=0.9)],
            categories=[{"name": "热菜", "order": 1}],
        )
    )
    secondary = _page(
        make_doc(
            [make_row(1, "宫保鸡丁", spec="大份", category="热菜", price_text="¥38/份", price_kind="fixed", price_min=38, confidence=0.8)],
            categories=[{"name": "热菜", "order": 1}],
        )
    )
    merged, extra = pipeline.merge_dual_pages(primary, secondary)
    assert len(merged.rows) == 1
    assert extra == {}


def test_merge_dual_categories_deduped_and_page_warnings(make_doc, make_row):
    primary = _page(
        make_doc(
            [make_row(1, "宫保鸡丁", category="热菜", price_text="¥38/份", price_kind="fixed", price_min=38, confidence=0.9)],
            categories=[{"name": "热菜", "order": 1}],
            page_warnings=["unreadable"],
        )
    )
    secondary = _page(
        make_doc(
            [make_row(1, "宫保鸡丁", category="热炒", price_text="¥38/份", price_kind="fixed", price_min=38, confidence=0.9)],
            categories=[{"name": "热炒", "order": 1}, {"name": "饮品", "order": 2}],
            page_warnings=["unreadable", "blurry_region"],
        )
    )
    merged, _ = pipeline.merge_dual_pages(primary, secondary)
    assert [category.name for category in merged.categories] == ["热菜", "饮料"]
    assert merged.page_warnings == [WarningCode.UNREADABLE, WarningCode.BLURRY_REGION]


@pytest.mark.parametrize(
    "mode,expected",
    [("ocr_llm", "ocr_llm"), ("VLM", "vlm"), (" Dual ", "dual"), ("bogus", None), (None, None)],
)
def test_normalize_extract_mode(mode, expected):
    assert pipeline.normalize_extract_mode(mode) == expected


def test_mode_requires_vision():
    assert pipeline.mode_requires_vision("ocr_llm") is False
    assert pipeline.mode_requires_vision("vlm") is True
    assert pipeline.mode_requires_vision("dual") is True


def test_invalid_extract_mode_before_db():
    settings = get_settings()
    with pytest.raises(pipeline.InvalidExtractMode):
        pipeline.start_recognition(999999, mode="bogus", settings=settings)


def test_vision_not_supported(stored_batch, tmp_path):
    batch_id, _ = stored_batch()
    settings = Settings(
        data_dir=tmp_path,
        llm_provider="deepseek",
        llm_model="deepseek-v4-pro",
        llm_base_url="https://api.deepseek.com",
        llm_api_key="sk-x",
    )
    assert llm.supports_vision("deepseek", "deepseek-v4-pro") is False
    with pytest.raises(pipeline.VisionNotSupported) as exc_info:
        pipeline.start_recognition(batch_id, mode="vlm", settings=settings)
    assert exc_info.value.code == "vision_not_supported"


class _BombOcr:
    name = "bomb"

    def ocr_image(self, path):
        raise AssertionError("restructure 不应再次调用 OCR")

    def close(self):
        pass


def test_restructure_reuses_raw_ocr_without_ocr_provider(stored_batch, monkeypatch, tmp_path, make_doc, make_row):
    raw_ocr = _dump({"width": 600, "height": 400, "text_lines": [{"text": "宫保鸡丁 38元"}]})
    batch_id, page_id = stored_batch(raw_ocr=raw_ocr)
    fixture = make_doc(
        [make_row(1, "宫保鸡丁", category="热菜", price_text="¥39/份", price_kind="fixed", price_min=39, confidence=0.9)],
        categories=[{"name": "热菜", "order": 1}],
    )
    monkeypatch.setenv("FAKE_LLM_FIXTURE", _dump(fixture))
    monkeypatch.setenv("FAKE_OCR_FIXTURE", _dump({"text": "不应被读取"}))
    pipeline._ocr_provider = _BombOcr()
    job = pipeline.start_restructure(batch_id, settings=get_settings())
    assert job.status == "done"
    with SessionLocal() as session:
        page = session.get(Page, page_id)
        assert page.status == "ok"
        assert page.raw_ocr == raw_ocr
        assert json.loads(page.raw_json)["rows"][0]["price_min"] == "39"
    from menu2db.models import DraftItem
    with SessionLocal() as session:
        count = session.query(DraftItem).filter(DraftItem.page_id == page_id).count()
        assert count == 1
    # 行已重建，不再调用 OCR


def test_restructure_missing_raw_ocr_raises(stored_batch):
    batch_id, _ = stored_batch(raw_ocr=None)
    with pytest.raises(pipeline.NoOcrData):
        pipeline.start_restructure(batch_id, settings=get_settings())


def test_restructure_vlm_batch_raises(stored_batch):
    batch_id, _ = stored_batch(raw_ocr=_dump({"text": "x"}), extract_mode="vlm")
    with pytest.raises(pipeline.NoOcrData, match="视觉直读"):
        pipeline.start_restructure(batch_id, settings=get_settings())


def test_start_recognition_confirmed_batch_raises(stored_batch):
    batch_id, _ = stored_batch(batch_status="confirmed")
    with pytest.raises(pipeline.BatchConfirmed):
        pipeline.start_recognition(batch_id, settings=get_settings())


def test_start_recognition_invalid_page_ids(stored_batch):
    batch_id, _ = stored_batch()
    with pytest.raises(pipeline.BadRequest) as exc_info:
        pipeline.start_recognition(batch_id, page_ids=[999999], settings=get_settings())
    assert exc_info.value.details["page_ids"] == [999999]


def test_job_registry_conflict_and_done():
    registry = pipeline.JobRegistry()
    job = registry.start(1, [11, 12])
    assert job.status == "running"
    with pytest.raises(pipeline.JobRunning):
        registry.start(1, [13])
    assert registry.page_done(1, 11, False) is False
    assert registry.page_done(1, 12, True) is True
    assert registry.get(1)["status"] == "done"
    assert registry.get(1)["errors"] == 1
    registry.discard(1)
    assert registry.get(1) is None


def test_recognition_failure_marks_page_failed(stored_batch, monkeypatch, make_doc, make_row):
    batch_id, page_id = stored_batch()
    monkeypatch.setenv("FAKE_OCR_FIXTURE", _dump({"text_lines": [{"text": "宫保鸡丁 38元"}]}))
    monkeypatch.setenv("FAKE_LLM_TEXT_ERROR", "文本模型失败")
    job = pipeline.start_recognition(batch_id, settings=get_settings())
    assert job.status == "done"
    assert job.errors == 1
    with SessionLocal() as session:
        page = session.get(Page, page_id)
        assert page.status == "failed"
        assert "文本模型失败" in (page.error or "")
        batch = session.get(pipeline.Batch, batch_id)
        assert batch.status == "ready"
