"""批次交付包：为已确认批次生成 ZIP（SQLite 数据 + 三方言 SQL + CSV/XLSX + manifest）。

要点：
- 仅导出指定 batch_id 的数据：batches 按 id，其余四表按 batch_id。
- SQL 全部由确定性代码生成（SQLAlchemy 的 CreateTable / CreateIndex / Insert
  在各目标方言上编译），绝不调用大模型。
- ``literal_binds=True`` 由方言负责转义字符串（含中文与引号）、日期、None 与布尔。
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

from sqlalchemy import create_engine, select
from sqlalchemy.dialects import mysql, postgresql, sqlite
from sqlalchemy.engine import Dialect
from sqlalchemy.orm import Session
from sqlalchemy.schema import CreateIndex, CreateTable, Table

from . import exporters
from .db import Base
from .errors import ApiError
from .models import Batch, Category, DraftItem, Item, Page
from .schemas import SCHEMA_VERSION

# 外键顺序：batches -> pages -> categories -> draft_items -> items
MODELS = (Batch, Page, Category, DraftItem, Item)
TABLE_NAMES = tuple(model.__tablename__ for model in MODELS)

_MYSQL_TABLE_SUFFIX = " ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci"


# ---------------------------------------------------------------------------
# 数据收集
# ---------------------------------------------------------------------------


def _row_dict(model: type, obj: Any) -> dict[str, Any]:
    """ORM 实例 -> 仅含表列的可绑定字典（列名与属性名一致）。"""
    return {column.name: getattr(obj, column.key) for column in model.__table__.columns}


def _collect(session: Session, batch_id: int) -> tuple[Batch, dict[str, list[dict[str, Any]]]]:
    batch = session.get(Batch, batch_id)
    if batch is None:
        raise ApiError(404, "batch_not_found", "批次不存在")
    if batch.status != "confirmed":
        raise ApiError(409, "batch_not_confirmed", "仅已确认入库的批次可导出交付包")

    pages = list(
        session.scalars(select(Page).where(Page.batch_id == batch_id).order_by(Page.idx, Page.id))
    )
    categories = list(
        session.scalars(
            select(Category)
            .where(Category.batch_id == batch_id)
            .order_by(Category.sort_order, Category.id)
        )
    )
    drafts = list(
        session.scalars(
            select(DraftItem)
            .where(DraftItem.batch_id == batch_id)
            .order_by(DraftItem.order, DraftItem.id)
        )
    )
    items = list(
        session.scalars(
            select(Item)
            .where(Item.batch_id == batch_id)
            .order_by(Item.source_page_index, Item.order, Item.id)
        )
    )
    rows: dict[str, list[dict[str, Any]]] = {
        Batch.__tablename__: [_row_dict(Batch, batch)],
        Page.__tablename__: [_row_dict(Page, page) for page in pages],
        Category.__tablename__: [_row_dict(Category, category) for category in categories],
        DraftItem.__tablename__: [_row_dict(DraftItem, item) for item in drafts],
        Item.__tablename__: [_row_dict(Item, item) for item in items],
    }
    return batch, rows


# ---------------------------------------------------------------------------
# SQL 生成（确定性）
# ---------------------------------------------------------------------------


def _dialects() -> dict[str, Dialect]:
    return {
        "sqlite": sqlite.dialect(),
        "mysql": mysql.dialect(),
        "postgresql": postgresql.dialect(),
    }


def _render_indexes(table: Table, dialect: Dialect) -> list[str]:
    statements = []
    for index in sorted(table.indexes, key=lambda item: item.name or ""):
        statements.append(str(CreateIndex(index).compile(dialect=dialect)).strip() + ";")
    return statements


def _render_table_ddl(table: Table, dialect: Dialect, name: str) -> str:
    ddl = str(CreateTable(table).compile(dialect=dialect)).strip()
    if name == "mysql":
        # SQLAlchemy 默认不输出存储引擎/字符集；显式 utf8mb4 避免中文乱码。
        ddl = ddl + _MYSQL_TABLE_SUFFIX
    return ddl + ";"


def _render_schema(dialect: Dialect, name: str) -> str:
    blocks = [_render_table_ddl(table, dialect, name) for table in Base.metadata.sorted_tables]
    for table in Base.metadata.sorted_tables:
        blocks.extend(_render_indexes(table, dialect))
    return "\n\n".join(blocks) + "\n"


def _render_inserts(dialect: Dialect, rows: dict[str, list[dict[str, Any]]]) -> str:
    """按外键顺序逐行编译 INSERT；literal_binds 由方言完成转义。"""
    blocks: list[str] = []
    strip_micros = dialect.name == "mysql"  # MySQL DATETIME 默认 0 位小数
    for model in MODELS:
        table = model.__table__
        insert_stmt = table.insert()
        for row in rows[table.name]:
            values = row
            if strip_micros and any(isinstance(value, datetime) for value in row.values()):
                values = {
                    key: value.replace(microsecond=0) if isinstance(value, datetime) else value
                    for key, value in row.items()
                }
            compiled = insert_stmt.values(**values).compile(
                dialect=dialect, compile_kwargs={"literal_binds": True}
            )
            blocks.append(str(compiled).strip() + ";")
    return "\n".join(blocks) + "\n" if blocks else ""


def _render_pg_sequence_resets() -> str:
    lines = []
    for name in TABLE_NAMES:
        lines.append(
            "SELECT setval("
            f"pg_get_serial_sequence('{name}', 'id'), "
            f"COALESCE((SELECT MAX(id) FROM {name}), 0) + 1, false"
            ");"
        )
    return "\n".join(lines) + "\n"


def _script(name: str, ddl: str, data: str | None, *, full: bool) -> str:
    mode = "建表 + 索引 + 数据" if full else "建表 + 索引"
    header = f"-- Menu2DB 批次交付 SQL（{name}，{mode}）\n-- 由 Menu2DB 确定性生成。\n"
    if name == "sqlite":
        body = ["PRAGMA foreign_keys=OFF;", "BEGIN;", ddl.rstrip()]
        if data:
            body.append(data.rstrip())
        body.extend(["COMMIT;", "PRAGMA foreign_keys=ON;"])
    elif name == "mysql":
        body = ["SET NAMES utf8mb4;", "SET FOREIGN_KEY_CHECKS=0;", ddl.rstrip()]
        if data:
            body.extend(["START TRANSACTION;", data.rstrip(), "COMMIT;"])
        body.append("SET FOREIGN_KEY_CHECKS=1;")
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


def _build_sqlite_db(rows: dict[str, list[dict[str, Any]]]) -> bytes:
    """生成仅含该批次数据的独立 SQLite 文件（在临时文件中构建后读回）。"""
    handle, raw_path = tempfile.mkstemp(prefix="menu2db-delivery-", suffix=".db")
    os.close(handle)
    path = Path(raw_path)
    engine = None
    try:
        engine = create_engine(f"sqlite:///{path.as_posix()}", future=True)
        Base.metadata.create_all(bind=engine)
        with engine.begin() as connection:
            for model in MODELS:
                table = model.__table__
                batch_rows = rows[table.name]
                if batch_rows:
                    connection.execute(table.insert(), batch_rows)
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
    rows: dict[str, list[dict[str, Any]]],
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
        "table_counts": {name: len(rows[name]) for name in TABLE_NAMES},
        "files": files,
    }


def build_delivery_package(session: Session, batch_id: int) -> tuple[str, bytes]:
    """构建交付 ZIP，返回（ASCII 文件名, 字节内容）；非 confirmed 批次抛 409。"""
    batch, rows = _collect(session, batch_id)

    dialects = _dialects()
    schema_sql = {name: _render_schema(dialect, name) for name, dialect in dialects.items()}
    data_sql = {name: _render_inserts(dialect, rows) for name, dialect in dialects.items()}
    full_sql = {
        name: _script(name, schema_sql[name], data_sql[name], full=True) for name in dialects
    }
    schema_scripts = {
        name: _script(name, schema_sql[name], None, full=False) for name in dialects
    }

    items = list(session.scalars(select(Item).where(Item.batch_id == batch_id)))
    items.sort(key=lambda item: (item.source_page_index or 0, item.order, item.id))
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
    manifest = _manifest(batch, rows, files)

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
