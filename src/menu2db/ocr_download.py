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

# 固定白名单：模型名 -> ModelScope 仓库列表（按顺序下载到 official_models/<仓库名>）。
MODEL_SPECS: dict[str, dict[str, Any]] = {
    "PaddleOCR-VL-1.6": {
        "repos": ("PaddlePaddle/PaddleOCR-VL-1.6",),
        "ready_file": "model.safetensors",
        "total_bytes": int(1.9 * 1024**3),
    },
    "PP-OCRv6": {
        # 预下载全部 6 个仓库，确保检测/识别与预处理模型齐全。
        "repos": (
            "PaddlePaddle/PP-OCRv6_medium_det",
            "PaddlePaddle/PP-OCRv6_medium_rec",
            "PaddlePaddle/PP-DocLayoutV3",
            "PaddlePaddle/PP-LCNet_x1_0_doc_ori",
            "PaddlePaddle/PP-LCNet_x1_0_textline_ori",
            "PaddlePaddle/UVDoc",
        ),
        "ready_file": "inference.pdiparams",
        "total_bytes": 320 * 1024**2,
    },
}
ALLOWED_MODELS: dict[str, tuple[str, ...]] = {
    name: tuple(spec["repos"]) for name, spec in MODEL_SPECS.items()
}
VL_TOTAL_BYTES = MODEL_SPECS["PaddleOCR-VL-1.6"]["total_bytes"]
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


def _size_label(total: int) -> str:
    if total >= 1024**3:
        return f"{total / 1024**3:.1f}GB"
    return f"{total / 1024**2:.0f}MB"


def _targets_for(root: Path, repos: tuple[str, ...]) -> list[Path]:
    return [root / "official_models" / repo.rsplit("/", 1)[-1] for repo in repos]


def _worker(repos: tuple[str, ...], targets: list[Path], ready_file: str) -> None:
    try:
        # 延迟导入：没装 OCR 依赖时不影响应用启动。
        from modelscope import snapshot_download

        for repo, target in zip(repos, targets, strict=True):
            if (target / ready_file).is_file():
                continue
            snapshot_download(repo, local_dir=str(target))
        size = sum(_dir_size(target) for target in targets)
        with _lock:
            _state.update(
                status="done",
                downloaded_bytes=size,
                percent=100,
                finished_at=datetime.now(),
                message="下载完成",
            )
    except Exception as exc:
        logger.warning("OCR 模型下载失败：%s", exc, exc_info=True)
        with _lock:
            _state.update(
                status="error",
                finished_at=datetime.now(),
                message=f"下载失败：{str(exc)[:500]}",
            )


def _monitor(targets: list[Path], target_dir: str) -> None:
    while True:
        with _lock:
            if _state["status"] != "running" or _state["target_dir"] != target_dir:
                return
        size = sum(_dir_size(target) for target in targets)
        with _lock:
            if _state["status"] != "running" or _state["target_dir"] != target_dir:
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
    spec = MODEL_SPECS.get(clean_model)
    if spec is None:
        raise ValueError(f"不支持下载的模型：{clean_model or '（空）'}")

    root = _resolve_cache_home(cache_home, settings)
    repos = tuple(spec["repos"])
    ready_file = str(spec["ready_file"])
    total_bytes = int(spec["total_bytes"])
    targets = _targets_for(root, repos)
    # 多仓库时展示 official_models 目录，单仓库时展示模型目录。
    target_dir = str(root / "official_models" if len(targets) > 1 else targets[0])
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
        downloaded = sum(_dir_size(target) for target in targets)
        if all((target / ready_file).is_file() for target in targets):
            _state.update(
                status="done",
                model=clean_model,
                target_dir=target_dir,
                total_bytes=total_bytes,
                downloaded_bytes=downloaded,
                percent=100,
                message="模型已存在，无需重复下载",
                started_at=datetime.now(),
                finished_at=datetime.now(),
            )
            return _snapshot_locked()

        _state.update(
            status="running",
            model=clean_model,
            target_dir=target_dir,
            total_bytes=total_bytes,
            downloaded_bytes=downloaded,
            percent=0,
            message=f"正在下载 {clean_model}（约 {_size_label(total_bytes)}）",
            started_at=datetime.now(),
            finished_at=None,
        )
        worker = threading.Thread(
            target=_worker,
            args=(repos, targets, ready_file),
            name="paddle-model-download",
            daemon=True,
        )
        monitor = threading.Thread(
            target=_monitor,
            args=(targets, target_dir),
            name="paddle-model-download-progress",
            daemon=True,
        )
        worker.start()
        monitor.start()
        return _snapshot_locked()
