"""OCR 引擎设置：provider 元数据、本机持久化与有效配置解析。

OCR 设置独立于结构化大模型设置：`data/ocr_settings.json`（本机）优先，
其次 `.env` 的 `OCR_*`，最后内置默认值。API Key 只存在本机文件或环境变量，
绝不写日志、绝不经 API 回显。
"""

from __future__ import annotations

import json
import logging
import os
import threading
import time
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import httpx

from .config import DEFAULT_OCR_MODEL, Settings, get_settings

logger = logging.getLogger(__name__)

SETTINGS_FILENAME = "ocr_settings.json"
DEFAULT_OCR_PROVIDER = "paddle_ppocr"
DEFAULT_OCR_DEVICE = "auto"
OCR_DEVICES = ("auto", "cpu", "gpu")
PADDLE_VL_MODEL = "PaddleOCR-VL-1.6"
OLLAMA_BASE_URL = "http://127.0.0.1:11434/v1"
PROBE_TIMEOUT = 1.0
PROBE_CACHE_SECONDS = 5.0


@dataclass(frozen=True)
class OcrProviderOption:
    """OCR provider 静态元数据（README/设置页共用）。"""

    id: str
    label: str
    description: str
    default_model: str
    default_base_url: str = ""
    requires_base_url: bool = False
    requires_key: bool = False
    hint: str = ""


OCR_PROVIDER_OPTIONS: dict[str, OcrProviderOption] = {
    "paddle_ppocr": OcrProviderOption(
        id="paddle_ppocr",
        label="PP-OCRv6（本地）",
        description="本地 PaddleOCR MCP，速度快，适合清晰价目表（默认）",
        default_model=DEFAULT_OCR_MODEL,
        hint="需安装 paddleocr-mcp（uv sync --extra ocr），且 OCR_MODE=mcp；本地运行，不上传图片",
    ),
    "paddle_vl": OcrProviderOption(
        id="paddle_vl",
        label="PaddleOCR-VL-1.6（本地）",
        description="文档视觉大模型，复杂版面与表格更稳",
        default_model=PADDLE_VL_MODEL,
        hint="需先把约 1.9GB 模型下载到 OCR_CACHE_HOME；CPU 较慢，GPU 更快",
    ),
    "qwen3_vl": OcrProviderOption(
        id="qwen3_vl",
        label="Qwen3-VL（Ollama）",
        description="通过本机 Ollama 的 OpenAI 兼容接口识别，需支持视觉的模型",
        default_model="qwen3-vl:8b",
        default_base_url=OLLAMA_BASE_URL,
        hint="先安装 Ollama 并执行：ollama pull qwen3-vl:8b",
    ),
    "deepseek_ocr": OcrProviderOption(
        id="deepseek_ocr",
        label="DeepSeek-OCR（Ollama）",
        description="DeepSeek OCR 模型，通过 Ollama 的 OpenAI 兼容接口逐行输出文字",
        default_model="deepseek-ocr:3b",
        default_base_url=OLLAMA_BASE_URL,
        hint="先安装 Ollama 并执行：ollama pull deepseek-ocr:3b",
    ),
    "custom_openai": OcrProviderOption(
        id="custom_openai",
        label="自定义 OpenAI 兼容 OCR",
        description="对接任意兼容 /chat/completions 且支持图片输入的 OCR 服务",
        default_model="",
        requires_base_url=True,
        requires_key=False,
        hint="需填写 Base URL、模型名；API Key 可选（本地服务通常不需要）",
    ),
}


@dataclass(frozen=True)
class EffectiveOcr:
    provider: str
    label: str
    model: str
    base_url: str
    api_key: str
    requires_key: bool
    updated_at: str | None = None
    source: str = "env"  # env | file
    device: str = DEFAULT_OCR_DEVICE

    @property
    def configured(self) -> bool:
        """配置层面的可用性；本地 MCP 的可用性另行调用 paddle_ocr_available 检查。"""
        if self.provider in ("paddle_ppocr", "paddle_vl"):
            return True
        return bool(self.model) and bool(self.base_url) and (
            bool(self.api_key) or not self.requires_key
        )


_settings_lock = threading.RLock()
_probe_lock = threading.Lock()
_probe_cache: dict[str, tuple[float, bool]] = {}


# ---------------------------------------------------------------------------
# 读取与解析
# ---------------------------------------------------------------------------


def settings_path(settings: Settings | None = None) -> Path:
    settings = settings or get_settings()
    return Path(settings.data_dir) / SETTINGS_FILENAME


def normalize_ocr_provider(value: object) -> str | None:
    provider = str(value or "").strip().lower()
    return provider if provider in OCR_PROVIDER_OPTIONS else None


def _clean_text(value: object) -> str:
    return str(value or "").strip()


def _clean_url(value: object) -> str:
    return _clean_text(value).rstrip("/")


def normalize_ocr_device(value: object) -> str:
    """合法设备返回原值，否则返回空字符串。"""
    device = _clean_text(value).lower()
    return device if device in OCR_DEVICES else ""


def _effective_device(data: dict[str, Any] | None, settings: Settings) -> str:
    device = normalize_ocr_device((data or {}).get("device"))
    if device:
        return device
    return normalize_ocr_device(settings.ocr_device) or DEFAULT_OCR_DEVICE


def _runtime_device(device: str, settings: Settings) -> str:
    """CPU 运行时无法使用 GPU：有效设备回退 cpu，保存的文件值不变。"""
    if device == "gpu" and _clean_text(settings.menu2db_runtime).lower() == "cpu":
        return "cpu"
    return device


def _read_settings_file(settings: Settings) -> dict[str, Any] | None:
    path = settings_path(settings)
    try:
        if not path.is_file():
            return None
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        logger.warning("读取 %s 失败，回退 .env OCR 配置", SETTINGS_FILENAME, exc_info=True)
        return None
    return data if isinstance(data, dict) else None


def _env_provider(settings: Settings) -> str:
    provider = normalize_ocr_provider(settings.ocr_provider)
    if provider is None:
        logger.warning("OCR_PROVIDER 配置无效，回退 %s", DEFAULT_OCR_PROVIDER)
        return DEFAULT_OCR_PROVIDER
    return provider


def _env_defaults(provider: str, settings: Settings) -> tuple[str, str]:
    """provider 的默认 base/model：内置默认值 +（同 provider 时）.env 覆盖。"""
    option = OCR_PROVIDER_OPTIONS[provider]
    base_url = option.default_base_url
    model = option.default_model
    if provider == _env_provider(settings):
        base_url = _clean_url(settings.ocr_base_url) or base_url
        env_model = _clean_text(settings.ocr_model)
        # OCR_MODEL 的默认值仍是 PP-OCRv6，不能在切换到其他 provider 时误继承。
        if env_model and (provider == "paddle_ppocr" or env_model != DEFAULT_OCR_MODEL):
            model = env_model
    return base_url, model


def _paddle_effective(
    provider: str, *, source: str, updated_at: str | None, device: str
) -> EffectiveOcr:
    option = OCR_PROVIDER_OPTIONS[provider]
    model = DEFAULT_OCR_MODEL if provider == "paddle_ppocr" else option.default_model
    return EffectiveOcr(
        provider=provider,
        label=option.label,
        model=model,
        base_url="",
        api_key="",
        requires_key=False,
        updated_at=updated_at,
        source=source,
        device=device,
    )


def _openai_effective(
    provider: str,
    settings: Settings,
    *,
    existing: dict[str, Any] | None,
    existing_provider: str | None,
    source: str,
    updated_at: str | None,
    device: str,
) -> EffectiveOcr:
    option = OCR_PROVIDER_OPTIONS[provider]
    base_url, model = _env_defaults(provider, settings)
    api_key = ""
    if existing and existing_provider == provider:
        base_url = _clean_url(existing.get("base_url")) or base_url
        model = _clean_text(existing.get("model")) or model
        api_key = _clean_text(existing.get("api_key"))
    api_key = api_key or _clean_text(settings.ocr_api_key)
    return EffectiveOcr(
        provider=provider,
        label=option.label,
        model=model,
        base_url=base_url,
        api_key=api_key,
        requires_key=option.requires_key,
        updated_at=updated_at,
        source=source,
        device=device,
    )


def get_cache_home(settings: Settings | None = None) -> Path:
    """生效缓存根目录：data/ocr_settings.json 的 cache_home 优先，否则 .env 配置。"""
    settings = settings or get_settings()
    with _settings_lock:
        data = _read_settings_file(settings)
    raw = _clean_text((data or {}).get("cache_home"))
    if raw:
        return Path(raw).expanduser()
    return Path(settings.ocr_cache_home).expanduser()


def get_effective_ocr(settings: Settings | None = None) -> EffectiveOcr:
    """有效 OCR 引擎配置：本机设置文件 > .env > 内置默认。"""
    settings = settings or get_settings()
    with _settings_lock:
        data = _read_settings_file(settings)
    env_provider = _env_provider(settings)
    if not data:
        return _effective_for(env_provider, settings, None, source="env", updated_at=None)
    provider = normalize_ocr_provider(data.get("provider"))
    if provider is None:
        logger.warning("%s 的 provider 无效，回退 .env OCR 配置", SETTINGS_FILENAME)
        # provider 回退 .env，但设置文件里的 device 仍可生效。
        return _effective_for(env_provider, settings, data, source="env", updated_at=None)
    updated_at = _clean_text(data.get("updated_at")) or None
    return _effective_for(provider, settings, data, source="file", updated_at=updated_at)


def _effective_for(
    provider: str,
    settings: Settings,
    data: dict[str, Any] | None,
    *,
    source: str,
    updated_at: str | None,
) -> EffectiveOcr:
    device = _runtime_device(_effective_device(data, settings), settings)
    if provider in ("paddle_ppocr", "paddle_vl"):
        return _paddle_effective(
            provider, source=source, updated_at=updated_at, device=device
        )
    existing_provider = normalize_ocr_provider((data or {}).get("provider"))
    return _openai_effective(
        provider,
        settings,
        existing=data,
        existing_provider=existing_provider,
        source=source,
        updated_at=updated_at,
        device=device,
    )


# ---------------------------------------------------------------------------
# 保存
# ---------------------------------------------------------------------------


def save_ocr_settings(
    *,
    provider: str,
    base_url: str | None = None,
    model: str | None = None,
    api_key: str | None = None,
    device: str | None = None,
    settings: Settings | None = None,
) -> EffectiveOcr:
    """保存 OCR 引擎设置。

    `base_url`/`model` 缺省时使用已保存值、.env 或内置默认；
    `api_key` 为空或缺省表示保留已保存值；`device` 缺省表示保留原值。
    所有写入均为原子替换。
    """
    settings = settings or get_settings()
    normalized = normalize_ocr_provider(provider)
    if normalized is None:
        raise ValueError(f"不支持的 OCR provider：{provider}")
    option = OCR_PROVIDER_OPTIONS[normalized]
    clean_device = normalize_ocr_device(device) if device is not None else ""
    if device is not None and _clean_text(device) and not clean_device:
        raise ValueError(f"不支持的 OCR 设备：{device}")
    with _settings_lock:
        existing = _read_settings_file(settings) or {}
        existing_provider = normalize_ocr_provider(existing.get("provider"))
        old_key = _clean_text(existing.get("api_key"))
        new_key = _clean_text(api_key) or old_key or _clean_text(settings.ocr_api_key)

        if normalized in ("paddle_ppocr", "paddle_vl"):
            clean_base = ""
            clean_model = (
                DEFAULT_OCR_MODEL if normalized == "paddle_ppocr" else option.default_model
            )
        else:
            default_base, default_model = _env_defaults(normalized, settings)
            if existing_provider == normalized:
                default_base = _clean_url(existing.get("base_url")) or default_base
                default_model = _clean_text(existing.get("model")) or default_model
            clean_base = _clean_url(base_url) or default_base
            clean_model = _clean_text(model) or default_model
            if option.requires_base_url and not clean_base:
                raise ValueError("自定义 OCR 必须填写 Base URL")
            if not clean_model:
                raise ValueError("OCR 模型名不能为空")

        saved_device = clean_device or _clean_text(existing.get("device"))
        record = {
            **existing,
            "provider": normalized,
            "base_url": clean_base,
            "model": clean_model,
            "api_key": new_key,
            "updated_at": datetime.now().isoformat(timespec="seconds"),
        }
        if saved_device:
            record["device"] = saved_device
        path = settings_path(settings)
        path.parent.mkdir(parents=True, exist_ok=True)
        temp_path = path.with_name(path.name + ".tmp")
        temp_path.write_text(json.dumps(record, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(temp_path, path)
    return get_effective_ocr(settings)


def save_cache_home(cache_home: str, settings: Settings | None = None) -> None:
    """保存缓存根目录到 data/ocr_settings.json，保留 provider/model/api_key/updated_at。"""
    settings = settings or get_settings()
    clean = _clean_text(cache_home)
    if not clean:
        raise ValueError("缓存目录不能为空")
    with _settings_lock:
        existing = _read_settings_file(settings) or {}
        effective = get_effective_ocr(settings)
        record = {
            **existing,
            "provider": _clean_text(existing.get("provider")) or effective.provider,
            "base_url": _clean_url(existing.get("base_url")) or effective.base_url,
            "model": _clean_text(existing.get("model")) or effective.model,
            # 只保留文件内已有 Key，绝不把 .env 密钥落盘。
            "api_key": _clean_text(existing.get("api_key")),
            "updated_at": _clean_text(existing.get("updated_at"))
            or datetime.now().isoformat(timespec="seconds"),
            "cache_home": clean,
        }
        path = settings_path(settings)
        path.parent.mkdir(parents=True, exist_ok=True)
        temp_path = path.with_name(path.name + ".tmp")
        temp_path.write_text(json.dumps(record, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(temp_path, path)


def effective_from_override(
    settings: Settings | None = None,
    *,
    provider: str,
    base_url: str | None = None,
    model: str | None = None,
    api_key: str | None = None,
) -> EffectiveOcr:
    """用表单值构造临时有效配置（不持久化），供连接测试使用。"""
    settings = settings or get_settings()
    normalized = normalize_ocr_provider(provider)
    if normalized is None:
        raise ValueError(f"不支持的 OCR provider：{provider}")
    option = OCR_PROVIDER_OPTIONS[normalized]
    with _settings_lock:
        existing = _read_settings_file(settings) or {}
    device = _effective_device(existing, settings)
    if normalized in ("paddle_ppocr", "paddle_vl"):
        return _paddle_effective(
            normalized, source="override", updated_at=None, device=device
        )
    existing_provider = normalize_ocr_provider(existing.get("provider"))

    default_base, default_model = _env_defaults(normalized, settings)
    if existing_provider == normalized:
        default_base = _clean_url(existing.get("base_url")) or default_base
        default_model = _clean_text(existing.get("model")) or default_model
    clean_base = _clean_url(base_url) or default_base
    clean_model = _clean_text(model) or default_model

    key = _clean_text(api_key)
    if not key and existing_provider == normalized:
        key = _clean_text(existing.get("api_key"))
    key = key or _clean_text(settings.ocr_api_key)

    if option.requires_base_url and not clean_base:
        raise ValueError("自定义 OCR 必须填写 Base URL")
    if not clean_model:
        raise ValueError("OCR 模型名不能为空")
    return EffectiveOcr(
        provider=normalized,
        label=option.label,
        model=clean_model,
        base_url=clean_base,
        api_key=key,
        requires_key=option.requires_key,
        source="override",
        device=device,
    )


# ---------------------------------------------------------------------------
# 公共视图（脱敏）
# ---------------------------------------------------------------------------


def public_ocr_settings(settings: Settings | None = None) -> dict[str, Any]:
    """GET/PUT 返回体：不含 api_key 原文，只暴露是否已设置。"""
    settings = settings or get_settings()
    effective = get_effective_ocr(settings)
    from .ocr_download import download_status
    from .ocr_storage import storage_snapshot

    runtime = _clean_text(settings.menu2db_runtime).lower() or "unknown"
    return {
        "provider": effective.provider,
        "label": effective.label,
        "model": effective.model,
        "base_url": effective.base_url,
        "api_key_set": bool(effective.api_key),
        "available": _effective_available(effective, settings),
        "device": effective.device,
        "runtime": runtime,
        "devices": [
            {"id": "auto", "label": "自动", "available": True},
            {"id": "cpu", "label": "CPU", "available": True},
            {"id": "gpu", "label": "GPU（NVIDIA）", "available": runtime == "gpu"},
        ],
        "cache_home": str(get_cache_home(settings)),
        "storage": storage_snapshot(settings),
        "download": download_status(),
        "options": [_public_option(option, settings, effective) for option in OCR_PROVIDER_OPTIONS.values()],
    }


def _local_mcp_available(provider: str, settings: Settings) -> bool:
    """本地 MCP 类引擎是否"现在就能用"：运行环境 + VL 模型权重都要就绪。"""
    from .ocr import paddle_ocr_available, paddle_vl_model_cached

    if settings.ocr_mode == "fake":
        return True
    if not paddle_ocr_available(settings):
        return False
    return provider != "paddle_vl" or paddle_vl_model_cached(settings)


def _effective_available(effective: EffectiveOcr, settings: Settings) -> bool:
    if effective.provider in ("paddle_ppocr", "paddle_vl"):
        return _local_mcp_available(effective.provider, settings)
    if not effective.configured:
        return False
    if effective.provider in ("qwen3_vl", "deepseek_ocr"):
        return _endpoint_available(effective.base_url, effective.api_key)
    return True


def _base_for_option(
    option: OcrProviderOption, settings: Settings, effective: EffectiveOcr
) -> tuple[str, str]:
    if effective.provider == option.id:
        return effective.base_url, effective.api_key
    base_url, _ = _env_defaults(option.id, settings)
    return base_url, ""


def _public_option(
    option: OcrProviderOption, settings: Settings, effective: EffectiveOcr
) -> dict[str, Any]:
    if option.id in ("paddle_ppocr", "paddle_vl"):
        available = _local_mcp_available(option.id, settings)
    elif option.id == "custom_openai":
        available = effective.provider == option.id and effective.configured
    else:
        base_url, api_key = _base_for_option(option, settings, effective)
        available = bool(base_url) and _endpoint_available(base_url, api_key)
    return {
        "id": option.id,
        "label": option.label,
        "description": option.description,
        "available": available,
        "requires_base_url": option.requires_base_url,
        "requires_key": option.requires_key,
        "hint": option.hint,
    }


def _endpoint_available(base_url: str, api_key: str = "") -> bool:
    base = _clean_url(base_url)
    if not base:
        return False
    now = time.monotonic()
    with _probe_lock:
        cached = _probe_cache.get(base)
        if cached is not None and now - cached[0] < PROBE_CACHE_SECONDS:
            return cached[1]
    ok = _probe_models(base, api_key)
    with _probe_lock:
        _probe_cache[base] = (now, ok)
    return ok


_LOOPBACK_HOSTS = {"127.0.0.1", "localhost", "::1"}


def http_client(url: str, timeout: httpx.Timeout) -> httpx.Client:
    """本机端点忽略系统代理，避免 Ollama 请求被代理转发成 502。"""
    host = (urlparse(url).hostname or "").lower()
    return httpx.Client(timeout=timeout, trust_env=host not in _LOOPBACK_HOSTS)


def _probe_models(base_url: str, api_key: str = "") -> bool:
    headers: dict[str, str] = {}
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"
    try:
        with http_client(
            base_url, httpx.Timeout(PROBE_TIMEOUT, connect=min(0.6, PROBE_TIMEOUT))
        ) as client:
            response = client.get(f"{base_url}/models", headers=headers)
    except httpx.HTTPError:
        return False
    return response.status_code == 200


# ---------------------------------------------------------------------------
# 连接测试
# ---------------------------------------------------------------------------


def test_ocr(
    settings: Settings | None = None,
    *,
    provider: str | None = None,
    base_url: str | None = None,
    model: str | None = None,
    api_key: str | None = None,
) -> dict[str, object]:
    """测试当前或表单配置；任何失败都以 {ok:false,message} 返回，HTTP 仍为 200。"""
    settings = settings or get_settings()
    if provider is None or not _clean_text(provider):
        try:
            effective = get_effective_ocr(settings)
        except Exception as exc:  # noqa: BLE001
            logger.warning("读取 OCR 设置失败：%s", exc)
            return {"ok": False, "message": f"读取 OCR 设置失败：{exc}"}
    else:
        try:
            effective = effective_from_override(
                settings,
                provider=provider,
                base_url=base_url,
                model=model,
                api_key=api_key,
            )
        except ValueError as exc:
            return {"ok": False, "message": str(exc)}

    from .ocr import paddle_ocr_available, paddle_vl_model_cached

    if effective.provider == "paddle_ppocr":
        if paddle_ocr_available(settings):
            return {"ok": True, "message": "PP-OCRv6 本地 OCR 可用"}
        return {
            "ok": False,
            "message": "本地 OCR 不可用：请检查 OCR_MODE、OCR_PYTHON 配置与 paddleocr-mcp 安装",
        }
    if effective.provider == "paddle_vl":
        if not paddle_ocr_available(settings):
            return {
                "ok": False,
                "message": "本地 OCR 不可用：请检查 OCR_MODE、OCR_PYTHON 配置与 paddleocr-mcp 安装",
            }
        if not paddle_vl_model_cached(settings):
            return {
                "ok": False,
                "message": (
                    "PaddleOCR-VL-1.6 模型尚未下载（约 1.9GB）：请先下载到 "
                    "OCR_CACHE_HOME/official_models/PaddleOCR-VL-1.6 后再使用"
                ),
            }
        return {
            "ok": True,
            "message": "PaddleOCR-VL-1.6 本地 OCR 已可用（模型已缓存）",
        }
    if not effective.base_url:
        return {"ok": False, "message": "请填写 Base URL"}
    if not effective.model:
        return {"ok": False, "message": "请填写模型名"}
    if effective.requires_key and not effective.api_key:
        return {"ok": False, "message": "请填写 API Key"}
    return _test_openai_endpoint(effective, settings)


def _test_openai_endpoint(effective: EffectiveOcr, settings: Settings) -> dict[str, object]:
    base_url = effective.base_url.rstrip("/")
    url = f"{base_url}/models"
    headers: dict[str, str] = {}
    if effective.api_key:
        headers["Authorization"] = f"Bearer {effective.api_key}"
    timeout = min(10.0, max(1.0, float(settings.ocr_timeout_seconds)))
    try:
        with http_client(url, httpx.Timeout(timeout, connect=min(5.0, timeout))) as client:
            response = client.get(url, headers=headers)
    except httpx.TimeoutException:
        return {"ok": False, "message": f"连接 {effective.label} 超时，请确认服务已启动"}
    except httpx.HTTPError as exc:
        return {"ok": False, "message": f"无法连接 {effective.label}：{exc}"}

    status = response.status_code
    if status in (401, 403):
        return {
            "ok": False,
            "message": f"{effective.label} 鉴权失败（HTTP {status}），请检查 API Key",
        }
    if status >= 400:
        return {"ok": False, "message": f"{effective.label} 端点返回错误（HTTP {status}）"}

    note = ""
    model_ids = _model_ids(response)
    if model_ids and effective.model not in model_ids:
        note = f"；模型 {effective.model} 未在端点列表中，但端点可用"
    return {"ok": True, "message": f"{effective.label} 端点连接成功：{url}{note}"}


def _model_ids(response: httpx.Response) -> list[str]:
    try:
        data = response.json()
    except ValueError:
        return []
    items = data.get("data") if isinstance(data, dict) else data
    if not isinstance(items, list):
        return []
    result: list[str] = []
    for item in items:
        if isinstance(item, str):
            result.append(item)
        elif isinstance(item, dict):
            model_id = _clean_text(item.get("id") or item.get("name") or item.get("model"))
            if model_id:
                result.append(model_id)
    return result
