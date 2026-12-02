"""本地 OCR 模型存储：缓存目录内容统计与迁移。

只统计目录大小（不读取模型文件），结果带 5 秒缓存，避免每次设置请求都遍历大目录。
迁移仅移动 ``official_models/`` 下的条目，不迁移 ``locks/``、``temp/`` 等可重建内容。
"""

from __future__ import annotations

import logging
import os
import shutil
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any

from .config import Settings, get_settings
from .ocr_settings import PADDLE_VL_MODEL, get_cache_home, save_cache_home

logger = logging.getLogger(__name__)

SIZE_CACHE_SECONDS = 5.0
OFFICIAL_DIR = "official_models"

# PP-OCRv6 检测/识别必须就绪的两个目录，及官方缓存中常见的预处理模型目录。
_PP_REQUIRED_DIRS = ("PP-OCRv6_medium_det", "PP-OCRv6_medium_rec")
_PP_KNOWN_DIRS = (
    "PP-OCRv6_medium_det",
    "PP-OCRv6_medium_rec",
    "PP-DocLayoutV3",
    "PP-LCNet_x1_0_doc_ori",
    "PP-LCNet_x1_0_textline_ori",
    "UVDoc",
)


class CacheDownloadRunning(Exception):
    """模型下载进行中。"""


class CacheJobRunning(Exception):
    """识别/结构化任务进行中。"""


class CacheTargetNotEmpty(Exception):
    """目标目录存在同名条目。"""


class CacheMoveFailed(Exception):
    """迁移过程中发生 I/O 错误（已尽力回滚）。"""


class ModelNotFound(Exception):
    """未知的模型 id。"""


class ModelPathMissing(Exception):
    """模型缓存目录不存在。"""


class OpenModelFailed(Exception):
    """无法调用系统文件管理器。"""


_size_cache: dict[str, tuple[float, int]] = {}
_size_lock = threading.Lock()


# ---------------------------------------------------------------------------
# 目录统计
# ---------------------------------------------------------------------------


def _dir_bytes(path: Path) -> int:
    total = 0
    try:
        for root, _dirs, files in os.walk(path):
            for name in files:
                try:
                    total += (Path(root) / name).stat().st_size
                except OSError:
                    continue
    except OSError:
        return total
    return total


def _cached_dir_bytes(path: Path) -> int:
    key = str(path)
    now = time.monotonic()
    with _size_lock:
        cached = _size_cache.get(key)
        if cached is not None and now - cached[0] < SIZE_CACHE_SECONDS:
            return cached[1]
    size = _dir_bytes(path)
    with _size_lock:
        _size_cache[key] = (now, size)
    return size


def _invalidate_sizes() -> None:
    with _size_lock:
        _size_cache.clear()


def _component_items(models_root: Path, names: tuple[str, ...]) -> list[dict[str, Any]]:
    """每个组成目录一项：名称、路径、是否存在、递归大小。"""
    items: list[dict[str, Any]] = []
    for name in names:
        path = models_root / name
        try:
            present = path.is_dir()
        except OSError:
            present = False
        items.append(
            {
                "name": name,
                "path": str(path),
                "present": present,
                "bytes": _cached_dir_bytes(path) if present else 0,
            }
        )
    return items


def _pp_present(models_root: Path) -> bool:
    for name in _PP_REQUIRED_DIRS:
        directory = models_root / name
        if not directory.is_dir():
            return False
        try:
            if not (directory / "inference.pdiparams").is_file() and not any(
                directory.iterdir()
            ):
                return False
        except OSError:
            return False
    return True


# ---------------------------------------------------------------------------
# 存储快照
# ---------------------------------------------------------------------------


def storage_snapshot(settings: Settings | None = None) -> dict[str, Any]:
    cache_home = get_cache_home(settings)
    models_root = cache_home / OFFICIAL_DIR
    vl_root = models_root / PADDLE_VL_MODEL
    return {
        "cache_home": str(cache_home),
        "models": [
            {
                "id": "paddle_ppocr",
                "label": "PP-OCRv6",
                "path": str(models_root),
                "present": _pp_present(models_root),
                "bytes": _cached_dir_bytes(models_root),
                "items": _component_items(models_root, _PP_KNOWN_DIRS),
            },
            {
                "id": "paddle_vl",
                "label": PADDLE_VL_MODEL,
                "path": str(vl_root),
                "present": (vl_root / "model.safetensors").is_file(),
                "bytes": _cached_dir_bytes(vl_root),
                "items": [],
            },
        ],
    }


# ---------------------------------------------------------------------------
# 打开模型目录
# ---------------------------------------------------------------------------


def _open_path(path: Path) -> None:
    try:
        if sys.platform.startswith("win"):
            os.startfile(str(path))  # type: ignore[attr-defined]
        elif sys.platform == "darwin":
            subprocess.Popen(["open", str(path)])
        else:
            subprocess.Popen(["xdg-open", str(path)])
    except OSError as exc:
        raise OpenModelFailed(f"无法打开目录 {path}：{exc}") from exc


def open_model_folder(model_id: str, settings: Settings | None = None) -> str:
    """按模型 id 打开其缓存目录；只接受快照中的已知 id，不接受任意路径。"""
    snapshot = storage_snapshot(settings)
    model = next((item for item in snapshot["models"] if item["id"] == model_id), None)
    if model is None:
        raise ModelNotFound(f"未知模型：{model_id}")
    path = Path(str(model["path"]))
    if not path.is_dir():
        raise ModelPathMissing(f"模型目录不存在：{path}")
    _open_path(path)
    return str(path)


# ---------------------------------------------------------------------------
# 迁移
# ---------------------------------------------------------------------------


def _norm(path: Path) -> str:
    return os.path.normcase(os.path.abspath(str(path)))


def _validate_target(raw: str, current: Path, *, require_mergeable: bool) -> Path:
    text = str(raw or "").strip()
    if not text:
        raise ValueError("目标目录不能为空")
    target = Path(text).expanduser()
    if not target.is_absolute():
        raise ValueError("目标目录必须是绝对路径")
    if any(not (32 <= ord(char) <= 126) for char in str(target)):
        raise ValueError("目标目录只能包含 ASCII 可打印字符（Paddle 不支持中文路径）")
    if target.exists() and not target.is_dir():
        raise ValueError(f"目标目录不是文件夹：{target}")
    if _norm(target) == _norm(current):
        raise ValueError("目标目录与当前缓存目录相同")
    if require_mergeable and target.is_dir():
        try:
            extras = [child.name for child in target.iterdir() if child.name != OFFICIAL_DIR]
        except OSError as exc:
            raise ValueError(f"无法读取目标目录 {target}：{exc}") from exc
        if extras:
            raise ValueError("目标目录需为空目录，或仅包含 official_models 子目录")
    models_root = target / OFFICIAL_DIR
    try:
        models_root.mkdir(parents=True, exist_ok=True)
        probe = models_root / ".menu2db_write_test"
        probe.write_text("", encoding="ascii")
        probe.unlink()
    except OSError as exc:
        raise ValueError(f"目标目录不可写：{target}（{exc}）") from exc
    return target


def _rollback(moved: list[tuple[Path, Path]]) -> list[str]:
    failed: list[str] = []
    for src, dst in reversed(moved):
        try:
            if dst.exists() and not src.exists():
                src.parent.mkdir(parents=True, exist_ok=True)
                shutil.move(str(dst), str(src))
        except OSError:
            failed.append(src.name)
    return failed


def move_cache_home(
    cache_home: str,
    migrate: bool = True,
    settings: Settings | None = None,
) -> dict[str, Any]:
    """切换缓存目录；migrate=True 时把 official_models/* 迁移过去，False 只保存设置。"""
    settings = settings or get_settings()
    from . import ocr_download, pipeline

    if ocr_download.download_status()["status"] == "running":
        raise CacheDownloadRunning("模型下载进行中，请等待完成后再迁移缓存目录")
    if pipeline.has_active_jobs():
        raise CacheJobRunning("识别/结构化任务仍在运行，请等待完成后再迁移缓存目录")

    current = get_cache_home(settings)
    target = _validate_target(cache_home, current, require_mergeable=migrate)
    old_models = current / OFFICIAL_DIR
    new_models = target / OFFICIAL_DIR

    entries: list[Path] = []
    if migrate and old_models.is_dir():
        try:
            entries = sorted(old_models.iterdir(), key=lambda item: item.name)
        except OSError as exc:
            raise CacheMoveFailed(f"无法读取当前缓存目录 {old_models}：{exc}") from exc

    if migrate:
        collisions = [source.name for source in entries if (new_models / source.name).exists()]
        if collisions:
            raise CacheTargetNotEmpty("目标目录已存在同名条目：" + "、".join(collisions))

    moved: list[tuple[Path, Path]] = []
    moved_bytes = 0
    try:
        for source in entries:
            destination = new_models / source.name
            size = _dir_bytes(source)
            shutil.move(str(source), str(destination))
            moved.append((source, destination))
            moved_bytes += size
    except (OSError, shutil.Error) as exc:
        failed = _rollback(moved)
        message = f"迁移失败：{exc}"
        if failed:
            message += f"；以下条目未能移回源目录：{'、'.join(failed)}"
        raise CacheMoveFailed(message) from exc
    finally:
        _invalidate_sizes()

    save_cache_home(str(target), settings=settings)
    _invalidate_sizes()
    return {
        "storage": storage_snapshot(settings),
        "migrated": {
            "items": [source.name for source in entries],
            "bytes": moved_bytes,
        },
    }
