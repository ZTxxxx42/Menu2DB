"""数据库引擎、会话与初始化。SQLite 使用 WAL / busy_timeout / 外键约束。"""

from __future__ import annotations

import logging
from collections.abc import Iterator
from pathlib import Path

from sqlalchemy import create_engine, event, text, update
from sqlalchemy import inspect as sa_inspect
from sqlalchemy.engine import Engine, make_url
from sqlalchemy.orm import DeclarativeBase, Session, sessionmaker

from .config import get_settings

logger = logging.getLogger(__name__)

SQLITE_CONNECT_ARGS = {"check_same_thread": False, "timeout": 30}


class Base(DeclarativeBase):
    pass


def _build_engine(url: str) -> Engine:
    connect_args = SQLITE_CONNECT_ARGS if url.startswith("sqlite") else {}
    return create_engine(url, connect_args=connect_args, pool_pre_ping=True, future=True)


_settings = get_settings()
engine = _build_engine(_settings.database_url)

if engine.dialect.name == "sqlite":

    @event.listens_for(engine, "connect")
    def _set_sqlite_pragma(dbapi_connection, connection_record) -> None:
        cursor = dbapi_connection.cursor()
        try:
            for statement in (
                "PRAGMA journal_mode=WAL",
                "PRAGMA synchronous=NORMAL",
                "PRAGMA foreign_keys=ON",
                "PRAGMA busy_timeout=5000",
            ):
                cursor.execute(statement)
            cursor.fetchall()
        finally:
            cursor.close()


SessionLocal = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False, class_=Session)


def _sqlite_file_path(url: str) -> Path | None:
    parsed = make_url(url)
    if parsed.get_backend_name() != "sqlite":
        return None
    database = parsed.database
    if not database or database == ":memory:":
        return None
    return Path(database)


def ensure_directories() -> None:
    """确保 DATA_DIR、data/batches 与 SQLite 文件所在目录存在。"""
    settings = get_settings()
    Path(settings.data_dir).mkdir(parents=True, exist_ok=True)
    (Path(settings.data_dir) / "batches").mkdir(parents=True, exist_ok=True)
    db_file = _sqlite_file_path(settings.database_url)
    if db_file is not None and db_file.parent != Path(""):
        db_file.parent.mkdir(parents=True, exist_ok=True)


def reset_interrupted_pages() -> int:
    """把上次进程残留的 running 页置为 failed。"""
    from .models import Page

    with SessionLocal() as session:
        result = session.execute(
            update(Page)
            .where(Page.status == "running")
            .values(status="failed", error="上次识别被中断")
        )
        session.commit()
        if result.rowcount:
            logger.warning("启动恢复：%s 个识别中的页已置为失败", result.rowcount)
        return result.rowcount


def _ensure_schema_upgrades() -> None:
    """轻量兼容旧库：create_all 不会给已有表加列，这里补齐新增列（通用 SQL）。"""
    inspector = sa_inspect(engine)
    tables = set(inspector.get_table_names())
    additions = {
        ("pages", "raw_ocr"): "TEXT",
        ("pages", "raw_secondary"): "TEXT",
        ("pages", "extract_mode"): "VARCHAR(20) NOT NULL DEFAULT 'ocr_llm'",
        ("batches", "extract_mode"): "VARCHAR(20) NOT NULL DEFAULT 'ocr_llm'",
    }
    existing: dict[str, set[str]] = {}
    for table in {table for table, _ in additions}:
        if table in tables:
            existing[table] = {column["name"] for column in inspector.get_columns(table)}
    for (table, column), ddl in additions.items():
        if table not in existing or column in existing[table]:
            continue
        with engine.begin() as connection:
            connection.execute(text(f"ALTER TABLE {table} ADD COLUMN {column} {ddl}"))
        logger.info("数据库升级：%s 表已补充 %s 列", table, column)


def init_db() -> None:
    from . import models  # noqa: F401  确保模型已注册

    ensure_directories()
    Base.metadata.create_all(bind=engine)
    _ensure_schema_upgrades()
    reset_interrupted_pages()


def get_session() -> Iterator[Session]:
    session = SessionLocal()
    try:
        yield session
    finally:
        session.close()


def check_db() -> bool:
    try:
        with engine.connect() as connection:
            connection.execute(text("SELECT 1"))
        return True
    except Exception:
        logger.exception("数据库健康检查失败")
        return False
