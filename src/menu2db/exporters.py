"""导出：CSV（utf-8-sig）、JSON、XLSX（openpyxl）。仅用于已确认批次。"""

from __future__ import annotations

import csv
import io
import json
from collections.abc import Iterable
from typing import Any

from openpyxl import Workbook
from openpyxl.styles import Font
from openpyxl.utils import get_column_letter

from .models import now
from .schemas import format_yuan

BASE_COLUMNS = [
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
    "置信度",
    "来源页码",
]
PRICE_KIND_LABELS = {
    "fixed": "固定价",
    "range": "区间价",
    "from": "起价",
    "market": "时价",
    "free": "免费",
    "unknown": "未知",
}
MEDIA_TYPES = {
    "csv": "text/csv; charset=utf-8",
    "json": "application/json; charset=utf-8",
    "xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
}
FILE_EXTENSIONS = {"csv": "csv", "json": "json", "xlsx": "xlsx"}


def _extra_dict(raw: str | None) -> dict[str, Any]:
    try:
        data = json.loads(raw or "{}")
    except (TypeError, json.JSONDecodeError):
        return {}
    return data if isinstance(data, dict) else {}


def _extra_keys(items: Iterable[Any]) -> list[str]:
    keys: set[str] = set()
    for item in items:
        keys.update(_extra_dict(item.extra).keys())
    return sorted(keys)


def _extra_value(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, (dict, list)):
        return json.dumps(value, ensure_ascii=False)
    if isinstance(value, bool):
        return "是" if value else "否"
    return str(value)


def _price_columns(item) -> tuple[str, str, str]:
    kind = item.price_kind or "unknown"
    if kind == "free":
        return "0.00", "", ""
    if kind == "range":
        return "", format_yuan(item.price_min_cents), format_yuan(item.price_max_cents)
    if kind in ("fixed", "from"):
        return format_yuan(item.price_min_cents), "", ""
    return "", "", ""


def _row_values(item, extra_keys: list[str]) -> list[str]:
    price, low, high = _price_columns(item)
    extra = _extra_dict(item.extra)
    values = [
        item.category_name or "",
        item.name or "",
        item.spec or "",
        item.price_text or "",
        price,
        low,
        high,
        PRICE_KIND_LABELS.get(item.price_kind or "unknown", item.price_kind or ""),
        item.unit or "",
        item.currency or "CNY",
        item.description or "",
        f"{item.confidence:.2f}" if item.confidence is not None else "",
        str(item.source_page_index) if item.source_page_index is not None else "",
    ]
    values.extend(_extra_value(extra.get(key)) for key in extra_keys)
    return values


def export_csv(items: list[Any]) -> bytes:
    keys = _extra_keys(items)
    header = BASE_COLUMNS + [f"extra.{key}" for key in keys]
    buffer = io.StringIO(newline="")
    writer = csv.writer(buffer, lineterminator="\r\n")
    writer.writerow(header)
    for item in items:
        writer.writerow(_row_values(item, keys))
    return buffer.getvalue().encode("utf-8-sig")


def export_json(batch, items: list[Any]) -> bytes:
    payload = {
        "batch": {
            "id": batch.id,
            "title": batch.title,
            "status": batch.status,
            "page_count": batch.page_count,
            "extract_mode": getattr(batch, "extract_mode", None),
            "provider": batch.provider,
            "model": batch.model,
            "created_at": batch.created_at.isoformat() if batch.created_at else None,
            "confirmed_at": batch.confirmed_at.isoformat() if batch.confirmed_at else None,
        },
        "exported_at": now().isoformat(),
        "items": [
            {
                "id": item.id,
                "category_name": item.category_name,
                "name": item.name,
                "spec": item.spec,
                "description": item.description,
                "price_text": item.price_text,
                "price_kind": item.price_kind,
                "price_min_cents": item.price_min_cents,
                "price_max_cents": item.price_max_cents,
                "price_min_yuan": format_yuan(item.price_min_cents),
                "price_max_yuan": format_yuan(item.price_max_cents),
                "currency": item.currency,
                "unit": item.unit,
                "confidence": item.confidence,
                "source_page_index": item.source_page_index,
                "extra": _extra_dict(item.extra),
            }
            for item in items
        ],
    }
    return json.dumps(payload, ensure_ascii=False, indent=2).encode("utf-8")


def _money(cents: int | None) -> float | None:
    return None if cents is None else round(cents / 100, 2)


def export_xlsx(items: list[Any]) -> bytes:
    keys = _extra_keys(items)
    header = BASE_COLUMNS + [f"extra.{key}" for key in keys]
    workbook = Workbook()
    sheet = workbook.active
    sheet.title = "价目表"
    sheet.append(header)
    for cell in sheet[1]:
        cell.font = Font(bold=True)

    for item in items:
        extra = _extra_dict(item.extra)
        kind = item.price_kind or "unknown"
        if kind == "free":
            price, low, high = 0.0, None, None
        elif kind == "range":
            price = None
            low = _money(item.price_min_cents)
            high = _money(item.price_max_cents)
        elif kind in ("fixed", "from"):
            price = _money(item.price_min_cents)
            low = high = None
        else:
            price = low = high = None
        values: list[Any] = [
            item.category_name or "",
            item.name or "",
            item.spec or "",
            item.price_text or "",
            price,
            low,
            high,
            PRICE_KIND_LABELS.get(kind, kind),
            item.unit or "",
            item.currency or "CNY",
            item.description or "",
            item.confidence,
            item.source_page_index,
        ]
        values.extend(_extra_value(extra.get(key)) for key in keys)
        sheet.append(values)

    sheet.freeze_panes = "A2"
    sheet.auto_filter.ref = sheet.dimensions
    for index, column in enumerate(sheet.columns, start=1):
        width = max((len(str(cell.value)) for cell in column if cell.value is not None), default=0)
        sheet.column_dimensions[get_column_letter(index)].width = min(max(width + 2, 8), 60)

    buffer = io.BytesIO()
    workbook.save(buffer)
    workbook.close()
    return buffer.getvalue()


def export_batch(batch, items: list[Any], fmt: str) -> bytes:
    if fmt == "csv":
        return export_csv(items)
    if fmt == "json":
        return export_json(batch, items)
    if fmt == "xlsx":
        return export_xlsx(items)
    raise ValueError(f"不支持的导出格式：{fmt}")
