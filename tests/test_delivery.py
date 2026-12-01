"""确认批次的交付包导出测试。

交付契约为「只含一张业务表 items」的独立交付包：
- 内置 .db 与三方言 SQL 仅含 items 一张表（无外键、无索引）；
- manifest 的 table_counts 仅含 items；
- full-*.sql 不掺入应用内部表/字段。
"""

from __future__ import annotations

import io
import json
import sqlite3
import zipfile

# 新交付契约：items 表的 14 列（顺序固定）。
ITEM_COLUMNS = [
    "id",
    "category_name",
    "name",
    "spec",
    "description",
    "price_text",
    "price_kind",
    "price_min_cents",
    "price_max_cents",
    "currency",
    "unit",
    "sort_order",
    "extra",
    "source_page_index",
]

# 不应出现在交付 SQL 中的应用内部表名与字段名。
INTERNAL_NAMES = (
    "batches",
    "pages",
    "draft_items",
    "raw_ocr",
    "original_name",
    "confidence",
    "batch_id",
    "category_id",
    "draft_item_id",
    "warnings",
)


def _confirmed_batch(client, make_batch, extraction):
    batch_id, _ = make_batch(text_fixture=extraction)
    response = client.post(f"/api/batches/{batch_id}/confirm", json={"reviewed_all": True})
    assert response.status_code == 201, response.text
    return batch_id


def _user_tables(con: sqlite3.Connection) -> list[str]:
    rows = con.execute(
        "select name from sqlite_master where type='table' and name not like 'sqlite_%'"
    ).fetchall()
    return [name for (name,) in rows]


def _open_db(path, payload: bytes) -> sqlite3.Connection:
    path.write_bytes(payload)
    return sqlite3.connect(path)


def test_delivery_requires_confirmed_batch(client, make_batch, clean_extraction):
    batch_id, _ = make_batch(text_fixture=clean_extraction)
    response = client.get(f"/api/batches/{batch_id}/delivery.zip")
    assert response.status_code == 409
    assert response.json()["error"]["code"] == "batch_not_confirmed"


def test_delivery_package_contains_db_sql_and_data(client, make_batch, clean_extraction, tmp_path):
    batch_id = _confirmed_batch(client, make_batch, clean_extraction)
    response = client.get(f"/api/batches/{batch_id}/delivery.zip")
    assert response.status_code == 200
    assert response.headers["content-type"] == "application/zip"

    archive = zipfile.ZipFile(io.BytesIO(response.content))
    names = set(archive.namelist())
    assert f"menu2db-batch-{batch_id}.db" in names
    for dialect in ("sqlite", "mysql", "postgresql"):
        assert f"sql/schema-{dialect}.sql" in names
        assert f"sql/full-{dialect}.sql" in names
    assert {"data/items.csv", "data/items.xlsx", "manifest.json"} <= names

    manifest = json.loads(archive.read("manifest.json"))
    assert manifest["batch"]["id"] == batch_id
    assert manifest["batch"]["status"] == "confirmed"

    # 交付 .db：只有一张用户表 items，列集合与契约一致，无外键/索引。
    con = _open_db(tmp_path / "delivery.db", archive.read(f"menu2db-batch-{batch_id}.db"))
    try:
        assert _user_tables(con) == ["items"]
        columns = [row[1] for row in con.execute("pragma table_info(items)")]
        assert columns == ITEM_COLUMNS
        assert con.execute("pragma foreign_key_list(items)").fetchall() == []
        assert con.execute("pragma index_list(items)").fetchall() == []
        db_count = con.execute("select count(*) from items").fetchone()[0]
    finally:
        con.close()

    assert manifest["table_counts"] == {"items": db_count}
    assert db_count > 0

    # full-sqlite.sql 在空库执行后：同样只有 items，行数与 manifest 一致。
    con = sqlite3.connect(tmp_path / "import.db")
    try:
        con.executescript(archive.read("sql/full-sqlite.sql").decode("utf-8"))
        assert _user_tables(con) == ["items"]
        assert con.execute("select count(*) from items").fetchone()[0] == manifest["table_counts"]["items"]
    finally:
        con.close()

    for dialect in ("sqlite", "mysql", "postgresql"):
        schema_sql = archive.read(f"sql/schema-{dialect}.sql").decode("utf-8")
        assert "CREATE TABLE items" in schema_sql
        for internal in ("CREATE TABLE batches", "CREATE TABLE pages", "CREATE TABLE draft_items"):
            assert internal not in schema_sql

    mysql_sql = archive.read("sql/full-mysql.sql").decode("utf-8")
    pg_sql = archive.read("sql/full-postgresql.sql").decode("utf-8")
    sqlite_sql = archive.read("sql/full-sqlite.sql").decode("utf-8")
    for label, sql in (("sqlite", sqlite_sql), ("mysql", mysql_sql), ("postgresql", pg_sql)):
        assert "CREATE TABLE items" in sql
        assert "INSERT INTO" in sql
        assert "FOREIGN KEY" not in sql
        assert "CREATE INDEX" not in sql
        for internal in INTERNAL_NAMES:
            assert internal not in sql, f"{label} 交付 SQL 不应包含内部名 {internal}"

    assert "setval(pg_get_serial_sequence('items', 'id')" in pg_sql
