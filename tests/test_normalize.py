"""规则层表驱动单测：价格解析、分类/单位归一、对账与批次校验。"""

from __future__ import annotations

from decimal import Decimal

import pytest

from menu2db import normalize as N
from menu2db.schemas import ExtractionRow, PriceKind, WarningCode

# ---------------------------------------------------------------------------
# 价格解析（30+ 用例）
# ---------------------------------------------------------------------------

PRICE_CASES = [
    # (原文, kind, min_cents, max_cents, unit, error)
    ("38", "fixed", 3800, 3800, None, None),
    ("¥38", "fixed", 3800, 3800, None, None),
    ("￥ 38.00", "fixed", 3800, 3800, None, None),
    ("38元", "fixed", 3800, 3800, None, None),
    ("38 元", "fixed", 3800, 3800, None, None),
    ("38.50", "fixed", 3850, 3850, None, None),
    ("38.005", "fixed", 3801, 3801, None, None),
    ("38元每份", "fixed", 3800, 3800, "份", None),
    ("38/份", "fixed", 3800, 3800, "份", None),
    ("每位68", "fixed", 6800, 6800, "位", None),
    ("80每小时", "fixed", 8000, 8000, "小时", None),
    ("100元/人", "fixed", 10000, 10000, "人", None),
    ("38起", "from", 3800, None, None, None),
    ("38元起", "from", 3800, None, None, None),
    ("30-40", "range", 3000, 4000, None, None),
    ("30~40", "range", 3000, 4000, None, None),
    ("30至40", "range", 3000, 4000, None, None),
    ("30—40", "range", 3000, 4000, None, None),
    ("时价", "market", None, None, None, None),
    ("市价", "market", None, None, None, None),
    ("面议", "market", None, None, None, None),
    ("免费", "free", 0, 0, None, None),
    ("赠送", "free", 0, 0, None, None),
    ("0元", "free", 0, 0, None, None),
    ("零元", "free", 0, 0, None, None),
    ("０元", "free", 0, 0, None, None),
    ("三十八", "fixed", 3800, 3800, None, None),
    ("三十八元", "fixed", 3800, 3800, None, None),
    ("一百二", "fixed", 12000, 12000, None, None),
    ("1,288", "fixed", 128800, 128800, None, None),
    ("1 288", "fixed", 128800, 128800, None, None),
    ("¥380", "fixed", 38000, 38000, None, None),
    ("38/48", "unknown", None, None, None, "price_unparsed"),
    ("8.8折", "unknown", None, None, None, "not_a_price"),
    ("折扣价", "unknown", None, None, None, "price_unparsed"),
    ("", "unknown", None, None, None, "price_missing"),
    ("   ", "unknown", None, None, None, "price_missing"),
    ("-38", "unknown", None, None, None, "negative_price"),
    ("40-30", "range", 4000, 3000, None, "invalid_range"),
]


@pytest.mark.parametrize("text,kind,min_cents,max_cents,unit,error", PRICE_CASES)
def test_parse_price_table(text, kind, min_cents, max_cents, unit, error):
    parsed = N.parse_price(text)
    assert parsed.kind == kind
    assert parsed.min_cents == min_cents
    assert parsed.max_cents == max_cents
    assert parsed.unit == unit
    assert parsed.error == error


def test_parse_price_colloquial_numeral_warning():
    parsed = N.parse_price("一百二")
    assert "colloquial_numeral" in parsed.warnings


def test_parse_price_kind_hint_on_empty():
    assert N.parse_price("", kind_hint=PriceKind.MARKET.value).kind == "market"
    free = N.parse_price("", kind_hint=PriceKind.FREE.value)
    assert free.kind == "free"
    assert free.min_cents == 0


def test_parse_price_unit_hint():
    assert N.parse_price("38元", unit_hint="份").unit == "份"


# ---------------------------------------------------------------------------
# 文本 / 分类 / 单位归一
# ---------------------------------------------------------------------------

def test_normalize_text_nfkc_and_whitespace():
    assert N.normalize_text("３８元\u200b/份") == "38元/份"
    assert N.normalize_text("  宫保\n鸡丁  ") == "宫保 鸡丁"
    assert N.normalize_text(None) == ""


CATEGORY_CASES = [
    ("热炒", "热菜"),
    ("炒菜", "热菜"),
    ("冷菜", "凉菜"),
    ("面食", "主食"),
    ("饭类", "主食"),
    ("饮品", "饮料"),
    ("酒水", "饮料"),
    ("甜点", "甜品"),
    ("组合", "套餐"),
    ("项目", "服务"),
    ("服务项目", "服务"),
    ("一、热菜类", "热菜"),
    ("（二）热炒", "热菜"),
    ("【3】 主食", "主食"),
    (" 热菜类 ", "热菜"),
    ("特色小吃", "特色小吃"),
    ("", ""),
]


@pytest.mark.parametrize("raw,expected", CATEGORY_CASES)
def test_normalize_category_table(raw, expected):
    assert N.normalize_category(raw) == expected


@pytest.mark.parametrize(
    "raw,merged",
    [("热炒", True), ("冷菜", True), ("面食", True), ("甜点", True), ("热菜", False), ("特色小吃", False)],
)
def test_is_category_merged(raw, merged):
    assert N.is_category_merged(raw) is merged


UNIT_CASES = [
    ("人份", "份"),
    ("千克", "kg"),
    ("公斤", "kg"),
    ("克", "克"),
    ("g", "克"),
    ("m2", "㎡"),
    ("平方米", "㎡"),
    ("钟头", "小时"),
    ("h", "小时"),
    ("日", "天"),
    ("升", "L"),
    ("元", None),
    ("", None),
    ("杯", "杯"),
    ("abcdefghijk", None),
]


@pytest.mark.parametrize("raw,expected", UNIT_CASES)
def test_normalize_unit_table(raw, expected):
    assert N.normalize_unit(raw) == expected


@pytest.mark.parametrize(
    "text,unit",
    [("38元/份", "份"), ("每位68", "位"), ("80/小时", "小时"), ("38元一份", "份"), ("38元", None), ("38/次性", None)],
)
def test_extract_unit_from_text(text, unit):
    assert N.extract_unit_from_text(text) == unit


def test_is_unit_word():
    assert N.is_unit_word("份") == "份"
    assert N.is_unit_word("份量") is None


# ---------------------------------------------------------------------------
# reconcile_row：规则覆盖模型 + 告警生成
# ---------------------------------------------------------------------------

_CTX = N.ReconcileContext()


def _raw_row(**kwargs):
    defaults = {"row_index": 1, "name": "宫保鸡丁"}
    defaults.update(kwargs)
    return ExtractionRow(**defaults)


# 规则层把 price_text 统一成数字形态；解析失败/unknown 保留规范化原文。
PRICE_TEXT_CASES = [
    ("38", "38", "fixed", 3800, 3800, ""),
    ("¥38", "38", "fixed", 3800, 3800, ""),
    ("￥ 38.00", "38", "fixed", 3800, 3800, ""),
    ("38元", "38", "fixed", 3800, 3800, ""),
    ("38 元", "38", "fixed", 3800, 3800, ""),
    ("38元/份", "38", "fixed", 3800, 3800, "份"),
    ("38.5", "38.5", "fixed", 3850, 3850, ""),
    ("三十八", "38", "fixed", 3800, 3800, ""),
    ("30-40", "30-40", "range", 3000, 4000, ""),
    ("30元至40元", "30-40", "range", 3000, 4000, ""),
    ("38起", "38", "from", 3800, None, ""),
    ("38元起", "38", "from", 3800, None, ""),
    ("时价", "时价", "market", None, None, ""),
    ("面议", "时价", "market", None, None, ""),
    ("免费", "免费", "free", 0, 0, ""),
    ("0元", "免费", "free", 0, 0, ""),
    ("8.8折", "8.8折", "unknown", None, None, ""),
    ("38/48", "38/48", "unknown", None, None, ""),
]


@pytest.mark.parametrize(
    "raw,expected_text,kind,min_cents,max_cents,unit", PRICE_TEXT_CASES
)
def test_reconcile_normalizes_price_text(raw, expected_text, kind, min_cents, max_cents, unit):
    row = N.reconcile_row(_raw_row(price_text=raw), _CTX)
    assert row.price_text == expected_text
    assert row.price_kind == kind
    assert row.price_min_cents == min_cents
    assert row.price_max_cents == max_cents
    assert row.unit == unit


def test_reconcile_rule_overrides_model_price():
    row = N.reconcile_row(
        _raw_row(price_text="38元", price_kind="fixed", price_min=Decimal(48)),
        _CTX,
    )
    assert row.price_min_cents == 3800
    assert row.price_kind == "fixed"
    assert WarningCode.MODEL_PRICE_MISMATCH.value in row.codes()


def test_reconcile_no_mismatch_when_consistent():
    row = N.reconcile_row(
        _raw_row(price_text="38元", price_kind="fixed", price_min=Decimal(38)),
        _CTX,
    )
    assert WarningCode.MODEL_PRICE_MISMATCH.value not in row.codes()
    assert row.price_min_cents == 3800


def test_reconcile_keeps_model_price_when_text_unparsable():
    row = N.reconcile_row(
        _raw_row(price_text="38/48", price_kind="fixed", price_min=Decimal(48)),
        _CTX,
    )
    assert row.price_kind == "fixed"
    assert row.price_min_cents == 4800
    assert WarningCode.PRICE_UNPARSED.value in row.codes()


def test_reconcile_missing_price_when_both_empty():
    row = N.reconcile_row(_raw_row(price_text="", price_kind="unknown"), _CTX)
    assert WarningCode.PRICE_MISSING.value in row.codes()


def test_reconcile_category_synonym_and_info():
    row = N.reconcile_row(
        _raw_row(category="热炒", price_text="38元", price_kind="fixed", price_min=Decimal(38)),
        _CTX,
    )
    assert row.category_name == "热菜"
    assert row.category_raw == "热炒"
    assert WarningCode.CATEGORY_MERGED.value in row.codes()


def test_reconcile_unit_inferred_from_spec_and_deduped():
    row = N.reconcile_row(
        _raw_row(spec="份", price_text="38元", price_kind="fixed", price_min=Decimal(38)),
        _CTX,
    )
    assert row.unit == "份"
    assert row.spec == ""
    assert WarningCode.UNIT_INFERRED.value in row.codes()


def test_reconcile_explicit_spec_unit_deduped():
    row = N.reconcile_row(
        _raw_row(spec="份", unit="份", price_text="38/份", price_kind="fixed", price_min=Decimal(38)),
        _CTX,
    )
    assert row.unit == "份"
    assert row.spec == ""


def test_reconcile_copies_extra_and_bbox():
    row = N.reconcile_row(
        _raw_row(
            price_text="38元",
            price_kind="fixed",
            price_min=Decimal(38),
            extra={"条码": "ABC"},
            bbox={"x": 0.1, "y": 0.2, "w": 0.3, "h": 0.1},
        ),
        _CTX,
    )
    assert row.extra == {"条码": "ABC"}
    assert row.bbox == {"x": 0.1, "y": 0.2, "w": 0.3, "h": 0.1}


def test_manual_row_and_refresh_price():
    row = N.manual_row(name="芒果布丁", price_text="18元", category_name="甜点", spec="份")
    assert row.price_text == "18"
    assert row.price_min_cents == 1800
    assert row.category_name == "甜品"
    assert row.edited is True
    row.price_text = "42元"
    parsed = N.refresh_price_from_text(row)
    assert parsed.min_cents == 4200
    assert row.price_min_cents == 4200
    assert row.price_text == "42"


def test_manual_row_normalizes_price_text_and_keeps_unit():
    row = N.manual_row(name="宫保鸡丁", price_text="38元", unit="份")
    assert row.price_text == "38"
    assert row.price_min_cents == 3800
    assert row.unit == "份"

    row = N.manual_row(name="水煮鱼", price_text="38元/份")
    assert row.price_text == "38"
    assert row.price_min_cents == 3800
    assert row.unit == "份"


# ---------------------------------------------------------------------------
# validate_batch / summarize / problem_rows
# ---------------------------------------------------------------------------


def _reconciled(name, price_text, *, category="热菜", confidence=0.9, spec=None, unit=None):
    kind = "fixed"
    price_min = Decimal(price_text.split("元")[0]) if "元" in price_text else None
    return N.reconcile_row(
        ExtractionRow(
            row_index=1,
            name=name,
            category=category,
            spec=spec,
            unit=unit,
            price_text=price_text,
            price_kind=kind,
            price_min=price_min,
            confidence=confidence,
        ),
        _CTX,
    )


def test_validate_duplicate_possible():
    rows = [_reconciled("宫保鸡丁", "38元"), _reconciled("宫保鸡丁", "38元")]
    summary = N.validate_batch(rows)
    assert summary == {"rows": 2, "errors": 0, "warnings": 1, "low_confidence": 0}
    assert WarningCode.DUPLICATE_POSSIBLE.value not in rows[0].codes()
    assert WarningCode.DUPLICATE_POSSIBLE.value in rows[1].codes()


def test_validate_price_conflict():
    rows = [_reconciled("宫保鸡丁", "38元"), _reconciled("宫保鸡丁", "48元")]
    summary = N.validate_batch(rows)
    assert summary["warnings"] == 2
    assert WarningCode.PRICE_CONFLICT.value in rows[0].codes()
    assert WarningCode.PRICE_CONFLICT.value in rows[1].codes()


def test_validate_unusual_price():
    rows = [_reconciled("满汉全席", "100000元")]
    summary = N.validate_batch(rows)
    assert summary["warnings"] == 1
    assert WarningCode.UNUSUAL_PRICE.value in rows[0].codes()


def test_validate_low_confidence():
    rows = [_reconciled("宫保鸡丁", "38元", confidence=0.5)]
    summary = N.validate_batch(rows)
    assert summary["low_confidence"] == 1
    assert WarningCode.LOW_CONFIDENCE.value in rows[0].codes()


def test_validate_category_missing():
    rows = [_reconciled("宫保鸡丁", "38元", category="")]
    summary = N.validate_batch(rows)
    assert WarningCode.CATEGORY_MISSING.value in rows[0].codes()
    assert summary["warnings"] == 1


def test_validate_name_missing_is_error():
    rows = [
        N.reconcile_row(
            ExtractionRow(row_index=1, name="", category="热菜", price_text="10元", price_kind="fixed", price_min=Decimal(10)),
            _CTX,
        )
    ]
    summary = N.validate_batch(rows)
    assert summary["errors"] == 1
    assert WarningCode.NAME_MISSING.value in rows[0].codes()
    assert rows[0].has_error()


def test_validate_recomputes_stale_warnings():
    row = _reconciled("宫保鸡丁", "38元", confidence=0.9)
    N._add_warning(row.warnings, WarningCode.LOW_CONFIDENCE.value)
    assert WarningCode.LOW_CONFIDENCE.value in row.codes()
    N.validate_batch([row])
    assert WarningCode.LOW_CONFIDENCE.value not in row.codes()


def test_problem_rows_only_error_level():
    rows = [
        N.reconcile_row(
            ExtractionRow(row_index=1, name="", category="", price_text="38/48"),
            _CTX,
        )
    ]
    N.validate_batch(rows)
    problems = N.problem_rows(rows)
    assert len(problems) == 1
    assert WarningCode.NAME_MISSING.value in problems[0]["codes"]
    assert WarningCode.PRICE_UNPARSED.value in problems[0]["codes"]
    assert any(item["level"] == "error" for item in problems[0]["warnings"])
