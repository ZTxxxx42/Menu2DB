"""PaddleOCR-VL-1.6 模型一键下载。

只允许固定模型（白名单），不接受任意 URL/repo；下载目标固定在
``<cache_home>/official_models/PaddleOCR-VL-1.6``。下载在后台 daemon 线程执行，
监控线程每秒统计目标目录大小以刷新进度，绝不读取模型文件内容。

状态为模块级单例（加锁保护），供 API 轮询；本模块不自动触发下载。
"""

from __future__ import annotations

import logging
import threading
import time
from datetime import datetime
from pathlib import Path
from typing import Any

from .config import Settings, get_settings

logger = logging.getLogger(__name__)

# 仅允许这一个模型；value 为 ModelScope repo id。
ALLOWED_MODELS: dict[str, str] = {"PaddleOCR-VL-1.6": "PaddlePaddle/PaddleOCR-VL-1.6"}
VL_TOTAL_BYTES = int(1.9 * 1024**3)
MODEL_FILENAME = "model.safetensors"
POLL_SECONDS = 1.0


def _initial_state() -> dict[str, Any]:
    return {
        "status": "idle",  # idle | running | done | error
        "model": "",
        "target_dir": "",
        "downloaded_bytes": 0,
        "total_bytes": VL_TOTAL_BYTES,
        "percent": 0,
        "message": "",
        "started_at": None,
        "finished_at": None,
    }


_lock = threading.Lock()
_state: dict[str, Any] = _initial_state()


# ---------------------------------------------------------------------------
# 状态
# ---------------------------------------------------------------------------


def _iso(value: datetime | None) -> str | None:
    return value.isoformat() if isinstance(value, datetime) else None


def _snapshot_locked() -> dict[str, Any]:
    snapshot = dict(_state)
    snapshot["started_at"] = _iso(snapshot.get("started_at"))
    snapshot["finished_at"] = _iso(snapshot.get("finished_at"))
    return snapshot


def download_status() -> dict[str, Any]:
    """返回 JSON 友好的状态快照（datetime 已转 isoformat）。"""
    with _lock:
        return _snapshot_locked()


# ---------------------------------------------------------------------------
# 目录
# ---------------------------------------------------------------------------


def _dir_size(path: Path) -> int:
    total = 0
    try:
        for item in path.rglob("*"):
            try:
                if item.is_file():
                    total += item.stat().st_size
            except OSError:
                continue
    except OSError:
        return total
    return total


def _resolve_cache_home(cache_home: str | None, settings: Settings) -> Path:
    """校验并创建缓存根目录；只接受 ASCII 绝对路径（Paddle 不支持中文路径）。"""
    raw = str(cache_home or "").strip()
    if raw:
        path = Path(raw).expanduser()
        if not path.is_absolute():
            raise ValueError("缓存目录必须是绝对路径")
        text = str(path)
        if any(not (32 <= ord(char) <= 126) for char in text):
            raise ValueError("缓存目录只能包含 ASCII 可打印字符（Paddle 不支持中文路径）")
    else:
        from .ocr_settings import get_cache_home

        path = get_cache_home(settings)
    if path.exists() and not path.is_dir():
        raise ValueError(f"缓存目录不是文件夹：{path}")
    try:
        path.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise ValueError(f"无法创建缓存目录 {path}：{exc}") from exc
    try:
        probe = path / ".menu2db_write_test"
        probe.write_text("", encoding="ascii")
        probe.unlink()
    except OSError as exc:
        raise ValueError(f"缓存目录不可写：{path}（{exc}）") from exc
    return path


def validate_cache_home(cache_home: str, settings: Settings | None = None) -> Path:
    """供设置项复用：校验并创建缓存根目录，非法时抛 ValueError。"""
    settings = settings or get_settings()
    return _resolve_cache_home(cache_home, settings)


def _save_cache_home(cache_home: Path, settings: Settings) -> None:
    from .ocr_settings import save_cache_home

    save_cache_home(str(cache_home), settings=settings)


# ---------------------------------------------------------------------------
# 下载
# ---------------------------------------------------------------------------


def _worker(repo: str, target: Path) -> None:
    try:
        # 延迟导入：没装 OCR 依赖时不影响应用启动。
        from modelscope import snapshot_download

        snapshot_download(repo, local_dir=str(target))
        size = _dir_size(target)
        with _lock:
            _state.update(
                status="done",
                downloaded_bytes=size,
                percent=100,
                finished_at=datetime.now(),
                message="下载完成",
            )
    except Exception as exc:
        logger.warning("PaddleOCR-VL 模型下载失败：%s", exc, exc_info=True)
        with _lock:
            _state.update(
                status="error",
                finished_at=datetime.now(),
                message=f"下载失败：{str(exc)[:500]}",
            )


def _monitor(target: Path) -> None:
    target_text = str(target)
    while True:
        with _lock:
            if _state["status"] != "running" or _state["target_dir"] != target_text:
                return
        size = _dir_size(target)
        with _lock:
            if _state["status"] != "running" or _state["target_dir"] != target_text:
                return
            total = int(_state["total_bytes"]) or VL_TOTAL_BYTES
            _state["downloaded_bytes"] = size
            _state["percent"] = min(99, int(size * 100 / total))
        time.sleep(POLL_SECONDS)


def start_download(
    model: str,
    cache_home: str | None = None,
    settings: Settings | None = None,
) -> dict[str, Any]:
    """启动模型下载并立即返回状态；非法模型/目录抛 ValueError，重复任务抛 RuntimeError。"""
    settings = settings or get_settings()
    clean_model = str(model or "").strip()
    repo = ALLOWED_MODELS.get(clean_model)
    if repo is None:
        raise ValueError(f"不支持下载的模型：{clean_model or '（空）'}")

    root = _resolve_cache_home(cache_home, settings)
    target = root / "official_models" / clean_model
    try:
        import modelscope  # noqa: F401
    except ImportError as exc:
        raise ValueError(
            "未安装 modelscope：请先安装 OCR 依赖（uv sync --extra ocr 或 --extra ocr-gpu）"
        ) from exc

    with _lock:
        if _state["status"] == "running":
            raise RuntimeError("正在下载中")

    _save_cache_home(root, settings)

    with _lock:
        if _state["status"] == "running":
            raise RuntimeError("正在下载中")
        if (target / MODEL_FILENAME).is_file():
            _state.update(
                status="done",
                model=clean_model,
                target_dir=str(target),
                downloaded_bytes=_dir_size(target),
                percent=100,
                message="模型已存在，无需重复下载",
                started_at=datetime.now(),
                finished_at=datetime.now(),
            )
            return _snapshot_locked()

        _state.update(
            status="running",
            model=clean_model,
            target_dir=str(target),
            downloaded_bytes=_dir_size(target),
            percent=0,
            message="正在下载 PaddleOCR-VL-1.6（约 1.9GB）",
            started_at=datetime.now(),
            finished_at=None,
        )
        worker = threading.Thread(
            target=_worker, args=(repo, target), name="paddle-vl-download", daemon=True
        )
        monitor = threading.Thread(
            target=_monitor, args=(target,), name="paddle-vl-download-progress", daemon=True
        )
        worker.start()
        monitor.start()
        return _snapshot_locked()
