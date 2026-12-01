"""批次交付包：为已确认批次生成 ZIP（SQLite 数据 + 三方言 SQL + CSV/XLSX + manifest）。

要点：
- 交付包面向下游业务数据库，只含一张干净的业务表 ``items``；
  应用内部流程表（batches / pages / categories / draft_items）与审计字段
  （batch_id / draft_item_id / category_id / confidence / warnings / created_at）
  一律不带出。
- 交付表定义在独立的 ``DELIVERY_METADATA`` 上（非 app 的 ``Base.metadata``），
  不含任何外键与索引，避免把应用内部结构泄漏给下游。
- SQL 全部由确定性代码生成（SQLAlchemy 的 CreateTable / Insert 在各目标方言上编译），
  绝不调用大模型。
- ``literal_binds=True`` 由方言负责转义字符串（含中文与引号）、None 与布尔。
- ZIP 在内存中生成，调用方直接作为 ``application/zip`` 返回。
"""

from __future__ import annotations

import io
import json
import os
import tempfile
import zipfile
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from sqlalchemy import (
    Column,
    Integer,
    MetaData,
    String,
    Table,
    Text,
    create_engine,
    select,
)
from sqlalchemy.dialects import mysql, postgresql, sqlite
from sqlalchemy.engine import Dialect
from sqlalchemy.orm import Session
from sqlalchemy.schema import CreateTable

from . import exporters
from .errors import ApiError
from .models import Batch, Item
from .schemas import SCHEMA_VERSION

# 交付表：独立 MetaData，不带外键与索引，也不复用 app 的 Base.metadata。
# 默认值统一由 ``_item_row`` 填入，Column 上不设 Python 侧 default（不会出现在 DDL 中）。
DELIVERY_METADATA = MetaData()

ITEMS_TABLE = Table(
    "items",
    DELIVERY_METADATA,
    Column("id", Integer, primary_key=True),
    Column("category_name", String(100), nullable=False),
    Column("name", String(200), nullable=False),
    Column("spec", String(100), nullable=False),
    Column("description", Text, nullable=False),
    Column("price_text", String(100), nullable=False),
    Column("price_kind", String(20), nullable=False),
    Column("price_min_cents", Integer),
    Column("price_max_cents", Integer),
    Column("currency", String(8), nullable=False),
    Column("unit", String(20), nullable=False),
    Column("sort_order", Integer, nullable=False),
    Column("extra", Text, nullable=False),
    Column("source_page_index", Integer),
)

_MYSQL_TABLE_SUFFIX = " ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci"


# ---------------------------------------------------------------------------
# 数据收集
# ---------------------------------------------------------------------------


def _item_row(item: Item) -> dict[str, Any]:
    """Item 实例 -> 交付表的行字典（剔除内部列，order 映射为 sort_order）。"""
    return {
        "id": item.id,
        "category_name": item.category_name or "",
        "name": item.name or "",
        "spec": item.spec or "",
        "description": item.description or "",
        "price_text": item.price_text or "",
        "price_kind": item.price_kind or "unknown",
        "price_min_cents": item.price_min_cents,
        "price_max_cents": item.price_max_cents,
        "currency": item.currency or "CNY",
        "unit": item.unit or "",
        "sort_order": item.order,
        "extra": item.extra or "{}",
        "source_page_index": item.source_page_index,
    }


def _sort_key(item: Item) -> tuple[int, int, int]:
    # 统一 NULL 处理（source_page_index 可能为空），保证 SQL/DB 与 CSV/XLSX 行序一致。
    return (item.source_page_index or 0, item.order, item.id)


def _collect(session: Session, batch_id: int) -> tuple[Batch, list[Item]]:
    """校验批次并返回按交付行序排好的 Item 列表（只查一次库）。"""
    batch = session.get(Batch, batch_id)
    if batch is None:
        raise ApiError(404, "batch_not_found", "批次不存在")
    if batch.status != "confirmed":
        raise ApiError(409, "batch_not_confirmed", "仅已确认入库的批次可导出交付包")

    items = list(
        session.scalars(
            select(Item)
            .where(Item.batch_id == batch_id)
            .order_by(Item.source_page_index, Item.order, Item.id)
        )
    )
    # SQL 的 NULL 排序在不同方言下不一致，再按同一键稳定排序一次。
    items.sort(key=_sort_key)
    return batch, items


# ---------------------------------------------------------------------------
# SQL 生成（确定性）
# ---------------------------------------------------------------------------


def _dialects() -> dict[str, Dialect]:
    return {
        "sqlite": sqlite.dialect(),
        "mysql": mysql.dialect(),
        "postgresql": postgresql.dialect(),
    }


def _render_table_ddl(table: Table, dialect: Dialect, name: str) -> str:
    ddl = str(CreateTable(table).compile(dialect=dialect)).strip()
    if name == "mysql":
        # SQLAlchemy 默认不输出存储引擎/字符集；显式 utf8mb4 避免中文乱码。
        ddl = ddl + _MYSQL_TABLE_SUFFIX
    return ddl + ";"


def _render_schema(dialect: Dialect, name: str) -> str:
    return _render_table_ddl(ITEMS_TABLE, dialect, name) + "\n"


def _render_inserts(dialect: Dialect, rows: list[dict[str, Any]]) -> str:
    """逐行编译 INSERT；literal_binds 由方言完成转义。"""
    blocks: list[str] = []
    insert_stmt = ITEMS_TABLE.insert()
    for row in rows:
        compiled = insert_stmt.values(**row).compile(
            dialect=dialect, compile_kwargs={"literal_binds": True}
        )
        blocks.append(str(compiled).strip() + ";")
    return "\n".join(blocks) + "\n" if blocks else ""


def _render_pg_sequence_resets() -> str:
    name = ITEMS_TABLE.name
    return (
        "SELECT setval("
        f"pg_get_serial_sequence('{name}', 'id'), "
        f"COALESCE((SELECT MAX(id) FROM {name}), 0) + 1, false"
        ");\n"
    )


def _script(name: str, ddl: str, data: str | None, *, full: bool) -> str:
    mode = "建表 + 数据" if full else "建表"
    header = f"-- Menu2DB 批次交付 SQL（{name}，{mode}）\n-- 由 Menu2DB 确定性生成。\n"
    if name == "sqlite":
        body = ["BEGIN;", ddl.rstrip()]
        if data:
            body.append(data.rstrip())
        body.append("COMMIT;")
    elif name == "mysql":
        body = ["SET NAMES utf8mb4;", ddl.rstrip()]
        if data:
            body.extend(["START TRANSACTION;", data.rstrip(), "COMMIT;"])
    elif name == "postgresql":
        body = ["BEGIN;", ddl.rstrip()]
        if data:
            body.append(data.rstrip())
            body.append(_render_pg_sequence_resets().rstrip())
        body.append("COMMIT;")
    else:  # pragma: no cover - 内部固定方言
        raise ValueError(f"未知 SQL 方言：{name}")
    return header + "\n" + "\n\n".join(body) + "\n"


# ---------------------------------------------------------------------------
# SQLite 数据文件
# ---------------------------------------------------------------------------


def _build_sqlite_db(rows: list[dict[str, Any]]) -> bytes:
    """生成仅含 items 数据的独立 SQLite 文件（在临时文件中构建后读回）。"""
    handle, raw_path = tempfile.mkstemp(prefix="menu2db-delivery-", suffix=".db")
    os.close(handle)
    path = Path(raw_path)
    engine = None
    try:
        engine = create_engine(f"sqlite:///{path.as_posix()}", future=True)
        DELIVERY_METADATA.create_all(bind=engine)
        with engine.begin() as connection:
            if rows:
                connection.execute(ITEMS_TABLE.insert(), rows)
        engine.dispose()
        engine = None
        return path.read_bytes()
    finally:
        if engine is not None:
            engine.dispose()
        path.unlink(missing_ok=True)


# ---------------------------------------------------------------------------
# 交付包
# ---------------------------------------------------------------------------


def _iso(value: datetime | None) -> str | None:
    return value.isoformat() if value is not None else None


def _manifest(
    batch: Batch,
    items: list[Item],
    files: list[str],
) -> dict[str, Any]:
    return {
        "schema_version": SCHEMA_VERSION,
        "generated_at": datetime.now(UTC).isoformat(),
        "batch": {
            "id": batch.id,
            "title": batch.title,
            "status": batch.status,
            "source_kind": batch.source_kind,
            "page_count": batch.page_count,
            "extract_mode": batch.extract_mode,
            "provider": batch.provider,
            "model": batch.model,
            "note": batch.note,
            "created_at": _iso(batch.created_at),
            "updated_at": _iso(batch.updated_at),
            "confirmed_at": _iso(batch.confirmed_at),
        },
        "table_counts": {"items": len(items)},
        "files": files,
    }


def build_delivery_package(session: Session, batch_id: int) -> tuple[str, bytes]:
    """构建交付 ZIP，返回（ASCII 文件名, 字节内容）；非 confirmed 批次抛 409。"""
    batch, items = _collect(session, batch_id)
    rows = [_item_row(item) for item in items]

    dialects = _dialects()
    schema_sql = {name: _render_schema(dialect, name) for name, dialect in dialects.items()}
    data_sql = {name: _render_inserts(dialect, rows) for name, dialect in dialects.items()}
    full_sql = {
        name: _script(name, schema_sql[name], data_sql[name], full=True) for name in dialects
    }
    schema_scripts = {
        name: _script(name, schema_sql[name], None, full=False) for name in dialects
    }

    csv_bytes = exporters.export_csv(items)
    xlsx_bytes = exporters.export_xlsx(items)

    db_name = f"menu2db-batch-{batch_id}.db"
    files = [
        db_name,
        "sql/schema-sqlite.sql",
        "sql/schema-mysql.sql",
        "sql/schema-postgresql.sql",
        "sql/full-sqlite.sql",
        "sql/full-mysql.sql",
        "sql/full-postgresql.sql",
        "data/items.csv",
        "data/items.xlsx",
        "manifest.json",
    ]
    manifest = _manifest(batch, items, files)

    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr(db_name, _build_sqlite_db(rows))
        for name in ("sqlite", "mysql", "postgresql"):
            archive.writestr(f"sql/schema-{name}.sql", schema_scripts[name].encode("utf-8"))
        for name in ("sqlite", "mysql", "postgresql"):
            archive.writestr(f"sql/full-{name}.sql", full_sql[name].encode("utf-8"))
        archive.writestr("data/items.csv", csv_bytes)
        archive.writestr("data/items.xlsx", xlsx_bytes)
        archive.writestr(
            "manifest.json",
            json.dumps(manifest, ensure_ascii=False, indent=2).encode("utf-8"),
        )

    filename = f"menu2db-batch-{batch_id}-delivery.zip"
    return filename, buffer.getvalue()
