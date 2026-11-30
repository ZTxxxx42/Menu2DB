"""提取契约严格性与金额工具单测。"""

from __future__ import annotations

from decimal import Decimal

import pytest
from pydantic import ValidationError

from menu2db.schemas import (
    DraftItemPatch,
    ExtractionPage,
    cents_to_yuan,
    format_yuan,
    to_decimal,
    yuan_to_cents,
)


def _legal_doc() -> dict:
    return {
        "schema_version": "1.0",
        "page": {"index": 1, "kind": "price_list", "language": "zh-CN", "notes": ""},
        "categories": [{"name": "热菜", "order": 1}],
        "rows": [
            {
                "row_index": 1,
                "category": "热菜",
                "name": "宫保鸡丁",
                "spec": "大份",
                "price_text": "¥38/份",
                "price_kind": "fixed",
                "price_min": 38,
                "price_max": None,
                "currency": "CNY",
                "unit": "份",
                "description": "",
                "extra": {"条码": "A1"},
                "confidence": 0.93,
                "warnings": ["merged_cell"],
                "bbox": {"x": 0.05, "y": 0.12, "w": 0.4, "h": 0.05},
            }
        ],
        "page_warnings": [],
    }


def test_legal_contract_passes():
    page = ExtractionPage.model_validate(_legal_doc())
    assert page.schema_version == "1.0"
    assert page.rows[0].price_min == Decimal(38)
    assert page.rows[0].extra == {"条码": "A1"}


def test_page_level_warnings_are_merged():
    doc = _legal_doc()
    doc["page"]["warnings"] = ["unreadable"]
    page = ExtractionPage.model_validate(doc)
    assert [warning.value for warning in page.page_warnings] == ["unreadable"]


def _patch(doc: dict, **kwargs):
    changed = dict(doc)
    changed.update(kwargs)
    return changed


def test_missing_name_rejected():
    row = _legal_doc()["rows"][0]
    row = {key: value for key, value in row.items() if key != "name"}
    doc = _patch(_legal_doc(), rows=[row])
    with pytest.raises(ValidationError):
        ExtractionPage.model_validate(doc)


def test_invalid_price_kind_rejected():
    row = _patch(_legal_doc()["rows"][0], price_kind="discount")
    with pytest.raises(ValidationError):
        ExtractionPage.model_validate(_patch(_legal_doc(), rows=[row]))


def test_extra_field_rejected():
    row = _patch(_legal_doc()["rows"][0], extra_field=1)
    with pytest.raises(ValidationError):
        ExtractionPage.model_validate(_patch(_legal_doc(), rows=[row]))
    with pytest.raises(ValidationError):
        ExtractionPage.model_validate(_patch(_legal_doc(), unexpected="x"))


@pytest.mark.parametrize("confidence", [1.01, -0.01, "high"])
def test_confidence_out_of_range_rejected(confidence):
    row = _patch(_legal_doc()["rows"][0], confidence=confidence)
    with pytest.raises(ValidationError):
        ExtractionPage.model_validate(_patch(_legal_doc(), rows=[row]))


@pytest.mark.parametrize(
    "bbox",
    [
        {"x": 0.1, "y": 0.1, "w": 0, "h": 0.1},
        {"x": -0.1, "y": 0.1, "w": 0.1, "h": 0.1},
        {"x": 0.1, "y": 0.1, "w": 0.1, "h": 0.1, "z": 1},
    ],
)
def test_invalid_bbox_rejected(bbox):
    row = _patch(_legal_doc()["rows"][0], bbox=bbox)
    with pytest.raises(ValidationError):
        ExtractionPage.model_validate(_patch(_legal_doc(), rows=[row]))


def test_invalid_schema_version_and_page_kind_rejected():
    with pytest.raises(ValidationError):
        ExtractionPage.model_validate(_patch(_legal_doc(), schema_version="2.0"))
    page = _patch(_legal_doc(), page={"index": 1, "kind": "song_list", "language": "zh-CN", "notes": ""})
    with pytest.raises(ValidationError):
        ExtractionPage.model_validate(page)


def test_invalid_warning_code_rejected():
    row = _patch(_legal_doc()["rows"][0], warnings=["made_up"])
    with pytest.raises(ValidationError):
        ExtractionPage.model_validate(_patch(_legal_doc(), rows=[row]))


def test_price_must_be_finite_and_bounded():
    row = _patch(_legal_doc()["rows"][0], price_min="Infinity")
    with pytest.raises(ValidationError):
        ExtractionPage.model_validate(_patch(_legal_doc(), rows=[row]))
    row = _patch(_legal_doc()["rows"][0], price_min=Decimal(1000000001))
    with pytest.raises(ValidationError):
        ExtractionPage.model_validate(_patch(_legal_doc(), rows=[row]))


@pytest.mark.parametrize(
    "value,cents",
    [
        ("38", 3800),
        (38, 3800),
        (38.5, 3850),
        ("38.005", 3801),
        ("2.675", 268),
        (1.005, 101),
        (0.1 + 0.2, 30),
        ("1,288", 128800),
        (Decimal("38.50"), 3850),
    ],
)
def test_yuan_to_cents_half_up_without_float_error(value, cents):
    assert yuan_to_cents(value) == cents


def test_to_decimal_rejects_bool():
    with pytest.raises(TypeError, match="布尔"):
        to_decimal(True)


def test_cents_helpers():
    assert cents_to_yuan(3800) == Decimal("38.00")
    assert cents_to_yuan(3850) == Decimal("38.50")
    assert cents_to_yuan(None) is None
    assert format_yuan(3850) == "38.50"
    assert format_yuan(None) == ""


def test_patch_model_rejects_extra_fields():
    with pytest.raises(ValidationError):
        DraftItemPatch.model_validate({"name": "宫保鸡丁", "oops": 1})
    patch = DraftItemPatch.model_validate({"price_min_cents": 3800})
    assert patch.price_min_cents == 3800
