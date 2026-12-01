"""导出器单测：CSV / JSON / XLSX 结构与 extra 拍平。

契约：导出给用户的数据不含内部「置信度」列，JSON item 也不含 confidence 键。
"""

from __future__ import annotations

import csv
import io
import json
from datetime import datetime
from types import SimpleNamespace

import pytest
from openpyxl import load_workbook

from menu2db import exporters

# 对外导出列（不含置信度），与交付契约一致。
EXPECTED_BASE = [
    "分类",
    "名称",
    "规格",
    "价格原文",
    "价格(元)",
    "最低价(元)",
    "最高价(元)",
    "价格类型",
    "单位",
    "币种",
    "备注",
    "来源页码",
]
EXTRA_KEYS = ["extra.含花生", "extra.标签", "extra.辣度"]


def _batch():
    return SimpleNamespace(
        id=7,
        title="测试菜单",
        status="confirmed",
        page_count=2,
        extract_mode="ocr_llm",
        provider="fake",
        model="fake",
        created_at=datetime(2026, 1, 2, 3, 4, 5),
        confirmed_at=datetime(2026, 1, 2, 3, 5, 5),
    )


def _items():
    return [
        SimpleNamespace(
            id=1,
            category_name="热菜",
            name="宫保鸡丁",
            spec="份",
            description="微辣",
            price_text="¥38/份",
            price_kind="fixed",
            price_min_cents=3800,
            price_max_cents=3800,
            currency="CNY",
            unit="份",
            # 仍挂在对象上，用于验证导出时被显式丢弃。
            confidence=0.93,
            source_page_index=1,
            extra=json.dumps({"辣度": "微辣", "标签": ["招牌", "推荐"], "含花生": True}, ensure_ascii=False),
        ),
        SimpleNamespace(
            id=2,
            category_name="热菜",
            name="水煮鱼",
            spec="",
            description="",
            price_text="30-40",
            price_kind="range",
            price_min_cents=3000,
            price_max_cents=4000,
            currency="CNY",
            unit="",
            confidence=None,
            source_page_index=2,
            extra="{}",
        ),
        SimpleNamespace(
            id=3,
            category_name="",
            name="时价菜",
            spec="",
            description="",
            price_text="时价",
            price_kind="market",
            price_min_cents=None,
            price_max_cents=None,
            currency="CNY",
            unit="",
            confidence=None,
            source_page_index=None,
            extra="not-json",
        ),
    ]


def test_base_columns_match_contract():
    assert exporters.BASE_COLUMNS == EXPECTED_BASE
    assert "置信度" not in exporters.BASE_COLUMNS


def test_csv_utf8_sig_columns_and_extra_flatten():
    payload = exporters.export_csv(_items())
    assert payload.startswith(b"\xef\xbb\xbf")
    rows = list(csv.reader(io.StringIO(payload.decode("utf-8-sig"))))
    assert rows[0] == EXPECTED_BASE + EXTRA_KEYS
    assert "置信度" not in rows[0]
    assert len(rows) == 4
    gongbao = rows[1]
    assert gongbao[:3] == ["热菜", "宫保鸡丁", "份"]
    assert gongbao[4] == "38.00"
    assert gongbao[7] == "固定价"
    assert gongbao[11] == "1"
    assert gongbao[12] == "是"
    assert gongbao[13] == '["招牌", "推荐"]'
    assert gongbao[14] == "微辣"

    shuizhu = rows[2]
    assert shuizhu[5] == "30.00"
    assert shuizhu[6] == "40.00"
    assert shuizhu[7] == "区间价"

    shijia = rows[3]
    assert shijia[4] == ""
    assert shijia[7] == "时价"
    assert shijia[11] == ""


def test_json_structure_and_extra():
    payload = exporters.export_json(_batch(), _items())
    data = json.loads(payload)
    assert data["batch"]["id"] == 7
    assert data["batch"]["confirmed_at"] == "2026-01-02T03:05:05"
    assert len(data["items"]) == 3
    gongbao = data["items"][0]
    assert "confidence" not in gongbao
    assert all("confidence" not in item for item in data["items"])
    assert gongbao["price_min_cents"] == 3800
    assert gongbao["price_min_yuan"] == "38.00"
    assert gongbao["extra"] == {"辣度": "微辣", "标签": ["招牌", "推荐"], "含花生": True}
    assert data["items"][2]["extra"] == {}


def test_xlsx_roundtrip():
    payload = exporters.export_xlsx(_items())
    workbook = load_workbook(io.BytesIO(payload))
    sheet = workbook.active
    assert sheet.title == "价目表"
    header = [cell.value for cell in sheet[1]]
    assert header == EXPECTED_BASE + EXTRA_KEYS
    assert "置信度" not in header
    rows = list(sheet.iter_rows(min_row=2, values_only=True))
    assert len(rows) == 3
    gongbao = rows[0]
    assert gongbao[1] == "宫保鸡丁"
    assert float(gongbao[4]) == 38.0
    assert gongbao[7] == "固定价"
    assert gongbao[11] == 1
    assert gongbao[12] == "是"
    assert rows[1][5] == 30.0
    assert rows[2][4] is None


def test_export_batch_formats_and_invalid():
    batch = _batch()
    items = _items()
    for fmt in ("csv", "json", "xlsx"):
        assert exporters.export_batch(batch, items, fmt)
    with pytest.raises(ValueError, match="不支持的导出格式"):
        exporters.export_batch(batch, items, "docx")
    assert exporters.MEDIA_TYPES["csv"].startswith("text/csv")
    assert exporters.FILE_EXTENSIONS["xlsx"] == "xlsx"


def test_csv_empty_items_header_only():
    payload = exporters.export_csv([])
    rows = list(csv.reader(io.StringIO(payload.decode("utf-8-sig"))))
    assert rows == [EXPECTED_BASE]
