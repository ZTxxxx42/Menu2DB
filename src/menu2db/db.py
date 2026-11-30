"""数据库引擎、会话与初始化。SQLite 使用 WAL / busy_timeout / 外键约束。

引擎与会话工厂以“代理”形式对外暴露，支持运行时原子切换后端：
``from .db import SessionLocal`` 拿到的代理在切换后依旧创建新引擎上的会话。
"""

from __future__ import annotations

import json
import logging
import os
import threading
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from sqlalchemy import create_engine, event, text, update
from sqlalchemy import inspect as sa_inspect
from sqlalchemy.engine import URL, Engine, make_url
from sqlalchemy.orm import DeclarativeBase, Session, sessionmaker

from .config import Settings, get_settings

logger = logging.getLogger(__name__)

SQLITE_CONNECT_ARGS = {"check_same_thread": False, "timeout": 30}
CONNECT_TIMEOUT = 5
SETTINGS_FILENAME = "db_settings.json"
BACKENDS: tuple[dict[str, str], ...] = (
    {"id": "sqlite", "label": "SQLite"},
    {"id": "mysql", "label": "MySQL"},
    {"id": "postgresql", "label": "PostgreSQL"},
)
BACKEND_LABELS = {item["id"]: item["label"] for item in BACKENDS}


class Base(DeclarativeBase):
    pass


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


def _connect_args(url: URL) -> dict[str, Any]:
    backend = url.get_backend_name()
    if backend == "sqlite":
        return dict(SQLITE_CONNECT_ARGS)
    if backend in ("mysql", "postgresql"):
        return {"connect_timeout": CONNECT_TIMEOUT}
    return {}


def build_engine(url: str | URL) -> Engine:
    """按 URL 创建引擎；SQLite 自动挂载 WAL/外键/busy_timeout。"""
    parsed = url if isinstance(url, URL) else make_url(url)
    engine = create_engine(
        parsed,
        connect_args=_connect_args(parsed),
        pool_pre_ping=True,
        future=True,
    )
    if engine.dialect.name == "sqlite":
        event.listen(engine, "connect", _set_sqlite_pragma)
    return engine


def _make_session_factory(engine: Engine) -> sessionmaker:
    return sessionmaker(bind=engine, autoflush=False, expire_on_commit=False, class_=Session)


@dataclass
class DatabaseState:
    url: str
    engine: Engine
    session_factory: sessionmaker


_state: DatabaseState | None = None
_state_lock = threading.RLock()
_runtime_config: dict[str, Any] = {}


class _EngineProxy:
    """可导入的引擎代理；属性读取始终转发到当前真实引擎。"""

    def __getattr__(self, name: str) -> Any:
        return getattr(_require_state().engine, name)

    def __repr__(self) -> str:
        try:
            return f"<EngineProxy {_state.engine!r}>" if _state else "<EngineProxy uninitialized>"
        except Exception:  # noqa: BLE001 - repr 不应抛错
            return "<EngineProxy>"


class _SessionFactoryProxy:
    """可导入的会话工厂代理；调用时使用当前真实 sessionmaker。"""

    def __call__(self, **kwargs: Any) -> Session:
        return _require_state().session_factory(**kwargs)

    def __getattr__(self, name: str) -> Any:
        return getattr(_require_state().session_factory, name)


engine = _EngineProxy()
SessionLocal = _SessionFactoryProxy()


def _make_state(url: str, engine: Engine | None = None) -> DatabaseState:
    real_engine = engine or build_engine(url)
    return DatabaseState(
        url=url,
        engine=real_engine,
        session_factory=_make_session_factory(real_engine),
    )


def _require_state() -> DatabaseState:
    if _state is None:  # 理论上 import 后必已初始化
        raise RuntimeError("数据库尚未初始化")
    return _state


# ---------------------------------------------------------------------------
# URL / 配置
# ---------------------------------------------------------------------------


def safe_url(url: str | URL) -> str:
    """日志用：隐藏密码的 URL。"""
    try:
        parsed = url if isinstance(url, URL) else make_url(url)
        return parsed.render_as_string(hide_password=True)
    except Exception:  # noqa: BLE001 - 无效 URL 时不要抛错
        return "<invalid-database-url>"


def urls_equal(left: str | URL, right: str | URL) -> bool:
    try:
        a = left if isinstance(left, URL) else make_url(left)
        b = right if isinstance(right, URL) else make_url(right)
    except Exception:  # noqa: BLE001
        return str(left) == str(right)
    return (
        a.drivername,
        a.username,
        a.password,
        a.host,
        a.port,
        a.database,
        tuple(sorted(a.query.items())),
    ) == (
        b.drivername,
        b.username,
        b.password,
        b.host,
        b.port,
        b.database,
        tuple(sorted(b.query.items())),
    )


def fields_from_url(url: str | URL) -> dict[str, Any]:
    parsed = url if isinstance(url, URL) else make_url(url)
    backend = parsed.get_backend_name()
    return {
        "backend": backend,
        "host": parsed.host or "",
        "port": parsed.port,
        "database": parsed.database or "",
        "username": parsed.username or "",
        "password": parsed.password or "",
    }


def current_engine() -> Engine:
    return _require_state().engine


def current_url() -> str:
    return _require_state().url


def current_backend() -> str:
    try:
        return make_url(current_url()).get_backend_name()
    except Exception:  # noqa: BLE001
        return "sqlite"


def runtime_config() -> dict[str, Any]:
    return dict(_runtime_config)


def set_runtime_config(config: dict[str, Any]) -> None:
    global _runtime_config
    _runtime_config = dict(config)


def activate_engine(url: str, engine: Engine | None = None) -> Engine:
    """原子替换当前引擎与会话工厂；旧引擎随后释放连接池。"""
    global _state
    target_url = url if isinstance(url, str) else url.render_as_string(hide_password=False)
    with _state_lock:
        previous = _state
        next_state = _make_state(target_url, engine)
        _state = next_state
    if previous is not None and previous.engine is not next_state.engine:
        try:
            previous.engine.dispose()
        except Exception:
            logger.warning("释放旧数据库连接池失败", exc_info=True)
    logger.info(
        "数据库引擎已切换：%s -> %s",
        safe_url(previous.url) if previous else "-",
        safe_url(target_url),
    )
    return next_state.engine


def sqlite_target_path(settings: Settings) -> Path:
    """运行时 SQLite 固定目标：data/menu2db.db。"""
    return Path(settings.data_dir) / "menu2db.db"


def settings_file_path(settings: Settings) -> Path:
    return Path(settings.data_dir) / SETTINGS_FILENAME


def read_saved_settings(settings: Settings) -> dict[str, Any] | None:
    path = settings_file_path(settings)
    try:
        raw = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return None
    except OSError:
        logger.warning("读取数据库配置文件失败：%s", path, exc_info=True)
        return None
    try:
        data = json.loads(raw)
    except json.JSONDecodeError:
        logger.warning("数据库配置文件不是合法 JSON：%s", path)
        return None
    return data if isinstance(data, dict) else None


def save_saved_settings(settings: Settings, url: str, config: dict[str, Any]) -> Path:
    """持久化数据库配置（含密码）；仅写本机文件，不写日志。"""
    path = settings_file_path(settings)
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "backend": config.get("backend"),
        "database_url": url,
        "host": config.get("host") or "",
        "port": config.get("port"),
        "database": config.get("database") or "",
        "username": config.get("username") or "",
        "password": config.get("password") or "",
    }
    tmp_path = path.with_name(path.name + ".tmp")
    tmp_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    try:
        os.chmod(tmp_path, 0o600)
    except OSError:
        pass
    os.replace(tmp_path, path)
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass
    return path


def _resolve_initial_database(settings: Settings) -> tuple[str, dict[str, Any]]:
    """启动时优先使用 data/db_settings.json，连接失败则回退环境配置。"""
    saved = read_saved_settings(settings)
    saved_url = saved.get("database_url") if saved else None
    if isinstance(saved_url, str) and saved_url.strip():
        url = saved_url.strip()
        probe_engine: Engine | None = None
        try:
            probe_engine = build_engine(url)
            with probe_engine.connect() as connection:
                connection.execute(text("SELECT 1"))
        except Exception:  # noqa: BLE001 - 保存配置不可用不能阻止启动
            logger.warning(
                "保存的数据库配置无法连接，已回退环境配置：%s", safe_url(url)
            )
        else:
            logger.info("使用保存的数据库配置：%s", safe_url(url))
            config = fields_from_url(url)
            for key in ("backend", "host", "port", "database", "username", "password"):
                if key in saved and saved[key] is not None:
                    config[key] = saved[key]
            return url, config
        finally:
            if probe_engine is not None:
                try:
                    probe_engine.dispose()
                except Exception:  # noqa: BLE001, S110 - 释放探测连接失败不影响启动
                    pass
    fallback = settings.database_url
    logger.info("使用环境数据库配置：%s", safe_url(fallback))
    return fallback, fields_from_url(fallback)


_settings = get_settings()
_initial_url, _initial_config = _resolve_initial_database(_settings)
_state = _make_state(_initial_url)
_runtime_config = _initial_config


# ---------------------------------------------------------------------------
# 目录 / schema / 会话
# ---------------------------------------------------------------------------


def _sqlite_file_path(url: str | URL) -> Path | None:
    parsed = url if isinstance(url, URL) else make_url(url)
    if parsed.get_backend_name() != "sqlite":
        return None
    database = parsed.database
    if not database or database == ":memory:":
        return None
    return Path(database)


def ensure_directories() -> None:
    """确保 data 目录、data/batches、data/backups 与 SQLite 文件目录存在。"""
    settings = get_settings()
    data_dir = Path(settings.data_dir)
    data_dir.mkdir(parents=True, exist_ok=True)
    (data_dir / "batches").mkdir(parents=True, exist_ok=True)
    (data_dir / "backups").mkdir(parents=True, exist_ok=True)
    db_file = _sqlite_file_path(current_url())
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


def _ensure_schema_upgrades(engine: Engine) -> None:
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


def ensure_schema(target: Engine | None = None) -> None:
    """在指定（默认当前）引擎上建表并补齐旧库列。"""
    from . import models  # noqa: F401  确保模型已注册

    bind = target or current_engine()
    Base.metadata.create_all(bind=bind)
    _ensure_schema_upgrades(bind)


def init_db() -> None:
    ensure_directories()
    ensure_schema()
    reset_interrupted_pages()


def get_session() -> Iterator[Session]:
    session = SessionLocal()
    try:
        yield session
    finally:
        session.close()


def check_db() -> bool:
    try:
        with current_engine().connect() as connection:
            connection.execute(text("SELECT 1"))
        return True
    except Exception:
        logger.exception("数据库健康检查失败")
        return False
