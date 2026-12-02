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
import time
from dataclasses import dataclass, replace
from functools import lru_cache
from pathlib import Path
from typing import Any, Protocol
from urllib.parse import urlparse

import httpx
from PIL import Image

from .config import Settings, get_settings

logger = logging.getLogger(__name__)

# 安装包由启动器通过 MENU2DB_INSTALL_DIR 指定根目录；源码运行为项目根。
PROJECT_ROOT = Path(
    os.environ.get("MENU2DB_INSTALL_DIR") or Path(__file__).resolve().parents[2]
).expanduser()
OCR_ARGS = ("-m", "paddleocr_mcp")
OCR_EXTRA_ARGS = ("--ppocr_source", "local")
OCR_MODEL_OPTIONS = (
    {
        "id": "PP-OCRv6",
        "label": "PP-OCRv6",
        "description": "通用 OCR，速度快，适合清晰价目表（默认）",
    },
)
_OCR_MODEL_IDS = {option["id"] for option in OCR_MODEL_OPTIONS}

# PaddleOCR-VL 与 PP-OCRv6 共用同一个 MCP 服务，但工具名与返回格式不同。
# 模型名由 ocr_settings 固定为 PaddleOCR-VL-1.6；这里只用于选择工具，不进入白名单。
PADDLE_VL_MODEL = "PaddleOCR-VL-1.6"
_PPOCR_TOOL = "ocr"
_PADDLE_VL_TOOL = "paddleocr_vl"
# VL 返回 Markdown：去掉 HTML/img 标签、空行，以及 Markdown 表格分隔线。
_HTML_TAG_RE = re.compile(r"<[^>]*>")
_TABLE_SEPARATOR_RE = re.compile(
    r"^\s*\|?\s*:?-{3,}:?\s*(?:\|\s*:?-{3,}:?\s*)*\|?\s*$"
)
_PAGES_LINE_RE = re.compile(r"^Pages:\s*\d+\s*$", re.IGNORECASE)


def _mcp_tool_for_model(model: object) -> str:
    """按模型名选择 MCP 工具：PaddleOCR-VL 系列走文档解析，其余走 PP-OCR。"""
    name = str(model or "").strip()
    return _PADDLE_VL_TOOL if name.startswith("PaddleOCR-VL") else _PPOCR_TOOL


def normalize_ocr_model(value: object) -> str:
    """去除首尾空白并校验 OCR 模型白名单；缺省回退由调用方的有效配置负责。"""
    model = str(value).strip() if value is not None else ""
    if model not in _OCR_MODEL_IDS:
        raise ValueError("不支持的 OCR 模型")
    return model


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
    # 方向校正后 bbox 位于旋转坐标系：仍供大模型配对，但不用于原图高亮。
    bbox_reliable: bool = True

    def to_dict(self) -> dict[str, Any]:
        data = dict(self.raw) if self.raw is not None else {
            "text": self.text,
            "confidence": self.confidence,
            "text_lines": [line.to_dict() for line in self.lines],
        }
        if self.width is not None:
            data.setdefault("width", self.width)
        if self.height is not None:
            data.setdefault("height", self.height)
        data["bbox_reliable"] = self.bbox_reliable
        return data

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


_LOOPBACK_HOSTS = {"127.0.0.1", "localhost", "::1"}


def _http_client(url: str, timeout: httpx.Timeout) -> httpx.Client:
    """本机 Ollama 端点忽略系统代理，避免被代理转发成 502。"""
    host = (urlparse(url).hostname or "").lower()
    return httpx.Client(timeout=timeout, trust_env=host not in _LOOPBACK_HOSTS)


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
        bbox_reliable=bool(payload.get("bbox_reliable", True)),
    )


def _merge_ocr_results(pages: list[OcrPageResult]) -> OcrPageResult:
    lines = tuple(line for page in pages for line in page.lines)
    return OcrPageResult(
        lines=lines,
        width=next((page.width for page in pages if page.width), None),
        height=next((page.height for page in pages if page.height), None),
        text=chr(10).join(page.text for page in pages if page.text),
        raw={"text_lines": [line.to_dict() for line in lines]},
        bbox_reliable=all(page.bbox_reliable for page in pages),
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


def parse_vl_markdown(text: str) -> OcrPageResult:
    """解析 PaddleOCR-VL 的 Markdown 输出。

    去掉 HTML/img 标签、空行、Markdown 表格分隔线与 MCP 追加的 `Pages: N`，
    其余按行生成 OcrLine（VL 不返回 bbox 与置信度）。raw 保留原始格式标识
    与 text_lines，便于前端/大模型复用。
    """
    cleaned = _HTML_TAG_RE.sub("", text.replace("\r\n", "\n").replace("\r", "\n"))
    stripped = cleaned.strip()
    if not stripped:
        raise OcrError("ocr_failed", "OCR 服务未检测到文字内容")
    if stripped.startswith("{") and '"error"' in stripped:
        raise OcrError("ocr_failed", "OCR 服务未检测到文字内容")

    lines: list[OcrLine] = []
    for raw_line in cleaned.split("\n"):
        line = raw_line.strip()
        if not line:
            continue
        if _PAGES_LINE_RE.match(line):
            continue
        if _TABLE_SEPARATOR_RE.match(line):
            continue
        lines.append(OcrLine(text=line))
    if not lines:
        raise OcrError("ocr_failed", "OCR 服务未检测到文字内容")
    joined = "\n".join(line.text for line in lines)
    return OcrPageResult(
        lines=tuple(lines),
        text=joined,
        confidence=None,
        raw={
            "format": "markdown",
            "text": joined,
            "text_lines": [line.to_dict() for line in lines],
        },
    )


def parse_vl_texts(texts: list[str]) -> OcrPageResult:
    """合并 VL 的多个 TextContent（detailed 模式会追加 Pages 行）后按 Markdown 解析。"""
    if not texts:
        raise OcrError("ocr_failed", "OCR 服务未返回文本内容")
    return parse_vl_markdown("\n".join(texts))


def _mark_rotated_bboxes(
    result: OcrPageResult, width: int, height: int
) -> OcrPageResult:
    """方向校正后 bbox 越界说明坐标位于旋转后的画面。

    保留 bbox 供大模型按空间位置配对菜名与价格，同时把页面尺寸换成
    旋转后的宽高；标记 bbox_reliable=False，前端不使用它做原图高亮。
    """
    def inside(bbox: tuple[float, float, float, float] | None) -> bool:
        if bbox is None:
            return True
        return -1 <= bbox[0] <= width + 1 and -1 <= bbox[1] <= height + 1 and bbox[2] <= width + 1 and bbox[3] <= height + 1

    if all(inside(line.bbox) for line in result.lines):
        return result
    return replace(result, width=height, height=width, bbox_reliable=False)


OPENAI_COMPAT_OCR_PROMPTS = {
    "qwen3_vl": (
        "请识别图片中的全部文字。只输出可见的文字内容，每行一条，保持原始顺序；"
        "不要翻译、不要解释、不要输出 Markdown 或代码块。"
    ),
    # DeepSeek-OCR 官方推荐以 "Free OCR." 触发纯文字输出，再补中文约束。
    "deepseek_ocr": (
        "Free OCR.\n"
        "请逐行输出图片中的全部文字，只保留可见内容，不要解释、不要翻译、不要输出 Markdown。"
    ),
}
DEFAULT_OPENAI_COMPAT_OCR_PROMPT = (
    "请识别图片中的全部文字。只输出可见的文字内容，每行一条；"
    "不要解释、不要翻译、不要输出 Markdown 或代码块。"
)


def _strip_code_fence(text: str) -> list[str]:
    """模型偶尔会用 ``` 包裹输出；丢弃围栏行后再按行拆分。"""
    lines = text.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    return [line for line in lines if not line.strip().startswith("```")]


class OpenAiCompatOcrClient:
    """经 OpenAI 兼容 /chat/completions 的视觉模型做 OCR。

    只发送图片与提示词；响应纯文本按行转换为 OcrLine（无 bbox/置信度），
    width/height 取自原图。错误统一转为可展示的中文 OcrError。
    """

    name = "openai_compat_ocr"

    def __init__(
        self,
        settings: Settings | None = None,
        effective: Any = None,
        *,
        prompt: str | None = None,
    ) -> None:
        self.settings = settings or get_settings()
        if effective is None:
            from .ocr_settings import get_effective_ocr

            effective = get_effective_ocr(self.settings)
        self.effective = effective
        self.provider = str(getattr(effective, "provider", "") or "custom_openai")
        self.label = str(getattr(effective, "label", "OCR 端点"))
        self.base_url = str(getattr(effective, "base_url", "") or "").strip().rstrip("/")
        self.model = str(getattr(effective, "model", "") or "").strip()
        self.api_key = str(getattr(effective, "api_key", "") or "").strip()
        self.timeout = max(10.0, float(self.settings.ocr_timeout_seconds))
        self.prompt = prompt or OPENAI_COMPAT_OCR_PROMPTS.get(
            self.provider, DEFAULT_OPENAI_COMPAT_OCR_PROMPT
        )

    def _complete(self, image_data_url: str) -> str:
        if not self.base_url:
            raise OcrError("ocr_unavailable", f"{self.label} 未配置 Base URL")
        if not self.model:
            raise OcrError("ocr_unavailable", f"{self.label} 未配置模型名")
        url = f"{self.base_url}/chat/completions"
        payload: dict[str, Any] = {
            "model": self.model,
            "messages": [
                {
                    "role": "user",
                    "content": [
                        {"type": "text", "text": self.prompt},
                        {"type": "image_url", "image_url": {"url": image_data_url}},
                    ],
                }
            ],
            "temperature": 0,
            "stream": False,
        }
        headers: dict[str, str] = {}
        if self.api_key:
            headers["Authorization"] = f"Bearer {self.api_key}"
        try:
            with _http_client(
                url, httpx.Timeout(self.timeout, connect=min(10.0, self.timeout))
            ) as client:
                response = client.post(url, headers=headers, json=payload)
        except httpx.TimeoutException as exc:
            raise OcrError(
                "ocr_timeout", f"OCR 端点请求超时（{self.timeout:g} 秒）"
            ) from exc
        except httpx.HTTPError as exc:
            raise OcrError("ocr_unavailable", f"无法连接 OCR 端点：{exc}") from exc

        status = response.status_code
        if status >= 400:
            if status in (401, 403):
                raise OcrError(
                    "ocr_failed",
                    f"OCR 端点鉴权失败（HTTP {status}），请检查 API Key",
                )
            if status == 429 or status >= 500:
                raise OcrError(
                    "ocr_failed", f"OCR 端点返回错误（HTTP {status}），请稍后重试"
                )
            raise OcrError(
                "ocr_failed",
                f"OCR 端点请求失败（HTTP {status}），请检查 Base URL 与模型名",
            )
        try:
            data = response.json()
        except ValueError as exc:
            raise OcrError("ocr_failed", "OCR 端点返回的不是 JSON 响应") from exc
        if not isinstance(data, dict):
            raise OcrError("ocr_failed", "OCR 端点响应格式异常")
        choices = data.get("choices")
        if not isinstance(choices, list) or not choices:
            raise OcrError("ocr_failed", "OCR 端点响应缺少 choices")
        choice = choices[0] if isinstance(choices[0], dict) else {}
        message = choice.get("message") if isinstance(choice.get("message"), dict) else {}
        raw_content = message.get("content")
        if isinstance(raw_content, list):
            content = "".join(
                str(part.get("text", "")) for part in raw_content if isinstance(part, dict)
            )
        elif isinstance(raw_content, str):
            content = raw_content
        else:
            content = ""
        if not content.strip():
            raise OcrError("ocr_failed", "OCR 端点未返回文字内容")
        return content

    def ocr_image(self, path: Path) -> OcrPageResult:
        image_path = Path(path)
        if not image_path.is_file():
            raise OcrError("ocr_failed", f"待识别图片不存在：{image_path}")
        try:
            image_bytes = image_path.read_bytes()
        except OSError as exc:
            raise OcrError("ocr_failed", f"读取待识别图片失败：{exc}") from exc
        image_size = _image_size(image_bytes)
        content = self._complete(_image_data_url(image_bytes))
        lines = tuple(
            OcrLine(text=line.strip())
            for line in _strip_code_fence(content)
            if line.strip()
        )
        if not lines:
            raise OcrError("ocr_failed", "OCR 端点未返回文字内容")
        return OcrPageResult(
            lines=lines,
            width=image_size[0] if image_size else None,
            height=image_size[1] if image_size else None,
            text="\n".join(line.text for line in lines),
            confidence=None,
        )

    def close(self) -> None:
        return None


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
    """真实 OCR 环境是否装好 paddleocr_mcp（结果缓存，安装后需重启服务）。

    Windows 上进程创建偶发 WinError 5（尤其紧跟在一次失败子进程之后），
    重试一次再判定不可用，避免把瞬时错误缓存成"未安装"。
    """
    command = [
        python,
        "-c",
        (
            "import importlib.util, sys; "
            "sys.exit(0 if importlib.util.find_spec('paddleocr_mcp') else 1)"
        ),
    ]
    for attempt in range(2):
        try:
            result = subprocess.run(
                command,
                capture_output=True,
                timeout=20,
                check=False,
            )
        except (OSError, subprocess.SubprocessError):
            if attempt == 0:
                time.sleep(0.2)
            continue
        return result.returncode == 0
    return False


def paddle_ocr_available(settings: Settings | None = None) -> bool:
    """本地 PaddleOCR MCP 是否可用（PP-OCRv6 与 PaddleOCR-VL 共用）。"""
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


def paddle_vl_cache_dir(settings: Settings | None = None) -> Path:
    """PaddleOCR-VL 模型缓存目录：<生效缓存目录>/official_models/PaddleOCR-VL-1.6。"""
    from .ocr_settings import get_cache_home

    settings = settings or get_settings()
    return get_cache_home(settings) / "official_models" / PADDLE_VL_MODEL


def paddle_vl_model_cached(settings: Settings | None = None) -> bool:
    """VL 权重是否已缓存。

    未缓存即不可用：识别前会检查，缺少模型时直接报错，不会自动下载。
    """
    return (paddle_vl_cache_dir(settings) / "model.safetensors").is_file()


def ocr_available(settings: Settings | None = None) -> bool:
    """按有效 OCR provider 判断是否具备识别条件（配置层面，不发网络请求）。"""
    settings = settings or get_settings()
    from .ocr_settings import get_effective_ocr

    effective = get_effective_ocr(settings)
    if effective.provider == "paddle_ppocr":
        return paddle_ocr_available(settings)
    if effective.provider == "paddle_vl":
        return paddle_ocr_available(settings) and paddle_vl_model_cached(settings)
    return effective.configured


def _nvidia_dll_dirs() -> list[str]:
    """Windows GPU 版 Paddle 需要把 nvidia-* 包的 bin 目录加入 PATH。"""
    root = Path(sys.prefix) / "Lib" / "site-packages" / "nvidia"
    if not root.is_dir():
        return []
    return [str(path / "bin") for path in root.iterdir() if (path / "bin").is_dir()]


def get_ocr_provider(settings: Settings | None = None) -> OcrProvider:
    """按有效 OCR provider 返回常驻 provider；配置不完整时抛出中文 OcrError。"""
    settings = settings or get_settings()
    if settings.ocr_mode == "fake":
        return FakeOcrProvider(settings)
    from .ocr_settings import get_effective_ocr

    effective = get_effective_ocr(settings)
    if effective.provider == "paddle_ppocr":
        # PP-OCRv6 的模型名固定，避免 .env 中的历史配置干扰 MCP 启动参数。
        return PaddleOcrMcpClient(
            settings.model_copy(update={"ocr_model": effective.model})
        )
    if effective.provider == "paddle_vl":
        # 不在识别时静默下载 1.9GB 权重：模型未就绪就直接提示，避免意外占用带宽/磁盘。
        if not paddle_vl_model_cached(settings):
            raise OcrError(
                "ocr_unavailable",
                "PaddleOCR-VL-1.6 模型未下载：请先下载到 "
                f"{paddle_vl_cache_dir(settings)}（约 1.9GB）",
            )
        # VL 模型名固定为 PaddleOCR-VL-1.6，由 MCP 工具 paddleocr_vl 承担识别。
        return PaddleOcrMcpClient(
            settings.model_copy(update={"ocr_model": PADDLE_VL_MODEL})
        )
    if not effective.base_url:
        raise OcrError("ocr_unavailable", f"{effective.label} 未配置 Base URL")
    if not effective.model:
        raise OcrError("ocr_unavailable", f"{effective.label} 未配置模型名")
    if effective.requires_key and not effective.api_key:
        raise OcrError("ocr_unavailable", f"{effective.label} 未配置 API Key")
    return OpenAiCompatOcrClient(settings, effective)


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
        from .ocr_settings import get_cache_home, get_effective_ocr

        cache_home = get_cache_home(self.settings)
        try:
            cache_home.mkdir(parents=True, exist_ok=True)
        except OSError:
            logger.warning("无法创建 OCR 缓存目录：%s", cache_home, exc_info=True)
        env = dict(os.environ)
        nvidia_dirs = _nvidia_dll_dirs()
        if nvidia_dirs:
            env["PATH"] = os.pathsep.join([*nvidia_dirs, env.get("PATH", "")])
        env["PADDLE_PDX_CACHE_HOME"] = str(cache_home)
        device = get_effective_ocr(self.settings).device
        if device in ("cpu", "gpu"):
            env["PADDLEOCR_MCP_DEVICE"] = device
        if self.settings.ocr_disable_mkldnn:
            env["PADDLE_PDX_ENABLE_MKLDNN_BYDEFAULT"] = "0"
        # cwd 用纯 ASCII 缓存目录，避免安装路径含中文用户名导致 Paddle 子进程失败。
        workdir = cache_home if cache_home.is_dir() else PROJECT_ROOT
        params = StdioServerParameters(
            command=python,
            args=[*OCR_ARGS, "--model", self.settings.ocr_model, *OCR_EXTRA_ARGS],
            cwd=str(workdir),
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
            tool = _mcp_tool_for_model(self.settings.ocr_model)
            if tool == _PADDLE_VL_TOOL:
                # VL 走文档解析：不传方向校正参数（MCP 未初始化这些预处理器，开启会报错），
                # 也不覆盖 max_new_tokens，沿用 PaddleOCR-VL 默认的 8192，避免长菜单被截断。
                arguments = {
                    "input_data": image_data_url,
                    "output_mode": "detailed",
                    "return_images": False,
                }
            else:
                arguments = {
                    "input_data": image_data_url,
                    "output_mode": "detailed",
                    "return_images": False,
                    "runtime_params": {
                        "use_doc_orientation_classify": True,
                        "use_doc_unwarping": True,
                        "use_textline_orientation": True,
                    },
                }
            try:
                result = await session.call_tool(
                    tool,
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
            if tool == _PADDLE_VL_TOOL:
                return parse_vl_texts(texts)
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
                    result = _mark_rotated_bboxes(result, *image_size)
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
