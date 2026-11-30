"""数据库设置、切换保护与 .db 导出测试。"""

from __future__ import annotations

import sqlite3
from datetime import datetime
from pathlib import Path

from sqlalchemy.engine import make_url

from menu2db import db, pipeline
from menu2db.models import Batch


def test_database_settings_are_masked(client):
    response = client.get("/api/settings/database")
    assert response.status_code == 200
    data = response.json()
    assert data["backend"] == "sqlite"
    assert data["backends"] == [
        {"id": "sqlite", "label": "SQLite"},
        {"id": "mysql", "label": "MySQL"},
        {"id": "postgresql", "label": "PostgreSQL"},
    ]
    assert data["password_set"] is False
    assert "password" not in data
    assert "database_url" not in data


def test_database_connection_test_for_sqlite(client):
    response = client.post("/api/settings/database/test", json={"backend": "sqlite"})
    assert response.status_code == 200
    assert response.json()["ok"] is True


def test_switching_to_current_sqlite_is_noop(client, monkeypatch):
    current_path = Path(make_url(db.current_url()).database or "")
    monkeypatch.setattr(db, "sqlite_target_path", lambda settings: current_path)
    response = client.put("/api/settings/database", json={"backend": "sqlite", "migrate": True})
    assert response.status_code == 200
    assert response.json()["ok"] is True
    assert response.json()["backup"] is None


def test_switching_database_rejects_active_jobs(client, tmp_path, monkeypatch):
    monkeypatch.setattr(db, "sqlite_target_path", lambda settings: tmp_path / "target.db")
    pipeline.registry.start(999999, [1])
    response = client.put("/api/settings/database", json={"backend": "sqlite", "migrate": True})
    assert response.status_code == 409
    assert response.json()["error"]["code"] == "database_busy"


def test_switching_database_rejects_nonempty_target(client, tmp_path, monkeypatch):
    target = tmp_path / "target.db"
    engine = db.build_engine(f"sqlite:///{target.as_posix()}")
    db.ensure_schema(engine)
    with engine.begin() as connection:
        connection.execute(
            Batch.__table__.insert(),
            {
                "title": "已有数据",
                "status": "ready",
                "source_kind": "images",
                "page_count": 0,
                "extract_mode": "ocr_llm",
                "provider": None,
                "model": None,
                "note": "",
                "created_at": datetime.now(),
                "updated_at": datetime.now(),
                "confirmed_at": None,
            },
        )
    engine.dispose()
    monkeypatch.setattr(db, "sqlite_target_path", lambda settings: target)
    response = client.put("/api/settings/database", json={"backend": "sqlite", "migrate": True})
    assert response.status_code == 409
    assert response.json()["error"]["code"] == "database_not_empty"


def test_export_database_returns_readable_sqlite(client, tmp_path):
    response = client.get("/api/database/export.db")
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("application/vnd.sqlite3")
    assert response.content.startswith(b"SQLite format 3\x00")

    temp_path = tmp_path / "test-export.db"
    temp_path.write_bytes(response.content)
    try:
        con = sqlite3.connect(temp_path)
        try:
            tables = {
                row[0]
                for row in con.execute(
                    "select name from sqlite_master where type='table'"
                )
            }
            assert {"batches", "pages", "categories", "draft_items", "items"} <= tables
        finally:
            con.close()
    finally:
        temp_path.unlink(missing_ok=True)
