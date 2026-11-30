"""确认批次的交付包导出测试。"""

from __future__ import annotations

import io
import json
import sqlite3
import zipfile


def _confirmed_batch(client, make_batch, extraction):
    batch_id, _ = make_batch(text_fixture=extraction)
    response = client.post(f"/api/batches/{batch_id}/confirm", json={"reviewed_all": True})
    assert response.status_code == 201, response.text
    return batch_id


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
    assert manifest["table_counts"]["items"] > 0

    db_path = tmp_path / "delivery.db"
    db_path.write_bytes(archive.read(f"menu2db-batch-{batch_id}.db"))
    con = sqlite3.connect(db_path)
    try:
        assert con.execute("select count(*) from batches").fetchone()[0] == 1
        assert con.execute("select count(*) from items").fetchone()[0] == manifest["table_counts"]["items"]
    finally:
        con.close()

    import_path = tmp_path / "import.db"
    con = sqlite3.connect(import_path)
    try:
        con.executescript(archive.read("sql/full-sqlite.sql").decode("utf-8"))
        assert con.execute("select count(*) from items").fetchone()[0] == manifest["table_counts"]["items"]
        assert con.execute("pragma foreign_key_check").fetchall() == []
    finally:
        con.close()

    mysql_sql = archive.read("sql/full-mysql.sql").decode("utf-8")
    pg_sql = archive.read("sql/full-postgresql.sql").decode("utf-8")
    assert "CREATE TABLE" in mysql_sql and "INSERT INTO" in mysql_sql
    assert "CREATE TABLE" in pg_sql and "INSERT INTO" in pg_sql and "setval" in pg_sql
