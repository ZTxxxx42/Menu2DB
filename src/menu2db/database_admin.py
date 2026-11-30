"""运行时数据库切换：配置描述、连通性测试、SQLite 备份、跨库迁移与导出。

设计要点：
- 所有切换动作在 ``pipeline.write_lock()`` 与 Job 注册表空闲锁内执行，避免写入与迁移交错。
- 目标库必须为空（五表行数全为 0）；迁移在目标库单事务中完成并校验行数。
- 备份、迁移任一失败都不切换当前连接；迁移成功后原子替换引擎/会话工厂。
"""

from __future__ import annotations

import logging
import os
import tempfile
import threading
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from sqlalchemy import func, select, text
from sqlalchemy import inspect as sa_inspect
from sqlalchemy.engine import URL, Connection, Engine, make_url

from . import db, pipeline
from .config import Settings, get_settings
from .errors import ApiError
from .models import Batch, Category, DraftItem, Item, Page

logger = logging.getLogger(__name__)

# 外键顺序：batches -> pages -> categories -> draft_items -> items
COPY_ORDER = (Batch, Page, Category, DraftItem, Item)
TABLE_KEYS = ("batches", "pages", "categories", "draft_items", "items")
_EMPTY_COUNTS: dict[str, int] = {key: 0 for key in TABLE_KEYS}

_switch_lock = threading.Lock()


# ---------------------------------------------------------------------------
# 配置描述
# ---------------------------------------------------------------------------


def table_counts(bind: Engine | None = None, *, strict: bool = False) -> dict[str, int]:
    """统计五张业务表行数；表不存在按 0 计。"""
    target = bind or db.current_engine()
    counts = dict(_EMPTY_COUNTS)
    try:
        inspector = sa_inspect(target)
        existing = set(inspector.get_table_names())
        with target.connect() as connection:
            for model in COPY_ORDER:
                name = model.__tablename__
                if name in existing:
                    counts[name] = int(
                        connection.scalar(
                            select(func.count()).select_from(model.__table__)
                        )
                        or 0
                    )
    except Exception:
        if strict:
            raise
        logger.warning("读取数据表行数失败", exc_info=True)
        return dict(_EMPTY_COUNTS)
    return counts


def _sqlite_display_path(settings: Settings, url: str, backend: str) -> str:
    if backend == "sqlite":
        try:
            parsed = make_url(url)
            if parsed.database and parsed.database != ":memory:":
                return str(Path(parsed.database).resolve())
        except Exception:  # noqa: BLE001, S110 - 展示用路径解析失败时回退固定目标
            pass
    return str(db.sqlite_target_path(settings))


def _current_label(settings: Settings, backend: str, config: dict[str, Any]) -> str:
    if backend == "sqlite":
        return f"SQLite：{_sqlite_display_path(settings, db.current_url(), backend)}"
    label = db.BACKEND_LABELS.get(backend, backend)
    host = config.get("host") or ""
    port = config.get("port") or ""
    database = config.get("database") or ""
    return f"{label}：{host}:{port}/{database}"


def describe(settings: Settings | None = None) -> dict[str, Any]:
    """GET /api/settings/database 的脱敏配置（绝不包含密码/完整连接串）。"""
    app_settings = settings or get_settings()
    backend = db.current_backend()
    config = db.runtime_config()
    if not config:
        config = db.fields_from_url(db.current_url())
    if backend == "sqlite":
        # SQLite 主机等字段不适用；文件路径统一通过 sqlite_path 暴露。
        host, port, database, username, password_set = "", None, "", "", False
    else:
        host = config.get("host") or ""
        port = config.get("port")
        database = config.get("database") or ""
        username = config.get("username") or ""
        password_set = bool(config.get("password"))
    return {
        "backend": backend,
        "current": _current_label(app_settings, backend, config),
        "sqlite_path": _sqlite_display_path(app_settings, db.current_url(), backend),
        "host": host,
        "port": port,
        "database": database,
        "username": username,
        "password_set": password_set,
        "backends": [dict(item) for item in db.BACKENDS],
        "table_counts": table_counts(strict=False),
    }


# ---------------------------------------------------------------------------
# URL 构造与连通性测试
# ---------------------------------------------------------------------------


def _target_url(payload: Any, settings: Settings) -> tuple[URL, str]:
    """按请求构造目标 URL；SQLite 固定使用 data/menu2db.db。"""
    backend = str(payload.backend)
    if backend == "sqlite":
        return URL.create("sqlite", database=str(db.sqlite_target_path(settings))), backend
    if backend == "mysql":
        drivername, default_port = "mysql+pymysql", 3306
    elif backend == "postgresql":
        drivername, default_port = "postgresql+psycopg", 5432
    else:
        raise ApiError(400, "invalid_database_settings", f"不支持的数据库类型：{backend}")

    host = (getattr(payload, "host", None) or "").strip()
    database = (getattr(payload, "database", None) or "").strip()
    if not host:
        raise ApiError(400, "invalid_database_settings", "请填写数据库主机地址")
    if not database:
        raise ApiError(400, "invalid_database_settings", "请填写数据库名称")
    username = (getattr(payload, "username", None) or "").strip() or None
    password = getattr(payload, "password", None) or ""
    if not password:
        # 前端密码留空表示沿用已保存密码；首次切换则会在连接阶段报错。
        password = str(db.runtime_config().get("password") or "")
    port = getattr(payload, "port", None) or default_port
    return (
        URL.create(
            drivername,
            username=username,
            password=password,
            host=host,
            port=port,
            database=database,
        ),
        backend,
    )


def _sanitize_message(exc: BaseException, password: str | None) -> str:
    message = f"{type(exc).__name__}: {exc}"[:300]
    if password:
        message = message.replace(password, "***")
    return message


def _test_sqlite(url: URL) -> dict[str, Any]:
    path = Path(url.database or ":memory:")
    if path.exists():
        engine: Engine | None = None
        try:
            engine = db.build_engine(url)
            with engine.connect() as connection:
                connection.execute(text("SELECT 1"))
            return {"ok": True, "message": f"SQLite 可用：{path}"}
        except Exception as exc:  # noqa: BLE001
            return {"ok": False, "message": _sanitize_message(exc, None)}
        finally:
            if engine is not None:
                engine.dispose()
    parent = path.parent if str(path.parent) else Path(".")
    if not parent.exists():
        return {"ok": False, "message": f"目录不存在：{parent}"}
    try:
        with tempfile.NamedTemporaryFile(dir=str(parent), suffix=".db-test", delete=True):
            pass
    except OSError as exc:
        return {"ok": False, "message": f"目录不可写：{_sanitize_message(exc, None)}"}
    return {"ok": True, "message": f"SQLite 可用：{path}"}


def test_connection(payload: Any, settings: Settings | None = None) -> dict[str, Any]:
    """POST /api/settings/database/test：失败也返回 200 + ok=false。"""
    app_settings = settings or get_settings()
    if payload is None:
        # 未带表单时测试当前配置（密码仅来自本机内存，不回显）。
        config = db.runtime_config() or db.fields_from_url(db.current_url())
        payload = SimpleNamespace(
            backend=config.get("backend") or db.current_backend(),
            host=config.get("host"),
            port=config.get("port"),
            database=config.get("database"),
            username=config.get("username"),
            password=config.get("password"),
        )
    try:
        url, backend = _target_url(payload, app_settings)
    except ApiError as exc:
        return {"ok": False, "message": exc.message}
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "message": _sanitize_message(exc, None)}

    if backend == "sqlite":
        return _test_sqlite(url)

    password = getattr(payload, "password", None)
    engine: Engine | None = None
    try:
        engine = db.build_engine(url)
        with engine.connect() as connection:
            connection.execute(text("SELECT 1"))
        label = db.BACKEND_LABELS.get(backend, backend)
        return {"ok": True, "message": f"{label} 连接成功"}
    except Exception as exc:  # noqa: BLE001 - 连接失败统一 ok=false
        logger.warning("数据库连接测试失败：%s", db.safe_url(url))
        return {"ok": False, "message": _sanitize_message(exc, password)}
    finally:
        if engine is not None:
            engine.dispose()


# ---------------------------------------------------------------------------
# 备份与迁移
# ---------------------------------------------------------------------------


def _counts_on(connection: Connection) -> dict[str, int]:
    return {
        model.__tablename__: int(
            connection.scalar(select(func.count()).select_from(model.__table__)) or 0
        )
        for model in COPY_ORDER
    }


def _copy_tables(source: Engine, target: Engine) -> None:
    """按外键顺序复制全部行（保留主键），写入 target 的当前事务。"""
    rows_by_table: list[tuple[Any, list[dict[str, Any]]]] = []
    with source.connect() as source_connection:
        for model in COPY_ORDER:
            rows = [
                dict(row)
                for row in source_connection.execute(
                    select(model.__table__)
                ).mappings()
            ]
            rows_by_table.append((model, rows))
    expected = {model.__tablename__: len(rows) for model, rows in rows_by_table}
    with target.begin() as target_connection:
        for model, rows in rows_by_table:
            if rows:
                target_connection.execute(model.__table__.insert(), rows)
        _reset_id_sequences(target_connection, target.dialect.name)
        actual = _counts_on(target_connection)
        if actual != expected:
            # 在事务内抛错 -> 回滚，目标库保持为空
            raise RuntimeError(f"迁移后行数不一致：目标 {actual}，源 {expected}")


def _reset_id_sequences(connection: Connection, dialect: str) -> None:
    """PostgreSQL 显式插入主键后重置序列，避免后续自增冲突。"""
    if dialect != "postgresql":
        return
    for table in TABLE_KEYS:
        connection.execute(
            text(
                f"SELECT setval(pg_get_serial_sequence('{table}', 'id'), "
                f"COALESCE((SELECT MAX(id) FROM {table}), 0) + 1, false)"
            )
        )


def _backup_path(settings: Settings) -> Path:
    directory = Path(settings.data_dir) / "backups"
    directory.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    path = directory / f"menu2db-backup-{stamp}.db"
    suffix = 1
    while path.exists():
        path = directory / f"menu2db-backup-{stamp}-{suffix}.db"
        suffix += 1
    return path


def _write_sqlite_snapshot(path: Path, expected: dict[str, int]) -> None:
    """把当前数据库快照写成独立 SQLite 文件，并校验行数。"""
    engine: Engine | None = None
    succeeded = False
    try:
        engine = db.build_engine(URL.create("sqlite", database=str(path)))
        db.ensure_schema(engine)
        _copy_tables(db.current_engine(), engine)
        actual = table_counts(engine, strict=True)
        if actual != expected:
            raise RuntimeError(f"备份行数不一致：备份 {actual}，源 {expected}")
        succeeded = True
    finally:
        if engine is not None:
            engine.dispose()
        if not succeeded:
            # Windows 上必须先释放 SQLite 文件句柄，再删除半成品备份。
            try:
                path.unlink(missing_ok=True)
            except OSError:
                logger.warning("清理未完成的备份文件失败：%s", path)


# ---------------------------------------------------------------------------
# 切换
# ---------------------------------------------------------------------------


def _config_for(payload: Any, target_url: str, backend: str) -> dict[str, Any]:
    config = db.fields_from_url(target_url)
    config["backend"] = backend
    password = getattr(payload, "password", None)
    if password:
        config["password"] = password
    if backend == "sqlite":
        config.update({"host": "", "port": None, "username": "", "password": ""})
    return config


def switch_database(payload: Any, settings: Settings | None = None) -> dict[str, Any]:
    """PUT /api/settings/database：备份 -> 迁移 -> 持久化 -> 原子切换。"""
    app_settings = settings or get_settings()
    if not getattr(payload, "migrate", True):
        raise ApiError(
            400,
            "migration_required",
            "切换数据库必须同时迁移现有数据（migrate=true）",
        )
    target_url, backend = _target_url(payload, app_settings)
    target_string = target_url.render_as_string(hide_password=False)

    with _switch_lock, pipeline.write_lock(), pipeline.registry.idle_guard() as idle:
        if not idle:
            raise ApiError(
                409,
                "database_busy",
                "识别/结构化任务仍在运行，请等待完成后再切换数据库",
            )
        return _perform_switch(payload, app_settings, target_url, target_string, backend)


def _perform_switch(
    payload: Any,
    settings: Settings,
    target_url: URL,
    target_string: str,
    backend: str,
) -> dict[str, Any]:
    password = getattr(payload, "password", None)

    # 当前已是目标 SQLite（相对/绝对路径指向同一文件）视为无操作成功。
    if backend == "sqlite" and db.current_backend() == "sqlite":
        try:
            current_path = Path(make_url(db.current_url()).database or "").resolve()
            target_path = Path(target_url.database or "").resolve()
        except OSError:
            current_path = target_path = None
        if current_path is not None and current_path == target_path:
            counts = table_counts(strict=False)
            return {
                "ok": True,
                "database": describe(settings),
                "migrated": counts,
                "backup": None,
            }

    target_engine = _connect_target(target_url, password)
    try:
        existing = table_counts(target_engine, strict=True)
        if any(existing.values()):
            raise ApiError(
                409,
                "database_not_empty",
                "目标数据库非空（应用五张表必须全部为 0 行），请先清空后再切换",
                {"table_counts": existing},
            )

        try:
            db.ensure_schema(target_engine)
        except Exception as exc:
            raise ApiError(
                400,
                "database_connect_failed",
                f"目标数据库初始化失败：{_sanitize_message(exc, password)}",
            ) from exc

        source_counts = table_counts(strict=True)
        backup_path = _backup_path(settings)
        try:
            _write_sqlite_snapshot(backup_path, source_counts)
        except Exception as exc:
            logger.exception("数据库切换前备份失败")
            raise ApiError(
                500,
                "database_backup_failed",
                f"备份当前数据失败，未切换数据库：{_sanitize_message(exc, password)}",
            ) from exc

        try:
            _copy_tables(db.current_engine(), target_engine)
        except Exception as exc:
            logger.exception("数据库迁移失败")
            raise ApiError(
                500,
                "database_migrate_failed",
                f"迁移数据失败，当前连接保持不变：{_sanitize_message(exc, password)}",
            ) from exc

        config = _config_for(payload, target_string, backend)
        try:
            db.save_saved_settings(settings, target_string, config)
        except Exception as exc:
            logger.exception("保存数据库配置失败")
            raise ApiError(
                500,
                "database_settings_save_failed",
                f"迁移已完成但保存配置失败，当前连接未切换：{_sanitize_message(exc, password)}",
            ) from exc

        db.activate_engine(target_string, engine=target_engine)
        db.set_runtime_config(config)
        migrated = table_counts(strict=True)
        logger.info(
            "数据库已切换为 %s，迁移行数 %s，备份 %s",
            db.safe_url(target_string),
            migrated,
            backup_path,
        )
        return {
            "ok": True,
            "database": describe(settings),
            "migrated": migrated,
            "backup": str(backup_path),
        }
    except ApiError:
        target_engine.dispose()
        raise
    except Exception as exc:
        target_engine.dispose()
        logger.exception("数据库切换失败")
        raise ApiError(
            500,
            "database_switch_failed",
            f"数据库切换失败，当前连接保持不变：{_sanitize_message(exc, password)}",
        ) from exc


def _connect_target(url: URL, password: str | None) -> Engine:
    engine: Engine | None = None
    try:
        engine = db.build_engine(url)
        with engine.connect() as connection:
            connection.execute(text("SELECT 1"))
        return engine
    except Exception as exc:
        if engine is not None:
            engine.dispose()
        logger.warning("目标数据库连接失败：%s", db.safe_url(url))
        raise ApiError(
            400,
            "database_connect_failed",
            f"目标数据库连接失败：{_sanitize_message(exc, password)}",
        ) from exc


# ---------------------------------------------------------------------------
# 导出
# ---------------------------------------------------------------------------


def export_sqlite_snapshot(settings: Settings | None = None) -> Path:
    """把当前数据库导出为临时 SQLite .db 文件，返回路径（调用方负责删除）。"""
    app_settings = settings or get_settings()
    data_dir = Path(app_settings.data_dir)
    data_dir.mkdir(parents=True, exist_ok=True)
    handle, raw_path = tempfile.mkstemp(prefix="menu2db-export-", suffix=".db", dir=str(data_dir))
    os.close(handle)
    path = Path(raw_path)
    engine: Engine | None = None
    try:
        engine = db.build_engine(URL.create("sqlite", database=str(path)))
        db.ensure_schema(engine)
        with pipeline.write_lock():
            _copy_tables(db.current_engine(), engine)
    except Exception as exc:
        if engine is not None:
            engine.dispose()
        path.unlink(missing_ok=True)
        logger.exception("导出数据库失败")
        raise ApiError(
            500,
            "database_export_failed",
            f"导出数据库失败：{_sanitize_message(exc, '')}",
        ) from exc
    finally:
        if engine is not None:
            engine.dispose()
    return path


def export_filename() -> str:
    return f"menu2db-{datetime.now().strftime('%Y%m%d-%H%M%S')}.db"


def cleanup_temp_file(path: str) -> None:
    """FileResponse 发送完毕后清理临时文件。"""
    try:
        Path(path).unlink(missing_ok=True)
    except OSError:
        logger.warning("清理导出临时文件失败：%s", path)
