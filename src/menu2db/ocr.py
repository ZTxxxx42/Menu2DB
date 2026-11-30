"""本地 OCR：PaddleOCR MCP（stdio）客户端与 FakeOcrProvider。

MCP 是 async API；这里用常驻后台线程持有事件循环与 ClientSession，
对外暴露线程安全的同步 ocr_image(path)。图片以 data URL 交给本地 OCR 子进程，
OCR 原始结果不会发送给大模型提供商。
"""

from __future__ import annotations

import asyncio
import base64
import concurrent.futures
import io
import json
import logging
import math
import os
import re
import shutil
import subprocess
import sys
import threading
from dataclasses import dataclass, replace
from functools import lru_cache
from pathlib import Path
from typing import Any, Protocol

from PIL import Image

from .config import Settings, get_settings

logger = logging.getLogger(__name__)

PROJECT_ROOT = Path(__file__).resolve().parents[2]
OCR_ARGS = ("-m", "paddleocr_mcp")
OCR_EXTRA_ARGS = ("--ppocr_source", "local")
OCR_MODEL_OPTIONS = (
    {
        "id": "PP-OCRv6",
        "label": "PP-OCRv6",
        "description": "通用 OCR，速度快，适合清晰价目表（默认）",
    },
    {
        "id": "PaddleOCR-VL-1.6",
        "label": "PaddleOCR-VL-1.6",
        "description": "视觉文档解析，复杂版式与表格更强；首次下载较大，CPU 较慢",
    },
)
_OCR_MODEL_IDS = {option["id"] for option in OCR_MODEL_OPTIONS}
_OCR_MODEL_TOOLS = {
    "PP-OCRv6": "ocr",
    "PaddleOCR-VL-1.6": "paddleocr_vl",
}


def normalize_ocr_model(value: object) -> str:
    """去除首尾空白并校验 OCR 模型白名单；缺省回退由调用方的有效配置负责。"""
    model = str(value).strip() if value is not None else ""
    if model not in _OCR_MODEL_IDS:
        raise ValueError("不支持的 OCR 模型")
    return model


def ocr_tool_name(model: object) -> str:
    return _OCR_MODEL_TOOLS[normalize_ocr_model(model)]


class OcrError(Exception):
    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


def _first_exception(exc: BaseException) -> BaseException:
    """从 ExceptionGroup 中取第一个可展示的底层异常。"""
    current = exc
    while isinstance(current, BaseExceptionGroup) and current.exceptions:
        current = current.exceptions[0]
    return current


@dataclass(frozen=True)
class OcrLine:
    text: str
    confidence: float | None = None
    bbox: tuple[float, float, float, float] | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "text": self.text,
            "confidence": self.confidence,
            "bbox": list(self.bbox) if self.bbox else None,
        }


@dataclass(frozen=True)
class OcrPageResult:
    lines: tuple[OcrLine, ...]
    width: int | None = None
    height: int | None = None
    text: str = ""
    confidence: float | None = None
    raw: dict[str, Any] | None = None

    def to_dict(self) -> dict[str, Any]:
        if self.raw is not None:
            return self.raw
        return {
            "text": self.text,
            "confidence": self.confidence,
            "width": self.width,
            "height": self.height,
            "text_lines": [line.to_dict() for line in self.lines],
        }

    def to_json(self) -> str:
        return json.dumps(self.to_dict(), ensure_ascii=False)


class OcrProvider(Protocol):
    name: str

    def ocr_image(self, path: Path) -> OcrPageResult: ...

    def close(self) -> None: ...


def _image_size(data: bytes) -> tuple[int, int] | None:
    try:
        with Image.open(io.BytesIO(data)) as image:
            return image.size
    except Exception:  # noqa: BLE001
        return None


def _image_data_url(data: bytes) -> str:
    """PaddleOCR MCP 建议传 data URL，避免 Windows 中文路径问题。"""
    if data.startswith(bytes.fromhex("89504e470d0a1a0a")):
        mime = "image/png"
    elif data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        mime = "image/webp"
    else:
        mime = "image/jpeg"
    return "data:" + mime + ";base64," + base64.b64encode(data).decode("ascii")


def _as_float(value: Any) -> float | None:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


def _as_confidence(value: Any) -> float | None:
    number = _as_float(value)
    if number is None:
        return None
    if 1 < number <= 100:
        number /= 100
    return min(max(number, 0.0), 1.0)


def normalize_bbox(value: Any) -> tuple[float, float, float, float] | None:
    """把 PaddleOCR 的多边形点列或 [x0,y0,x1,y1] 统一为 x0,y0,x1,y1。"""
    if value is None:
        return None
    if isinstance(value, dict):
        if {"x0", "y0", "x1", "y1"} <= value.keys():
            xs = [_as_float(value["x0"]), _as_float(value["x1"])]
            ys = [_as_float(value["y0"]), _as_float(value["y1"])]
        elif {"x", "y", "w", "h"} <= value.keys():
            x, y = _as_float(value["x"]), _as_float(value["y"])
            w, h = _as_float(value["w"]), _as_float(value["h"])
            if None in (x, y, w, h):
                return None
            xs, ys = [x, x + w], [y, y + h]
        else:
            return None
    elif isinstance(value, (list, tuple)) and value:
        if all(isinstance(item, (list, tuple)) and len(item) >= 2 for item in value):
            points = [(_as_float(item[0]), _as_float(item[1])) for item in value]
            if any(point[0] is None or point[1] is None for point in points):
                return None
            xs = [float(point[0]) for point in points]
            ys = [float(point[1]) for point in points]
        else:
            numbers = [_as_float(item) for item in value]
            if any(number is None for number in numbers):
                return None
            if len(numbers) == 4:
                xs = [float(numbers[0]), float(numbers[2])]
                ys = [float(numbers[1]), float(numbers[3])]
            elif len(numbers) >= 8 and len(numbers) % 2 == 0:
                xs = [float(numbers[index]) for index in range(0, len(numbers), 2)]
                ys = [float(numbers[index]) for index in range(1, len(numbers), 2)]
            else:
                return None
    else:
        return None
    x0, x1 = sorted((min(xs), max(xs)))
    y0, y1 = sorted((min(ys), max(ys)))
    return (round(x0, 2), round(y0, 2), round(x1, 2), round(y1, 2))


def parse_ocr_payload(data: Any) -> OcrPageResult:
    if isinstance(data, str):
        text = data.strip()
        try:
            data = json.loads(text)
        except json.JSONDecodeError:
            start, end = text.find("{"), text.rfind("}")
            if start < 0 or end <= start:
                raise OcrError("ocr_failed", "OCR 返回内容不是合法 JSON") from None
            try:
                data = json.loads(text[start : end + 1])
            except json.JSONDecodeError as exc:
                raise OcrError("ocr_failed", "OCR 返回内容不是合法 JSON") from exc
    if isinstance(data, list):
        data = {"text_lines": data}
    if not isinstance(data, dict):
        raise OcrError("ocr_failed", "OCR 返回结构异常（顶层不是对象）")

    raw_payload = data
    payload = data.get("result") if isinstance(data.get("result"), dict) else data
    width = payload.get("width") or payload.get("image_width")
    height = payload.get("height") or payload.get("image_height")
    raw_lines = (
        payload.get("text_lines")
        or payload.get("lines")
        or payload.get("ocr_results")
        or payload.get("result")
        or []
    )
    if not isinstance(raw_lines, list):
        raw_lines = []

    lines: list[OcrLine] = []
    for item in raw_lines:
        if isinstance(item, str):
            if item.strip():
                lines.append(OcrLine(text=item.strip()))
            continue
        if not isinstance(item, dict):
            continue
        text = str(item.get("text") or item.get("text_content") or "").strip()
        if not text:
            continue
        lines.append(
            OcrLine(
                text=text,
                confidence=_as_confidence(
            item.get("confidence") if item.get("confidence") is not None else item.get("score")
        ),
                bbox=normalize_bbox(item.get("bbox") or item.get("box") or item.get("text_region")),
            )
        )

    text = str(payload.get("text") or "")
    if not lines and text.strip():
        lines = [OcrLine(text=line.strip()) for line in text.splitlines() if line.strip()]
    return OcrPageResult(
        lines=tuple(lines),
        width=int(width) if isinstance(width, (int, float)) else None,
        height=int(height) if isinstance(height, (int, float)) else None,
        text=text or "\n".join(line.text for line in lines),
        confidence=_as_confidence(payload.get("confidence")),
        raw=raw_payload,
    )



def _merge_ocr_results(pages: list[OcrPageResult]) -> OcrPageResult:
    lines = tuple(line for page in pages for line in page.lines)
    return OcrPageResult(
        lines=lines,
        width=next((page.width for page in pages if page.width), None),
        height=next((page.height for page in pages if page.height), None),
        text=chr(10).join(page.text for page in pages if page.text),
        raw={"text_lines": [line.to_dict() for line in lines]},
    )


def parse_markdown_texts(texts: list[str]) -> OcrPageResult:
    """解析 PaddleOCR-VL 的 Markdown 输出为文本行。"""
    if not texts:
        raise OcrError("ocr_failed", "OCR 服务未返回文本内容")
    blocks = [
        text.strip()
        for text in texts
        if text.strip() and not re.fullmatch(r"Pages:\s*\d+", text.strip())
    ]
    if not blocks:
        raise OcrError("ocr_failed", "OCR 服务未返回文档内容")
    source = "\n".join(blocks)
    source = re.sub(r"<img[^>]*>", "", source, flags=re.IGNORECASE)
    source = re.sub(r"<br\s*/?>", "\n", source, flags=re.IGNORECASE)
    source = re.sub(r"<[^>]+>", "", source)
    lines: list[OcrLine] = []
    for raw_line in source.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        if re.fullmatch(r"[\s|:\-]+", line):
            continue
        line = re.sub(r"^#+\s*", "", line).replace("**", "")
        if line:
            lines.append(OcrLine(text=line))
    if not lines:
        raise OcrError("ocr_failed", "OCR 服务未返回可用文本行")
    text = "\n".join(line.text for line in lines)
    return OcrPageResult(
        lines=tuple(lines),
        text=text,
        raw={"format": "markdown", "text": text, "text_lines": [line.to_dict() for line in lines]},
    )


def parse_ocr_texts(texts: list[str]) -> OcrPageResult:
    """MCP 可能返回一个或多个 TextContent，逐个兜底解析后合并。"""
    if not texts:
        raise OcrError("ocr_failed", "OCR 服务未返回文本内容")
    if len(texts) == 1:
        return parse_ocr_payload(texts[0])
    try:
        return parse_ocr_payload(chr(10).join(texts))
    except OcrError:
        pages: list[OcrPageResult] = []
        for text in texts:
            try:
                pages.append(parse_ocr_payload(text))
            except OcrError:
                continue
        if not pages:
            raise OcrError("ocr_failed", "OCR 返回内容无法解析") from None
        if len(pages) == 1:
            return pages[0]
        return _merge_ocr_results(pages)


def _drop_out_of_bounds_bboxes(
    result: OcrPageResult, width: int, height: int
) -> OcrPageResult:
    """文档方向校正后 bbox 可能位于旋转后的坐标系；越界时不再用于原图高亮。"""
    def inside(bbox: tuple[float, float, float, float] | None) -> bool:
        if bbox is None:
            return True
        return -1 <= bbox[0] <= width + 1 and -1 <= bbox[1] <= height + 1 and bbox[2] <= width + 1 and bbox[3] <= height + 1

    if all(inside(line.bbox) for line in result.lines):
        return result
    lines = tuple(replace(line, bbox=None) for line in result.lines)
    raw = result.raw
    if isinstance(raw, dict):
        raw = dict(raw)
        if "text_lines" in raw:
            raw["text_lines"] = [line.to_dict() for line in lines]
    return replace(result, lines=lines, raw=raw)


class FakeOcrProvider:
    """无 OCR 环境的 Fake：返回夹具（对象或按调用顺序取数组元素）。

    环境变量：FAKE_OCR_FIXTURE（JSON）、FAKE_OCR_ERROR、FAKE_OCR_DELAY。
    """

    name = "fake"

    def __init__(
        self,
        settings: Settings | None = None,
        *,
        fixture: Any = None,
        error: str | None = None,
        delay: float = 0.0,
    ) -> None:
        self.settings = settings or get_settings()
        if fixture is None:
            raw_fixture = os.environ.get("FAKE_OCR_FIXTURE", "").strip()
            if raw_fixture:
                try:
                    fixture = json.loads(raw_fixture)
                except json.JSONDecodeError as exc:
                    raise OcrError("ocr_unavailable", "FAKE_OCR_FIXTURE 不是合法 JSON") from exc
        self.fixture = fixture
        self.error = error if error is not None else (os.environ.get("FAKE_OCR_ERROR", "").strip() or None)
        self.delay = delay or float(os.environ.get("FAKE_OCR_DELAY", "0") or 0)
        self._lock = threading.Lock()
        self._counter = 0

    def _next_fixture(self) -> Any:
        with self._lock:
            fixture = self.fixture
            if isinstance(fixture, list):
                if not fixture:
                    return {}
                index = min(self._counter, len(fixture) - 1)
                self._counter += 1
                return fixture[index]
            return fixture if fixture is not None else {}

    def ocr_image(self, path: Path) -> OcrPageResult:
        if self.delay > 0:
            import time

            time.sleep(self.delay)
        if self.error:
            raise OcrError("ocr_failed", f"FakeOcr 模拟失败：{self.error}")
        data = self._next_fixture()
        if isinstance(data, str):
            data = json.loads(data)
        if not isinstance(data, dict):
            data = {"text": str(data)}
        return parse_ocr_payload(data)

    def close(self) -> None:
        return None


def _resolve_python(raw: str) -> str | None:
    candidate = (raw or "").strip()
    if not candidate:
        # 默认使用当前解释器（主环境已包含 paddleocr-mcp[local-cpu]）
        return sys.executable
    path = Path(candidate).expanduser()
    if path.is_file():
        return str(path.resolve())
    if not path.is_absolute():
        project_candidate = PROJECT_ROOT / path
        if project_candidate.is_file():
            return str(project_candidate.resolve())
    return shutil.which(candidate)


@lru_cache(maxsize=8)
def _ocr_python_has_module(python: str) -> bool:
    """真实 OCR 环境是否装好 paddleocr_mcp（结果缓存，安装后需重启服务）。"""
    try:
        result = subprocess.run(
            [
                python,
                "-c",
                (
                    "import importlib.util, sys; "
                    "sys.exit(0 if importlib.util.find_spec('paddleocr_mcp') else 1)"
                ),
            ],
            capture_output=True,
            timeout=20,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return False
    return result.returncode == 0


def ocr_available(settings: Settings | None = None) -> bool:
    settings = settings or get_settings()
    if settings.ocr_mode == "fake":
        return True
    try:
        import importlib.util

        if importlib.util.find_spec("mcp") is None:
            return False
    except Exception:  # noqa: BLE001
        return False
    python = _resolve_python(settings.ocr_python)
    return python is not None and _ocr_python_has_module(python)


def _nvidia_dll_dirs() -> list[str]:
    """Windows GPU 版 Paddle 需要把 nvidia-* 包的 bin 目录加入 PATH。"""
    root = Path(sys.prefix) / "Lib" / "site-packages" / "nvidia"
    if not root.is_dir():
        return []
    return [str(path / "bin") for path in root.iterdir() if (path / "bin").is_dir()]


def get_ocr_provider(settings: Settings | None = None) -> OcrProvider:
    settings = settings or get_settings()
    if settings.ocr_mode == "fake":
        return FakeOcrProvider(settings)
    return PaddleOcrMcpClient(settings)


class PaddleOcrMcpClient:
    """常驻后台事件循环 + ClientSession，同步暴露 ocr_image。"""

    name = "paddleocr_mcp"

    def __init__(self, settings: Settings | None = None) -> None:
        self.settings = settings or get_settings()
        self.timeout = float(self.settings.ocr_timeout_seconds)
        self._lock = threading.Lock()
        self._loop: asyncio.AbstractEventLoop | None = None
        self._thread: threading.Thread | None = None
        self._ready: asyncio.Event | None = None
        self._closed: asyncio.Event | None = None
        self._session = None
        self._serve_task: asyncio.Task | None = None
        self._session_lock: asyncio.Lock | None = None
        self._last_error: BaseException | None = None

    # -- 后台线程与生命周期 -------------------------------------------------

    def _ensure_loop(self) -> None:
        with self._lock:
            if self._loop is not None:
                return
            ready = threading.Event()
            thread = threading.Thread(
                target=self._loop_main, args=(ready,), name="menu2db-ocr", daemon=True
            )
            self._thread = thread
            thread.start()
            if not ready.wait(10) or self._loop is None:
                raise OcrError("ocr_unavailable", "无法启动 OCR 后台线程")

    def _loop_main(self, ready: threading.Event) -> None:
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        self._loop = loop
        self._ready = asyncio.Event()
        self._closed = asyncio.Event()
        self._session_lock = asyncio.Lock()
        self._call_lock = asyncio.Lock()
        ready.set()
        try:
            loop.run_forever()
        finally:
            pending = [task for task in asyncio.all_tasks(loop) if not task.done()]
            for task in pending:
                task.cancel()
            if pending:
                loop.run_until_complete(asyncio.gather(*pending, return_exceptions=True))
            loop.close()

    async def _serve(self) -> None:
        from mcp import ClientSession, StdioServerParameters
        from mcp.client.stdio import stdio_client

        ready = self._ready
        closed = self._closed
        python = _resolve_python(self.settings.ocr_python)
        if python is None:
            self._last_error = OcrError(
                "ocr_unavailable",
                f"找不到 OCR Python：{self.settings.ocr_python or '（未配置 OCR_PYTHON）'}",
            )
            if ready is not None:
                ready.set()
            return
        cache_home = Path(self.settings.ocr_cache_home).expanduser()
        try:
            cache_home.mkdir(parents=True, exist_ok=True)
        except OSError:
            logger.warning("无法创建 OCR 缓存目录：%s", cache_home, exc_info=True)
        env = dict(os.environ)
        nvidia_dirs = _nvidia_dll_dirs()
        if nvidia_dirs:
            env["PATH"] = os.pathsep.join([*nvidia_dirs, env.get("PATH", "")])
        env["PADDLE_PDX_CACHE_HOME"] = str(cache_home)
        if self.settings.ocr_disable_mkldnn:
            env["PADDLE_PDX_ENABLE_MKLDNN_BYDEFAULT"] = "0"
        params = StdioServerParameters(
            command=python,
            args=[*OCR_ARGS, "--model", self.settings.ocr_model, *OCR_EXTRA_ARGS],
            cwd=str(PROJECT_ROOT),
            env=env,
        )
        try:
            async with (
                stdio_client(params) as (read, write),
                ClientSession(read, write) as session,
            ):
                await session.initialize()
                self._session = session
                if ready is not None:
                    ready.set()
                if closed is not None:
                    await closed.wait()
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001
            self._last_error = _first_exception(exc)
            logger.warning("OCR MCP 会话异常：%s", self._last_error)
        finally:
            self._session = None
            if ready is not None:
                ready.set()

    async def _ensure_ready_async(self) -> None:
        if self._session_lock is None:
            raise OcrError("ocr_unavailable", "OCR 会话未初始化")
        async with self._session_lock:
            if self._session is not None and self._serve_task and not self._serve_task.done():
                return
            previous = self._serve_task
            if previous is not None and not previous.done():
                if self._closed is not None:
                    self._closed.set()
                try:
                    await asyncio.wait_for(previous, timeout=10)
                except Exception:  # noqa: BLE001
                    previous.cancel()
            self._ready = asyncio.Event()
            self._closed = asyncio.Event()
            self._last_error = None
            self._serve_task = asyncio.create_task(self._serve())
            try:
                await asyncio.wait_for(self._ready.wait(), timeout=self.timeout)
            except TimeoutError as exc:
                self._closed.set()
                raise OcrError(
                    "ocr_timeout", f"OCR 服务启动超时（{self.timeout:g} 秒）"
                ) from exc
            if self._session is None:
                detail = self._last_error or "未知错误"
                raise OcrError("ocr_unavailable", f"OCR 服务不可用：{detail}")

    async def _call_async(self, image_data_url: str) -> OcrPageResult:
        # OCR 子进程 CPU 密集且 MCP 写流不可并发交错：会话级锁串行整个请求生命周期。
        # 超时重建同样需要先拿到该锁，避免杀掉其他在途请求。
        if self._call_lock is None:
            raise OcrError("ocr_unavailable", "OCR 会话未初始化")
        async with self._call_lock:
            await self._ensure_ready_async()
            session = self._session
            if session is None:
                raise OcrError("ocr_unavailable", "OCR 会话不可用")
            try:
                tool_name = ocr_tool_name(self.settings.ocr_model)
            except ValueError as exc:
                raise OcrError("ocr_unavailable", str(exc)) from exc
            arguments = {
                "input_data": image_data_url,
                "output_mode": "detailed",
                "return_images": False,
            }
            if tool_name != "paddleocr_vl":
                # PP-OCR 默认不做整页方向校正；横置菜单会把 48 读成 84。
                # VL 的方向/去扭曲模型未随 MCP 初始化，不能按调用参数临时开启。
                arguments["runtime_params"] = {
                    "use_doc_orientation_classify": True,
                    "use_doc_unwarping": True,
                    "use_textline_orientation": True,
                }
            else:
                # 价目表内容有限；限制生成长度，避免 CPU 上异常长输出拖慢整批。
                arguments["runtime_params"] = {"max_new_tokens": 1024}
            try:
                result = await session.call_tool(
                    tool_name,
                    arguments,
                    read_timeout_seconds=self.timeout,
                )
            except OcrError:
                raise
            except Exception as exc:
                raise OcrError("ocr_failed", f"调用 OCR 工具失败：{exc}") from exc
            failed = bool(getattr(result, "is_error", False) or getattr(result, "isError", False))
            texts = [
                text
                for block in (getattr(result, "content", None) or [])
                if isinstance((text := getattr(block, "text", None)), str) and text.strip()
            ]
            if failed:
                detail = " ".join(texts)[:500] or "未知错误"
                raise OcrError("ocr_failed", f"OCR 服务返回错误：{detail}")
            if not texts:
                raise OcrError("ocr_failed", "OCR 服务未返回文本内容")
            if tool_name == "paddleocr_vl":
                return parse_markdown_texts(texts)
            return parse_ocr_texts(texts)

    def _reset_now(self) -> None:
        loop = self._loop
        if loop is None or loop.is_closed():
            return
        try:
            asyncio.run_coroutine_threadsafe(self._reset_async(), loop).result(timeout=15)
        except Exception:
            logger.debug("重置 OCR 会话失败", exc_info=True)

    async def _reset_async(self) -> None:
        if self._session_lock is None or self._call_lock is None:
            return
        # 先等在途调用结束（OCR 调用持有 _call_lock），再关闭会话。
        async with self._call_lock, self._session_lock:
                if self._closed is not None:
                    self._closed.set()
                task = self._serve_task
                if task is not None and not task.done():
                    try:
                        await asyncio.wait_for(task, timeout=10)
                    except Exception:  # noqa: BLE001
                        task.cancel()
                self._serve_task = None
                self._session = None

    def ocr_image(self, path: Path) -> OcrPageResult:
        image_path = Path(path)
        if not image_path.is_file():
            raise OcrError("ocr_failed", f"待识别图片不存在：{image_path}")
        try:
            image_bytes = image_path.read_bytes()
        except OSError as exc:
            raise OcrError("ocr_failed", f"读取待识别图片失败：{exc}") from exc
        image_data_url = _image_data_url(image_bytes)
        image_size = _image_size(image_bytes)
        self._ensure_loop()
        last_error: OcrError | None = None
        for attempt in range(2):
            try:
                future = asyncio.run_coroutine_threadsafe(
                    self._call_async(image_data_url), self._loop
                )
                result = future.result(timeout=self.timeout + 30)
                if image_size:
                    result = _drop_out_of_bounds_bboxes(result, *image_size)
                    if result.width is None or result.height is None:
                        result = replace(
                            result,
                            width=result.width or image_size[0],
                            height=result.height or image_size[1],
                        )
                return result
            except concurrent.futures.TimeoutError:
                last_error = OcrError("ocr_timeout", f"OCR 识别超时（{self.timeout:g} 秒）")
            except OcrError as exc:
                last_error = exc
            except Exception as exc:  # noqa: BLE001
                last_error = OcrError("ocr_failed", f"OCR 识别失败：{exc}")
            logger.warning("OCR 调用失败（第 %s 次）：%s", attempt + 1, last_error)
            self._reset_now()
        raise last_error or OcrError("ocr_failed", "OCR 识别失败")

    def close(self) -> None:
        loop = self._loop
        if loop is None or loop.is_closed():
            return
        try:
            asyncio.run_coroutine_threadsafe(self._reset_async(), loop).result(timeout=15)
        except Exception:
            logger.debug("关闭 OCR 会话时出错", exc_info=True)
        try:
            loop.call_soon_threadsafe(loop.stop)
        except RuntimeError:
            pass
        thread = self._thread
        if thread is not None:
            thread.join(timeout=5)
        self._thread = None
        self._loop = None
