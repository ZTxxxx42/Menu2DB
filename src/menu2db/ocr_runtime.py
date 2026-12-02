"""应用内按需下载本地 OCR 运行时（Paddle / OpenCV / paddleocr 等）。

安装包只带启动器与基础运行时；本地 OCR 运行时由安装目录下的 ``manifest.json``
描述，从 GitHub Releases 下载 zip 后解压叠加到当前运行时的 site-packages。

状态为模块级单例（加锁保护），供 API 轮询；下载在后台 daemon 线程执行：
流式写 ``.runtime-download-<target>.part``，支持 Range 断点续传，完成后校验
SHA256 与大小，再防 zip slip 解压，最后写入 ``ocr-runtime.json`` 标记已安装。
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import shutil
import sys
import threading
import zipfile
from datetime import datetime
from pathlib import Path, PurePosixPath, PureWindowsPath
from typing import TYPE_CHECKING, Any

import httpx

if TYPE_CHECKING:
    from .config import Settings

logger = logging.getLogger(__name__)

METADATA_FILENAME = "ocr-runtime.json"
PART_TEMPLATE = ".runtime-download-{target}.part"
TARGETS = ("ocr_cpu", "ocr_gpu")
DEFAULT_TARGET = "ocr_cpu"
POLL_SECONDS = 1.0
CHUNK_SIZE = 1024 * 1024
DRIVE_RE = re.compile(r"^[A-Za-z]:")


class RuntimeDownloadError(Exception):
    """下载前的本地环境错误（无法写 site-packages、磁盘不足等）。"""


def _initial_state() -> dict[str, Any]:
    return {
        "status": "idle",  # idle | running | done | error
        "downloaded_bytes": 0,
        "total_bytes": 0,
        "percent": 0,
        "message": "",
        "version": "",
        "target": "",
        "started_at": None,
        "finished_at": None,
    }


_lock = threading.Lock()
_state: dict[str, Any] = _initial_state()


# ---------------------------------------------------------------------------
# 目录与清单
# ---------------------------------------------------------------------------


def site_packages_dir() -> Path:
    """当前运行时 site-packages：启动器通过 MENU2DB_SITE_PACKAGES 注入。"""
    raw = (os.environ.get("MENU2DB_SITE_PACKAGES") or "").strip()
    if raw:
        return Path(raw).expanduser()
    return Path(sys.prefix) / "Lib" / "site-packages"


def manifest_path() -> Path:
    """运行时清单：MENU2DB_MANIFEST > MENU2DB_INSTALL_DIR/manifest.json > 项目根。"""
    raw = (os.environ.get("MENU2DB_MANIFEST") or "").strip()
    if raw:
        return Path(raw).expanduser()
    install_dir = (os.environ.get("MENU2DB_INSTALL_DIR") or "").strip()
    if install_dir:
        return Path(install_dir).expanduser() / "manifest.json"
    return Path(__file__).resolve().parents[2] / "manifest.json"


def _read_metadata(directory: Path) -> dict[str, Any]:
    path = directory / METADATA_FILENAME
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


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


def runtime_status(settings: Settings | None = None) -> dict[str, Any]:
    """已安装运行时信息 + 当前下载状态。``installed`` 以 paddle 目录为准。"""
    directory = site_packages_dir()
    metadata = _read_metadata(directory)
    installed = (directory / "paddle").is_dir()
    return {
        "installed": installed,
        "version": str(metadata.get("version") or ""),
        "site_packages": str(directory),
        "download": download_status(),
    }


def _load_manifest() -> dict[str, Any]:
    path = manifest_path()
    if not path.is_file():
        raise ValueError(f"未找到运行时清单：{path}")
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise ValueError(f"运行时清单无法解析：{path}（{exc}）") from exc
    if not isinstance(data, dict):
        raise ValueError(f"运行时清单格式非法：{path}")  # noqa: TRY004
    return data


def _manifest_entry(target: str) -> tuple[dict[str, Any], int, str, str]:
    """返回 (entry, size, sha256, version)；清单缺失/字段缺失抛 ValueError。"""
    if target not in TARGETS:
        raise ValueError(f"不支持的运行时类型：{target or '（空）'}")
    data = _load_manifest()
    entry = data.get(target)
    if not isinstance(entry, dict):
        raise ValueError(f"运行时清单缺少 {target} 项：{manifest_path()}")  # noqa: TRY004
    url = str(entry.get("url") or "").strip()
    sha256 = str(entry.get("sha256") or "").strip().lower()
    try:
        size = int(entry.get("size") or 0)
    except (TypeError, ValueError):
        size = 0
    if not url:
        raise ValueError(f"运行时清单 {target} 缺少 url")
    if not sha256:
        raise ValueError(f"运行时清单 {target} 缺少 sha256")
    if size <= 0:
        raise ValueError(f"运行时清单 {target} 缺少合法的 size")
    version = str(data.get("version") or entry.get("version") or "").strip()
    return entry, size, sha256, version


# ---------------------------------------------------------------------------
# 下载
# ---------------------------------------------------------------------------


def _sha256_of(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(CHUNK_SIZE), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _progress_loop(progress: dict[str, int], stop: threading.Event) -> None:
    while not stop.wait(POLL_SECONDS):
        with _lock:
            if _state["status"] != "running":
                return
            total = int(_state["total_bytes"]) or 0
            downloaded = int(progress.get("downloaded") or 0)
            _state["downloaded_bytes"] = downloaded
            _state["percent"] = min(99, int(downloaded * 100 / total)) if total else 0


def _stream_to_part(url: str, part: Path, expected_size: int, progress: dict[str, int]) -> None:
    """把 url 流式写进 part，已有内容时用 Range 续传。"""
    offset = part.stat().st_size if part.is_file() else 0
    if offset > expected_size:
        part.unlink(missing_ok=True)
        offset = 0
    if offset == expected_size:
        progress["downloaded"] = offset
        return
    headers = {"Range": f"bytes={offset}-"} if offset else {}
    with httpx.stream(
        "GET",
        url,
        headers=headers,
        follow_redirects=True,
        timeout=httpx.Timeout(60.0, read=120.0),
    ) as response:
        if response.status_code == 416 and offset:
            # 服务器认为已有区间无效：从头重下。
            part.unlink(missing_ok=True)
            response.read()
            _stream_to_part(url, part, expected_size, progress)
            return
        if response.status_code == 206:
            mode = "ab"
            progress["downloaded"] = offset
        elif response.status_code == 200:
            mode = "wb"
            offset = 0
            progress["downloaded"] = 0
        else:
            response.raise_for_status()
            raise RuntimeError(f"下载返回异常状态码：{response.status_code}")
        with part.open(mode) as handle:
            for chunk in response.iter_bytes(CHUNK_SIZE):
                if not chunk:
                    continue
                handle.write(chunk)
                progress["downloaded"] = progress.get("downloaded", 0) + len(chunk)
    progress["downloaded"] = part.stat().st_size


def _is_unsafe_member(name: str) -> bool:
    """拒绝绝对路径、盘符、``..`` 逃逸的 zip 成员名。"""
    if not name or "\x00" in name:
        return True
    normalized = name.replace("\\", "/")
    if normalized.startswith("/"):
        return True
    windows = PureWindowsPath(name)
    if windows.is_absolute() or windows.drive or DRIVE_RE.match(name):
        return True
    return any(part == ".." for part in PurePosixPath(normalized).parts)


def _safe_extract(archive: Path, destination: Path) -> None:
    """防 zip slip 解压：先完整预扫描全部成员，全部合法后才写入目标目录。"""
    root = destination.resolve()
    with zipfile.ZipFile(archive) as bundle:
        planned: list[tuple[zipfile.ZipInfo, Path]] = []
        for info in bundle.infolist():
            name = info.filename
            if _is_unsafe_member(name):
                raise ValueError(f"运行时包包含非法路径：{name}")
            # 拒绝符号链接，避免解压后指到目录外。
            if (info.external_attr >> 16) & 0o170000 == 0o120000:
                raise ValueError(f"运行时包包含符号链接：{name}")
            target = (root / name.replace("\\", "/")).resolve()
            if not target.is_relative_to(root):
                raise ValueError(f"运行时包路径越界：{name}")
            planned.append((info, target))
        # 预扫描通过后再落盘，避免非法成员留下部分解压产物。
        for info, target in planned:
            if info.is_dir():
                target.mkdir(parents=True, exist_ok=True)
                continue
            target.parent.mkdir(parents=True, exist_ok=True)
            with bundle.open(info) as source, target.open("wb") as output:
                shutil.copyfileobj(source, output)


def _fail(message: str) -> None:
    logger.warning("本地 OCR 运行时下载失败：%s", message)
    with _lock:
        _state.update(status="error", finished_at=datetime.now(), message=message)


def _worker(target: str, url: str, size: int, sha256: str, version: str) -> None:
    progress = {"downloaded": 0}
    stop = threading.Event()
    directory = site_packages_dir()
    part = directory / PART_TEMPLATE.format(target=target)
    monitor = threading.Thread(
        target=_progress_loop,
        args=(progress, stop),
        name="ocr-runtime-progress",
        daemon=True,
    )
    monitor.start()
    try:
        directory.mkdir(parents=True, exist_ok=True)
        _stream_to_part(url, part, size, progress)
        actual_size = part.stat().st_size
        if actual_size != size:
            part.unlink(missing_ok=True)
            raise ValueError(f"文件大小不符：预期 {size} 字节，实际 {actual_size} 字节")
        actual_sha = _sha256_of(part)
        if actual_sha != sha256:
            part.unlink(missing_ok=True)
            raise ValueError("文件校验失败（SHA256 不匹配），已删除下载内容")
        # 解压前确认磁盘余量：至少预留压缩包大小的两倍。
        free = shutil.disk_usage(directory).free
        if free < size * 2:
            raise RuntimeDownloadError(
                f"磁盘空间不足：需要约 {size * 2 // 1024 // 1024}MB，剩余 {free // 1024 // 1024}MB"
            )
        _safe_extract(part, directory)
        part.unlink(missing_ok=True)
        metadata = {
            "version": version,
            "installed_at": datetime.now().isoformat(),
            "target": target,
        }
        (directory / METADATA_FILENAME).write_text(
            json.dumps(metadata, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        # 延迟导入：避免 ocr_runtime ↔ pipeline 循环导入。
        try:
            from . import pipeline

            pipeline.reset_ocr_provider()
        except Exception:  # pragma: no cover - 缓存失效失败不应影响安装结果
            logger.warning("失效 OCR 提供者缓存失败", exc_info=True)
        with _lock:
            _state.update(
                status="done",
                downloaded_bytes=size,
                percent=100,
                version=version,
                finished_at=datetime.now(),
                message="本地 OCR 运行时已安装",
            )
    except Exception as exc:  # noqa: BLE001 - 后台任务需兜底转成 error 状态
        part.unlink(missing_ok=True)
        message = str(exc) if isinstance(exc, RuntimeDownloadError) else f"下载失败：{exc}"
        _fail(message)
    finally:
        stop.set()


def start_download(target: str = DEFAULT_TARGET) -> dict[str, Any]:
    """启动后台下载并立即返回状态；清单非法抛 ValueError，重复任务抛 RuntimeError。"""
    clean_target = str(target or DEFAULT_TARGET).strip() or DEFAULT_TARGET
    # 先判断是否在下载：运行中即使清单被改动也应返回 409 而不是 400。
    with _lock:
        if _state["status"] == "running":
            raise RuntimeError("正在下载本地 OCR 运行时")
    entry, size, sha256, version = _manifest_entry(clean_target)
    url = str(entry.get("url")).strip()
    directory = site_packages_dir()
    try:
        directory.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise RuntimeDownloadError(f"无法创建 site-packages 目录：{directory}（{exc}）") from exc

    with _lock:
        # 二次检查，避免并发启动时两个线程都通过上面的检查。
        if _state["status"] == "running":
            raise RuntimeError("正在下载本地 OCR 运行时")
        _state.update(
            status="running",
            downloaded_bytes=0,
            total_bytes=size,
            percent=0,
            version=version,
            target=clean_target,
            message=f"正在下载 {clean_target}（{size / 1024 / 1024:.0f}MB）",
            started_at=datetime.now(),
            finished_at=None,
        )
        snapshot = _snapshot_locked()
        worker = threading.Thread(
            target=_worker,
            args=(clean_target, url, size, sha256, version),
            name="ocr-runtime-download",
            daemon=True,
        )
        worker.start()
        return snapshot
