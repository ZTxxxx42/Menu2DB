"""文本大模型结构化适配：内置多厂商预设、运行时设置持久化、OpenAI 兼容 / Anthropic。

输入只包含 OCR 文本行，图片本身不发送给大模型。密钥只存在于
环境变量或 data/llm_settings.json，绝不写日志、绝不经 API 返回。
"""

from __future__ import annotations

import base64
import json
import logging
import os
import re
import threading
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, Protocol

import httpx
from pydantic import ValidationError

from . import prompts
from .config import DEFAULT_OCR_MODEL, Settings, get_settings
from .ocr import OcrPageResult, normalize_ocr_model
from .schemas import ExtractionPage

logger = logging.getLogger(__name__)

MAX_TOKENS = 16384
TEST_MAX_TOKENS = 1024
TEST_SYSTEM_PROMPT = "你是连通性测试助手。只输出 json，不要输出其他内容。"
TEST_USER_PROMPT = '请只输出这个 json：{"ok": true}'
_RETRY_DELAYS = (2, 8, 20, 30)
PROTOCOL_OPENAI = "openai_compat"
PROTOCOL_ANTHROPIC = "anthropic"
ANTHROPIC_VERSION = "2023-06-01"
SETTINGS_FILENAME = "llm_settings.json"


@dataclass(frozen=True)
class LLMPreset:
    id: str
    label: str
    protocol: str
    base_url: str
    models: tuple[str, ...]
    requires_key: bool
    supports_text: bool = True
    supports_vision: bool = False
    vision_models: tuple[str, ...] = ()


# 内置清单是「建议 + 无 Key/接口不可用时的回退」：models[0] 即默认模型，
# 实际可用模型以服务商 /models 返回为准，用户也可手输任意模型名。
LLM_PRESETS: dict[str, LLMPreset] = {
    "deepseek": LLMPreset(
        "deepseek",
        "DeepSeek",
        PROTOCOL_OPENAI,
        "https://api.deepseek.com",
        (
            "deepseek-flash",
            "deepseek-v4-pro",
            "deepseek-chat",
            "deepseek-reasoner",
        ),
        True,
        supports_vision=True,
        vision_models=("deepseek-flash",),
    ),
    "qwen": LLMPreset(
        "qwen",
        "通义千问",
        PROTOCOL_OPENAI,
        "https://dashscope.aliyuncs.com/compatible-mode/v1",
        (
            "qwen4-max",
            "qwen3.7-plus",
            "qwen3.8-flash",
            "qwen3.5-ocr",
            "qwen-max",
            "qwen-plus",
            "qwen-turbo",
            "qwen-vl-max",
            "qwen-vl-plus",
        ),
        True,
        supports_vision=True,
        vision_models=(
            "qwen4-max",
            "qwen3.7-plus",
            "qwen3.8-omni-flash",
            "qwen-vl-max",
            "qwen-vl-plus",
        ),
    ),
    "zhipu": LLMPreset(
        "zhipu",
        "智谱 GLM",
        PROTOCOL_OPENAI,
        "https://open.bigmodel.cn/api/paas/v4",
        (
            "glm-5.3",
            "glm-4.7",
            "glm-4.7-flashx",
            "glm-4-plus",
            "glm-4-air",
            "glm-4-flash",
            "glm-4v-plus",
            "glm-4v-flash",
        ),
        True,
        supports_vision=True,
        vision_models=(
            "glm-5.3-flash",
            "glm-4.6v",
            "glm-4v-plus",
            "glm-4v-flash",
        ),
    ),
    "moonshot": LLMPreset(
        "moonshot",
        "Moonshot Kimi",
        PROTOCOL_OPENAI,
        "https://api.moonshot.cn/v1",
        (
            "kimi-k3.1-pro",
            "kimi-k3",
            "kimi-k3.1-pro-highspeed",
            "moonshot-v1-8k",
            "moonshot-v1-32k",
            "moonshot-v1-128k",
            "kimi-latest",
        ),
        True,
        supports_vision=True,
        vision_models=("kimi-k3.1-pro", "kimi-k3", "kimi-latest"),
    ),
    "openai": LLMPreset(
        "openai",
        "OpenAI",
        PROTOCOL_OPENAI,
        "https://api.openai.com/v1",
        (
            "gpt-6.2-astra",
            "gpt-6.2-sol",
            "gpt-6.1-terra",
            "gpt-6-luna",
            "gpt-4o",
            "gpt-4o-mini",
            "gpt-4.1",
            "gpt-4.1-mini",
            "o3",
            "o4-mini",
        ),
        True,
        supports_vision=True,
        vision_models=(
            "gpt-6.2-astra",
            "gpt-6.2-sol",
            "gpt-6.1-terra",
            "gpt-6-luna",
            "gpt-4o",
            "gpt-4o-mini",
            "gpt-4.1",
            "gpt-4.1-mini",
            "o3",
            "o4-mini",
        ),
    ),
    "ollama": LLMPreset(
        "ollama",
        "Ollama（本地）",
        PROTOCOL_OPENAI,
        "http://127.0.0.1:11434/v1",
        (
            "qwen3-vl:8b",
            "qwen2.5vl:7b",
            "gemma3:12b",
            "minicpm-v:8b",
            "deepseek-ocr:3b",
            "qwen2.5vl:3b",
            "llama3.2-vision:11b",
        ),
        False,
        supports_vision=True,
        vision_models=(
            "qwen3-vl:8b",
            "qwen2.5vl:7b",
            "gemma3:12b",
            "minicpm-v:8b",
            "llama3.2-vision:11b",
            "deepseek-ocr:3b",
            "qwen2.5vl:3b",
        ),
    ),
    "anthropic": LLMPreset(
        "anthropic",
        "Anthropic",
        PROTOCOL_ANTHROPIC,
        "https://api.anthropic.com",
        (
            "claude-opus-5-5",
            "claude-sonnet-5-5",
            "claude-haiku-5-5",
            "claude-fable-5-2",
            "claude-sonnet-4-5",
            "claude-opus-4-1",
            "claude-haiku-4-5",
        ),
        True,
        supports_vision=True,
        vision_models=(
            "claude-opus-5-5",
            "claude-sonnet-5-5",
            "claude-haiku-5-5",
            "claude-fable-5-2",
            "claude-sonnet-4-5",
            "claude-opus-4-1",
            "claude-haiku-4-5",
        ),
    ),
    "custom": LLMPreset(
        "custom",
        "自定义（OpenAI 兼容）",
        PROTOCOL_OPENAI,
        "",
        (),
        False,
        supports_vision=True,
    ),
}


@dataclass(frozen=True)
class LLMSettings:
    provider: str
    model: str
    base_url: str
    api_key: str
    updated_at: str | None = None
    source: str = "env"  # env | file


@dataclass(frozen=True)
class EffectiveLLM:
    provider: str
    label: str
    model: str
    base_url: str
    api_key: str
    protocol: str
    requires_key: bool
    configured: bool


_settings_lock = threading.RLock()


def settings_path(settings: Settings | None = None) -> Path:
    settings = settings or get_settings()
    return Path(settings.data_dir) / SETTINGS_FILENAME


def _normalize_provider(value: object) -> str | None:
    provider = str(value or "").strip().lower()
    if provider in LLM_PRESETS or provider == "fake":
        return provider
    return None


def _env_settings(settings: Settings) -> LLMSettings:
    provider = _normalize_provider(settings.llm_provider) or "custom"
    return LLMSettings(
        provider=provider,
        model=(settings.llm_model or "").strip(),
        base_url=(settings.llm_base_url or "").strip().rstrip("/"),
        api_key=(settings.llm_api_key or "").strip(),
        source="env",
    )


def _read_settings_file(settings: Settings) -> dict[str, object] | None:
    path = settings_path(settings)
    try:
        if not path.is_file():
            return None
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        logger.warning("读取 %s 失败，回退 .env 配置", SETTINGS_FILENAME, exc_info=True)
        return None
    return data if isinstance(data, dict) else None


def _env_ocr_model(settings: Settings) -> str:
    try:
        return normalize_ocr_model(settings.ocr_model)
    except ValueError:
        logger.warning("OCR_MODEL 配置无效，回退默认模型 %s", DEFAULT_OCR_MODEL)
        return DEFAULT_OCR_MODEL


def _ocr_model_from_data(data: dict[str, object] | None, settings: Settings) -> str:
    if data and data.get("ocr_model") is not None:
        try:
            return normalize_ocr_model(data.get("ocr_model"))
        except ValueError:
            logger.warning("llm_settings.json 的 ocr_model 无效，回退 .env 配置")
    return _env_ocr_model(settings)


def get_ocr_model(settings: Settings | None = None) -> str:
    """有效 OCR 模型：本机设置文件优先，其次 .env，最后默认值。"""
    settings = settings or get_settings()
    with _settings_lock:
        data = _read_settings_file(settings)
    return _ocr_model_from_data(data, settings)


def get_llm_settings(settings: Settings | None = None) -> LLMSettings:
    """运行时设置优先，缺失/损坏时回退 .env；密钥优先设置文件，其次环境变量。"""
    settings = settings or get_settings()
    env = _env_settings(settings)
    with _settings_lock:
        data = _read_settings_file(settings)
    if not data:
        return env
    provider = _normalize_provider(data.get("provider"))
    if provider is None or provider == "fake":
        logger.warning("llm_settings.json 的 provider 无效，回退 .env 配置")
        return env
    preset = LLM_PRESETS.get(provider)
    model = str(data.get("model") or "").strip()
    if not model and preset and preset.models:
        model = preset.models[0]
    base_url = str(data.get("base_url") or "").strip().rstrip("/")
    if not base_url and preset:
        base_url = preset.base_url
    file_key = str(data.get("api_key") or "").strip()
    return LLMSettings(
        provider=provider,
        model=model or env.model,
        base_url=base_url or env.base_url,
        api_key=file_key or env.api_key,
        updated_at=str(data.get("updated_at") or "") or None,
        source="file",
    )


def save_llm_settings(
    *,
    provider: str,
    model: str,
    base_url: str | None = None,
    api_key: str | None = None,
    ocr_model: str | None = None,
    settings: Settings | None = None,
) -> LLMSettings:
    """保存运行时设置；api_key 缺省或空字符串、ocr_model 缺省时保留原值。"""
    settings = settings or get_settings()
    normalized = _normalize_provider(provider)
    if normalized is None or normalized == "fake":
        raise ValueError(f"不支持的 provider：{provider}")
    preset = LLM_PRESETS[normalized]
    clean_model = (model or "").strip()
    if not clean_model:
        raise ValueError("模型名不能为空")
    clean_base = (base_url or "").strip().rstrip("/") or preset.base_url
    if not clean_base:
        raise ValueError("自定义 provider 必须填写 Base URL")
    clean_ocr_model = normalize_ocr_model(ocr_model) if ocr_model is not None else None
    with _settings_lock:
        existing = _read_settings_file(settings) or {}
        old_key = str(existing.get("api_key") or "").strip()
        new_key = (api_key or "").strip() or old_key
        record = {
            "provider": normalized,
            "model": clean_model,
            "base_url": clean_base,
            "api_key": new_key,
            "updated_at": datetime.now().isoformat(timespec="seconds"),
        }
        if clean_ocr_model is not None:
            record["ocr_model"] = clean_ocr_model
        else:
            try:
                existing_ocr_model = normalize_ocr_model(existing.get("ocr_model"))
            except ValueError:
                pass
            else:
                record["ocr_model"] = existing_ocr_model
        path = settings_path(settings)
        path.parent.mkdir(parents=True, exist_ok=True)
        temp_path = path.with_name(path.name + ".tmp")
        temp_path.write_text(json.dumps(record, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(temp_path, path)
    return get_llm_settings(settings)


def get_effective_llm(settings: Settings | None = None) -> EffectiveLLM:
    base = get_llm_settings(settings)
    if base.provider == "fake":
        return EffectiveLLM(
            provider="fake",
            label="Fake",
            model="fake",
            base_url="",
            api_key="",
            protocol="fake",
            requires_key=False,
            configured=True,
        )
    preset = LLM_PRESETS.get(base.provider) or LLM_PRESETS["custom"]
    model = base.model or (preset.models[0] if preset.models else "")
    base_url = base.base_url or preset.base_url
    configured = bool(model) and bool(base_url) and (bool(base.api_key) or not preset.requires_key)
    return EffectiveLLM(
        provider=preset.id,
        label=preset.label,
        model=model,
        base_url=base_url,
        api_key=base.api_key,
        protocol=preset.protocol,
        requires_key=preset.requires_key,
        configured=configured,
    )


def describe_missing(effective: EffectiveLLM) -> str:
    if effective.configured:
        return ""
    missing: list[str] = []
    if not effective.model:
        missing.append("模型名")
    if not effective.base_url:
        missing.append("Base URL")
    if effective.requires_key and not effective.api_key:
        missing.append("API Key")
    return "大模型未配置完整：" + "、".join(missing or ["API Key"]) + "，请在设置页填写后重试"


def missing_config_message(settings: Settings | None = None) -> str:
    return describe_missing(get_effective_llm(settings))


def effective_from_override(
    settings: Settings | None = None,
    *,
    provider: str,
    model: str,
    base_url: str | None = None,
    api_key: str | None = None,
) -> EffectiveLLM:
    """用请求体表单值构造临时有效配置（不持久化）。

    api_key 为空时回退到“已保存的同 provider key”，再回退环境变量。
    """
    settings = settings or get_settings()
    normalized = _normalize_provider(provider)
    if normalized is None:
        raise ValueError(f"不支持的 provider：{provider}")
    if normalized == "fake":
        return EffectiveLLM("fake", "Fake", "fake", "", "", "fake", False, True)
    preset = LLM_PRESETS[normalized]
    clean_model = (model or "").strip()
    if not clean_model:
        raise ValueError("模型名不能为空")

    saved = get_llm_settings(settings)
    file_data = _read_settings_file(settings) or {}
    file_provider = _normalize_provider(file_data.get("provider"))
    if api_key is not None and api_key.strip():
        key = api_key.strip()
    elif file_provider == normalized:
        key = str(file_data.get("api_key") or "").strip() or settings.llm_api_key.strip()
    else:
        key = settings.llm_api_key.strip()

    clean_base = (base_url or "").strip().rstrip("/")
    if not clean_base and saved.provider == normalized:
        clean_base = saved.base_url
    if not clean_base:
        clean_base = preset.base_url
    if not clean_base:
        raise ValueError("自定义 provider 必须填写 Base URL")

    configured = bool(clean_model) and bool(clean_base) and (
        bool(key) or not preset.requires_key
    )
    return EffectiveLLM(
        provider=preset.id,
        label=preset.label,
        model=clean_model,
        base_url=clean_base,
        api_key=key,
        protocol=preset.protocol,
        requires_key=preset.requires_key,
        configured=configured,
    )


def public_current(settings: Settings | None = None) -> dict[str, object]:
    effective = get_effective_llm(settings)
    return {
        "provider": effective.provider,
        "model": effective.model,
        "base_url": effective.base_url,
        "protocol": effective.protocol,
        "configured": effective.configured,
        "supports_text": _provider_supports_text(effective.provider),
        "supports_vision": supports_vision(effective.provider, effective.model),
    }


_VISION_MODEL_HINTS = (
    "vl",
    "vision",
    "4v",
    "gpt-4o",
    "gpt-4.1",
    "gpt-5",
    "gpt-6",
    "claude",
    "gemini",
    "kimi-k3",
    "gemma3",
    "llava",
    "internvl",
    "minicpm-v",
    "pixtral",
    "omni",
)


def supports_vision(provider: str | None, model: str | None) -> bool:
    """判断 provider/model 是否能读图：预设视觉模型 + 模型名启发式；custom 自负。"""
    provider_id = (provider or "").strip().lower()
    model_name = (model or "").strip()
    if provider_id == "fake":
        return True
    preset = LLM_PRESETS.get(provider_id)
    if preset is None or provider_id == "custom":
        return bool(model_name)
    if model_name in preset.vision_models:
        return True
    lowered = model_name.casefold()
    return any(hint in lowered for hint in _VISION_MODEL_HINTS)


def _provider_supports_text(provider: str | None) -> bool:
    provider_id = (provider or "").strip().lower()
    if provider_id == "fake":
        return True
    preset = LLM_PRESETS.get(provider_id)
    return bool(preset.supports_text) if preset else True


def public_presets(settings: Settings | None = None) -> list[dict[str, object]]:
    effective = get_effective_llm(settings)
    return [
        {
            "id": preset.id,
            "label": preset.label,
            "protocol": preset.protocol,
            "base_url": preset.base_url,
            "models": list(preset.models),
            "requires_key": preset.requires_key,
            "supports_text": preset.supports_text,
            "supports_vision": preset.supports_vision,
            "vision_models": list(preset.vision_models),
            "configured": preset.id == effective.provider and effective.configured,
        }
        for preset in LLM_PRESETS.values()
    ]


def llm_configured(settings: Settings | None = None) -> bool:
    return get_effective_llm(settings).configured


class LLMError(Exception):
    """可向用户展示的中文错误。"""

    code = "llm_error"

    def __init__(self, message: str, *, raw_response: str | None = None) -> None:
        super().__init__(message)
        self.message = message
        self.raw_response = raw_response

    def __str__(self) -> str:
        return self.message


class LLMConfigError(LLMError):
    code = "llm_not_configured"


class LLMRequestError(LLMError):
    code = "llm_request_failed"


class LLMResponseError(LLMError):
    code = "llm_invalid_response"


class LLMTruncatedError(LLMResponseError):
    code = "llm_truncated"


class _RetryableError(Exception):
    """内部异常：仅超时 / 429 / 5xx 使用，触发指数退避重试。"""


@dataclass(frozen=True)
class Completion:
    content: str
    tokens_in: int | None = None
    tokens_out: int | None = None
    finish_reason: str | None = None


@dataclass(frozen=True)
class StructureResult:
    page: ExtractionPage
    raw_response: str
    latency_ms: int
    tokens_in: int | None
    tokens_out: int | None
    provider: str
    model: str
    prompt_version: str


class ExtractedJSONError(ValueError):
    """模型输出不是合法 JSON 或不符合契约。"""


class StructuringProvider(Protocol):
    name: str
    model: str

    def structure(
        self,
        ocr: OcrPageResult,
        *,
        page_index: int,
        total_pages: int,
        known_categories: Sequence[str] = (),
    ) -> StructureResult: ...


def _int_or_none(value: object) -> int | None:
    try:
        return int(value) if value is not None else None
    except (TypeError, ValueError):
        return None


def _format_validation_error(exc: ValidationError) -> str:
    parts: list[str] = []
    for error in exc.errors()[:10]:
        location = ".".join(str(item) for item in error.get("loc", ()))
        message = str(error.get("msg", ""))
        parts.append(f"{location}: {message}" if location else message)
    return "；".join(parts)[:1200]


def parse_extraction_content(content: str) -> ExtractionPage:
    """去 Markdown 围栏 -> 直接 loads -> 截取首尾花括号，再做严格契约校验。"""
    text = (content or "").strip()
    if not text:
        raise ExtractedJSONError("模型返回内容为空")
    if text.startswith("```"):
        text = re.sub(r"^```[A-Za-z0-9_-]*\s*", "", text)
        text = re.sub(r"\s*```$", "", text.strip())
    try:
        data = json.loads(text)
    except json.JSONDecodeError:
        start = text.find("{")
        end = text.rfind("}")
        if start < 0 or end <= start:
            raise ExtractedJSONError("输出不是合法 JSON 对象") from None
        try:
            data = json.loads(text[start : end + 1])
        except json.JSONDecodeError as exc:
            raise ExtractedJSONError(f"输出不是合法 JSON：{exc.msg}") from exc
    if not isinstance(data, dict):
        raise ExtractedJSONError("输出 JSON 顶层必须是对象")
    try:
        return ExtractionPage.model_validate(data)
    except ValidationError as exc:
        raise ExtractedJSONError(_format_validation_error(exc)) from exc


def _add_tokens(left: int | None, right: int | None) -> int | None:
    if left is None and right is None:
        return None
    return (left or 0) + (right or 0)


def _image_mime(data: bytes) -> str:
    if data.startswith(bytes.fromhex("89504e470d0a1a0a")):
        return "image/png"
    if len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    return "image/jpeg"


def _image_data_url(data: bytes) -> str:
    return (
        "data:"
        + _image_mime(data)
        + ";base64,"
        + base64.b64encode(data).decode("ascii")
    )


def _response_snippet(response: httpx.Response) -> str:
    try:
        text = response.text
    except Exception:  # noqa: BLE001
        return ""
    return " ".join(text.split())[:300]


class BaseLLM:
    """公共流程：调用 -> 严格校验 -> 失败一次修复 -> 记录 token/latency。"""

    def __init__(self, settings: Settings, effective: EffectiveLLM | None = None) -> None:
        self.settings = settings
        self.effective = effective or get_effective_llm(settings)
        self.model = self.effective.model
        self.name = self.effective.provider
        self.label = self.effective.label

    def _timeout(self) -> httpx.Timeout:
        total = float(self.settings.llm_timeout_seconds)
        return httpx.Timeout(total, connect=min(20.0, total))

    def _complete(
        self,
        system: str,
        user: str,
        *,
        max_tokens: int = MAX_TOKENS,
        image_bytes: bytes | None = None,
    ) -> Completion:
        raise NotImplementedError

    def _raise_status_error(self, response: httpx.Response) -> None:
        status = response.status_code
        snippet = _response_snippet(response)
        if status == 429 or status >= 500:
            raise _RetryableError(f"HTTP {status}：{snippet}")
        if status in (401, 403):
            raise LLMConfigError(
                f"{self.label}鉴权失败（HTTP {status}），请检查 API Key 是否正确、是否已过期"
            )
        raise LLMConfigError(
            f"{self.label}请求失败（HTTP {status}）：{snippet}。"
            "请检查 Base URL、模型名与 provider 配置"
        )

    def _call_with_retries(
        self,
        system: str,
        user: str,
        *,
        max_tokens: int = MAX_TOKENS,
        image_bytes: bytes | None = None,
    ) -> Completion:
        retries = max(0, int(self.settings.llm_max_retries))
        for attempt in range(retries + 1):
            try:
                return self._complete(
                    system,
                    user,
                    max_tokens=max_tokens,
                    image_bytes=image_bytes,
                )
            except _RetryableError as exc:
                if attempt >= retries:
                    raise LLMRequestError(f"{self.label}调用失败：{exc}") from exc
                delay = _RETRY_DELAYS[min(attempt, len(_RETRY_DELAYS) - 1)]
                logger.warning(
                    "%s 请求失败（%s），%s 秒后重试（%s/%s）",
                    self.label,
                    exc,
                    delay,
                    attempt + 1,
                    retries,
                )
                time.sleep(delay)
        raise LLMRequestError(f"{self.label}调用失败")

    def _run_structure(
        self,
        system: str,
        user: str,
        *,
        image_bytes: bytes | None,
        repair_builder: Callable[[str, str, str], str],
    ) -> StructureResult:
        started = time.perf_counter()
        completion = self._call_with_retries(system, user, image_bytes=image_bytes)
        tokens_in = completion.tokens_in
        tokens_out = completion.tokens_out
        content = completion.content
        try:
            page = parse_extraction_content(content)
        except ExtractedJSONError as first_error:
            logger.warning("%s 输出不符合契约，发起一次修复调用：%s", self.label, first_error)
            repair_user = repair_builder(user, content, str(first_error))
            repaired = self._call_with_retries(
                system,
                repair_user,
                image_bytes=image_bytes,
            )
            tokens_in = _add_tokens(tokens_in, repaired.tokens_in)
            tokens_out = _add_tokens(tokens_out, repaired.tokens_out)
            content = repaired.content
            try:
                page = parse_extraction_content(content)
            except ExtractedJSONError as second_error:
                raise LLMResponseError(
                    f"{self.label}输出不符合提取契约：{second_error}",
                    raw_response=content,
                ) from second_error
        latency_ms = int((time.perf_counter() - started) * 1000)
        return StructureResult(
            page=page,
            raw_response=content,
            latency_ms=latency_ms,
            tokens_in=tokens_in,
            tokens_out=tokens_out,
            provider=self.name,
            model=self.model,
            prompt_version=prompts.PROMPT_VERSION,
        )

    def structure(
        self,
        ocr: OcrPageResult,
        *,
        page_index: int,
        total_pages: int,
        known_categories: Sequence[str] = (),
    ) -> StructureResult:
        system = prompts.SYSTEM_PROMPT
        user = prompts.build_user_prompt(page_index, total_pages, ocr, known_categories)
        return self._run_structure(
            system,
            user,
            image_bytes=None,
            repair_builder=prompts.build_repair_prompt,
        )

    def structure_image(
        self,
        image_bytes: bytes,
        *,
        page_index: int,
        total_pages: int,
        known_categories: Sequence[str] = (),
    ) -> StructureResult:
        if not image_bytes:
            raise LLMRequestError("视觉识别缺少页面图片")
        system = prompts.VLM_SYSTEM_PROMPT
        user = prompts.build_vlm_user_prompt(page_index, total_pages, known_categories)
        return self._run_structure(
            system,
            user,
            image_bytes=image_bytes,
            repair_builder=prompts.build_vlm_repair_prompt,
        )


class OpenAICompatProvider(BaseLLM):
    """OpenAI 兼容 /chat/completions（DeepSeek / 通义 / 智谱 / Moonshot / OpenAI / Ollama / vLLM）。"""

    def _complete(
        self,
        system: str,
        user: str,
        *,
        max_tokens: int = MAX_TOKENS,
        image_bytes: bytes | None = None,
    ) -> Completion:
        if self.effective.requires_key and not self.effective.api_key:
            raise LLMConfigError(f"{self.label}未配置 API Key，请在设置页填写后重试")
        if not self.effective.base_url:
            raise LLMConfigError(f"{self.label}未配置 Base URL")
        url = f"{self.effective.base_url.rstrip('/')}/chat/completions"
        if image_bytes:
            user_content: object = [
                {"type": "text", "text": user},
                {"type": "image_url", "image_url": {"url": _image_data_url(image_bytes)}},
            ]
        else:
            user_content = user
        payload: dict[str, object] = {
            "model": self.model,
            "messages": [
                {"role": "system", "content": system},
                {"role": "user", "content": user_content},
            ],
            "temperature": 0,
            "max_tokens": max_tokens,
            "stream": False,
        }
        if self.settings.llm_json_mode:
            payload["response_format"] = {"type": "json_object"}
        headers: dict[str, str] = {}
        if self.effective.api_key:
            headers["Authorization"] = f"Bearer {self.effective.api_key}"
        try:
            with httpx.Client(timeout=self._timeout()) as client:
                response = client.post(url, headers=headers, json=payload)
        except httpx.TimeoutException as exc:
            raise _RetryableError(f"请求超时（{self.settings.llm_timeout_seconds:g} 秒）") from exc
        except httpx.TransportError as exc:
            raise _RetryableError(f"网络错误：{exc}") from exc

        if response.status_code >= 400:
            self._raise_status_error(response)
        try:
            data = response.json()
        except ValueError as exc:
            raise LLMResponseError("大模型返回的不是 JSON 响应") from exc
        if not isinstance(data, dict):
            raise LLMResponseError("大模型响应格式异常")

        choices = data.get("choices")
        if not isinstance(choices, list) or not choices:
            raise LLMResponseError(
                "大模型响应缺少 choices",
                raw_response=json.dumps(data, ensure_ascii=False)[:2000],
            )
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
        finish_reason = choice.get("finish_reason")
        if finish_reason == "length":
            raise LLMTruncatedError(
                "模型输出被截断（finish_reason=length），请拆分该页或减少单页行数后重试",
                raw_response=content,
            )
        if not content.strip():
            raise LLMResponseError(
                "大模型返回内容为空",
                raw_response=json.dumps(data, ensure_ascii=False)[:2000],
            )
        usage = data.get("usage") if isinstance(data.get("usage"), dict) else {}
        return Completion(
            content=content,
            tokens_in=_int_or_none(usage.get("prompt_tokens")),
            tokens_out=_int_or_none(usage.get("completion_tokens")),
            finish_reason=finish_reason if isinstance(finish_reason, str) else None,
        )


# 兼容旧代码/测试中的类名
DeepSeekProvider = OpenAICompatProvider


class AnthropicProvider(BaseLLM):
    """Anthropic /v1/messages（纯文本，不需要工具调用，提示词已要求只输出 JSON）。"""

    def _complete(
        self,
        system: str,
        user: str,
        *,
        max_tokens: int = MAX_TOKENS,
        image_bytes: bytes | None = None,
    ) -> Completion:
        if not self.effective.api_key:
            raise LLMConfigError(f"{self.label}未配置 API Key，请在设置页填写后重试")
        base_url = self.effective.base_url.rstrip("/") or "https://api.anthropic.com"
        url = f"{base_url}/messages" if base_url.endswith("/v1") else f"{base_url}/v1/messages"
        blocks: list[dict[str, object]] = []
        if image_bytes:
            blocks.append(
                {
                    "type": "image",
                    "source": {
                        "type": "base64",
                        "media_type": _image_mime(image_bytes),
                        "data": base64.b64encode(image_bytes).decode("ascii"),
                    },
                }
            )
        blocks.append({"type": "text", "text": user})
        payload = {
            "model": self.model,
            "max_tokens": max_tokens,
            "temperature": 0,
            "system": system,
            "messages": [{"role": "user", "content": blocks}],
        }
        headers = {
            "x-api-key": self.effective.api_key,
            "anthropic-version": ANTHROPIC_VERSION,
            "content-type": "application/json",
        }
        try:
            with httpx.Client(timeout=self._timeout()) as client:
                response = client.post(url, headers=headers, json=payload)
        except httpx.TimeoutException as exc:
            raise _RetryableError(f"请求超时（{self.settings.llm_timeout_seconds:g} 秒）") from exc
        except httpx.TransportError as exc:
            raise _RetryableError(f"网络错误：{exc}") from exc

        if response.status_code >= 400:
            self._raise_status_error(response)
        try:
            data = response.json()
        except ValueError as exc:
            raise LLMResponseError("Anthropic 返回的不是 JSON 响应") from exc
        if not isinstance(data, dict):
            raise LLMResponseError("Anthropic 响应格式异常")

        blocks = data.get("content")
        blocks = blocks if isinstance(blocks, list) else []
        content = "".join(
            str(block.get("text", ""))
            for block in blocks
            if isinstance(block, dict) and block.get("type") == "text"
        )
        stop_reason = data.get("stop_reason")
        if stop_reason == "max_tokens":
            raise LLMTruncatedError(
                "模型输出被截断（stop_reason=max_tokens），请拆分该页或减少单页行数后重试",
                raw_response=content,
            )
        if not content.strip():
            raise LLMResponseError(
                "Anthropic 返回内容为空",
                raw_response=json.dumps(data, ensure_ascii=False)[:2000],
            )
        usage = data.get("usage") if isinstance(data.get("usage"), dict) else {}
        return Completion(
            content=content,
            tokens_in=_int_or_none(usage.get("input_tokens")),
            tokens_out=_int_or_none(usage.get("output_tokens")),
            finish_reason=stop_reason if isinstance(stop_reason, str) else None,
        )


class FakeStructurer(BaseLLM):
    """无网络的 Fake 结构化：返回夹具 / 抛错 / 延迟。

    环境变量：FAKE_LLM_FIXTURE / FAKE_LLM_VISION_FIXTURE（JSON，对象或按页数组）、
    FAKE_LLM_ERROR、FAKE_LLM_TEXT_ERROR、FAKE_LLM_VISION_ERROR、FAKE_LLM_DELAY。
    """

    def __init__(
        self,
        settings: Settings | None = None,
        *,
        fixture: object | None = None,
        vision_fixture: object | None = None,
        error: str | None = None,
        text_error: str | None = None,
        vision_error: str | None = None,
        delay: float = 0.0,
        effective: EffectiveLLM | None = None,
    ) -> None:
        super().__init__(settings or get_settings(), effective)
        self.name = "fake"
        self.label = "FakeStructurer"
        self.model = "fake"
        if fixture is None:
            raw_fixture = os.environ.get("FAKE_LLM_FIXTURE", "").strip()
            if raw_fixture:
                try:
                    fixture = json.loads(raw_fixture)
                except json.JSONDecodeError as exc:
                    raise LLMConfigError("FAKE_LLM_FIXTURE 不是合法 JSON") from exc
        if vision_fixture is None:
            raw_vision = os.environ.get("FAKE_LLM_VISION_FIXTURE", "").strip()
            if raw_vision:
                try:
                    vision_fixture = json.loads(raw_vision)
                except json.JSONDecodeError as exc:
                    raise LLMConfigError("FAKE_LLM_VISION_FIXTURE 不是合法 JSON") from exc
        self.fixture = fixture
        self.vision_fixture = vision_fixture
        self.error = error if error is not None else (os.environ.get("FAKE_LLM_ERROR", "").strip() or None)
        self.text_error = (
            text_error
            if text_error is not None
            else (os.environ.get("FAKE_LLM_TEXT_ERROR", "").strip() or None)
        )
        self.vision_error = (
            vision_error
            if vision_error is not None
            else (os.environ.get("FAKE_LLM_VISION_ERROR", "").strip() or None)
        )
        self.delay = delay or float(os.environ.get("FAKE_LLM_DELAY", "0") or 0)

    def _fixture_for(self, page_index: int, fixture: object | None = None) -> dict[str, object]:
        selected = self.fixture if fixture is None else fixture
        if isinstance(selected, dict):
            return selected
        if isinstance(selected, list) and selected:
            index = min(max(page_index - 1, 0), len(selected) - 1)
            item = selected[index]
            return item if isinstance(item, dict) else {}
        return {
            "schema_version": "1.0",
            "page": {"index": page_index, "kind": "price_list", "language": "zh-CN", "notes": "fake"},
            "categories": [],
            "rows": [],
            "page_warnings": [],
        }

    def _result_from(self, page_index: int, fixture: object | None) -> StructureResult:
        started = time.perf_counter()
        if self.delay > 0:
            time.sleep(self.delay)
        raw = json.dumps(self._fixture_for(page_index, fixture), ensure_ascii=False)
        try:
            page = parse_extraction_content(raw)
        except ExtractedJSONError as exc:
            raise LLMResponseError(f"FakeStructurer 夹具不符合契约：{exc}", raw_response=raw) from exc
        return StructureResult(
            page=page,
            raw_response=raw,
            latency_ms=int((time.perf_counter() - started) * 1000),
            tokens_in=0,
            tokens_out=0,
            provider="fake",
            model="fake",
            prompt_version=prompts.PROMPT_VERSION,
        )

    def structure_image(
        self,
        image_bytes: bytes,
        *,
        page_index: int,
        total_pages: int,
        known_categories: Sequence[str] = (),
    ) -> StructureResult:
        if self.error:
            raise LLMRequestError(f"FakeStructurer 模拟视觉失败：{self.error}")
        if self.vision_error:
            raise LLMRequestError(f"FakeStructurer 模拟视觉失败：{self.vision_error}")
        fixture = self.vision_fixture if self.vision_fixture is not None else self.fixture
        return self._result_from(page_index, fixture)

    def structure(
        self,
        ocr: OcrPageResult,
        *,
        page_index: int,
        total_pages: int,
        known_categories: Sequence[str] = (),
    ) -> StructureResult:
        if self.error:
            raise LLMRequestError(f"FakeStructurer 模拟失败：{self.error}")
        if self.text_error:
            raise LLMRequestError(f"FakeStructurer 模拟文本失败：{self.text_error}")
        return self._result_from(page_index, self.fixture)


def _build_structurer(effective: EffectiveLLM, settings: Settings) -> BaseLLM:
    if effective.provider == "fake":
        return FakeStructurer(settings, effective=effective)
    if not effective.configured:
        raise LLMConfigError(missing_config_message(settings))
    if effective.protocol == PROTOCOL_ANTHROPIC:
        return AnthropicProvider(settings, effective)
    return OpenAICompatProvider(settings, effective)


def get_structurer(
    settings: Settings | None = None,
    effective: EffectiveLLM | None = None,
) -> BaseLLM:
    """按有效设置构造结构化 provider；未配置时抛出可展示的中文错误。"""
    settings = settings or get_settings()
    return _build_structurer(effective or get_effective_llm(settings), settings)


def model_options(provider: str, current: str | None = None) -> list[dict[str, object]]:
    preset = LLM_PRESETS.get((provider or "").strip().lower())
    ids = list(preset.models) if preset else []
    if current and current.strip() and current.strip() not in ids:
        ids.insert(0, current.strip())
    options: list[dict[str, object]] = []
    for model_id in ids:
        vision = supports_vision(provider, model_id)
        label = f"{model_id}（视觉）" if vision else model_id
        options.append({"id": model_id, "label": label, "vision": vision})
    return options


def discover_models(
    settings: Settings | None = None,
    *,
    provider: str | None = None,
    model: str | None = None,
    base_url: str | None = None,
    api_key: str | None = None,
) -> dict[str, object]:
    """从服务商 /models 接口拉取当前模型；不支持时回退内置清单。"""
    settings = settings or get_settings()
    try:
        if provider is None or not str(provider).strip():
            effective = get_effective_llm(settings)
        else:
            preset = LLM_PRESETS.get(str(provider).strip().lower())
            probe_model = (model or "").strip()
            if not probe_model and preset and preset.models:
                probe_model = preset.models[0]
            effective = effective_from_override(
                settings,
                provider=provider,
                model=probe_model or "probe",
                base_url=base_url,
                api_key=api_key,
            )
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "models": [], "source": "preset", "message": f"读取设置失败：{exc}"}

    preset = LLM_PRESETS.get(effective.provider)
    fallback = model_options(effective.provider, effective.model)
    if effective.provider in ("fake", "zhipu") or not effective.base_url:
        message = "该服务商未提供官方模型列表接口，已显示内置模型清单" if effective.provider == "zhipu" else "已显示内置模型清单"
        return {"ok": True, "models": fallback, "source": "preset", "message": message}
    if effective.requires_key and not effective.api_key:
        return {"ok": True, "models": fallback, "source": "preset", "message": "未配置 API Key，已显示内置模型清单"}

    base = effective.base_url.rstrip("/")
    headers: dict[str, str] = {}
    if effective.provider == "anthropic":
        url = f"{base}/models" if base.endswith("/v1") else f"{base}/v1/models"
        headers["anthropic-version"] = ANTHROPIC_VERSION
        if effective.api_key:
            headers["x-api-key"] = effective.api_key
    else:
        url = f"{base}/models"
        if effective.api_key:
            headers["Authorization"] = f"Bearer {effective.api_key}"
    try:
        with httpx.Client(timeout=min(15.0, float(settings.llm_timeout_seconds))) as client:
            response = client.get(url, headers=headers)
        if response.status_code >= 400:
            return {
                "ok": False,
                "models": fallback,
                "source": "preset",
                "message": f"服务商未返回模型列表（HTTP {response.status_code}），已显示内置清单",
            }
        data = response.json()
    except (httpx.HTTPError, ValueError) as exc:
        return {
            "ok": False,
            "models": fallback,
            "source": "preset",
            "message": f"拉取模型列表失败：{exc}；已显示内置清单",
        }

    raw_items: list[Any] = []
    if isinstance(data, dict):
        for key in ("data", "models"):
            value = data.get(key)
            if isinstance(value, list):
                raw_items = value
                break
    elif isinstance(data, list):
        raw_items = data
    discovered: list[dict[str, object]] = []
    seen: set[str] = set()
    for item in raw_items:
        if isinstance(item, str):
            model_id, metadata = item.strip(), {}
        elif isinstance(item, dict):
            model_id = str(item.get("id") or item.get("name") or item.get("model") or "").strip()
            metadata = item
        else:
            continue
        if not model_id or model_id in seen:
            continue
        seen.add(model_id)
        vision = _discovered_vision(effective.provider, model_id, metadata)
        label = str(metadata.get("name") or model_id)
        if vision:
            label = f"{label}（视觉）"
        discovered.append({"id": model_id, "label": label, "vision": vision, "source": "api"})
    if not discovered:
        return {
            "ok": False,
            "models": fallback,
            "source": "preset",
            "message": "服务商返回的模型列表为空，已显示内置清单",
        }

    # 服务商 /models 可能只列当前在售型号；把内置建议里未被返回的追加到末尾，
    # 标注「（未确认）」供用户主动尝试。
    api_ids = {str(item["id"]) for item in discovered}
    suggestions = [
        {
            "id": item["id"],
            "label": f"{item['label']}（未确认）",
            "vision": item["vision"],
            "source": "preset",
        }
        for item in fallback
        if str(item["id"]) not in api_ids
    ]
    message = f"已从 {effective.label} 拉取 {len(discovered)} 个模型"
    if suggestions:
        message += f"；另附 {len(suggestions)} 个内置建议（未在服务商列表，可能已下线）"
    return {
        "ok": True,
        "models": discovered + suggestions,
        "source": "api",
        "message": message,
    }


def _discovered_vision(provider: str, model_id: str, metadata: dict[str, Any]) -> bool:
    modalities = metadata.get("input_modalities")
    if isinstance(modalities, list) and "image" in modalities:
        return True
    if metadata.get("supports_image_in") is True:
        return True
    capabilities = metadata.get("capabilities")
    if isinstance(capabilities, dict) and capabilities.get("image_input") is True:
        return True
    return supports_vision(provider, model_id)


def test_llm(
    settings: Settings | None = None,
    *,
    provider: str | None = None,
    model: str | None = None,
    base_url: str | None = None,
    api_key: str | None = None,
) -> dict[str, object]:
    """用已保存或临时表单配置发一次最小请求；任何失败都返回 {ok:false,message}。"""
    settings = settings or get_settings()
    if provider is None:
        try:
            effective = get_effective_llm(settings)
        except Exception as exc:  # noqa: BLE001
            logger.warning("读取大模型设置失败：%s", exc)
            return {"ok": False, "message": f"读取设置失败：{exc}"}
    else:
        try:
            effective = effective_from_override(
                settings,
                provider=provider,
                model=model or "",
                base_url=base_url,
                api_key=api_key,
            )
        except ValueError as exc:
            return {"ok": False, "message": str(exc)}
    if effective.provider == "fake":
        return {"ok": True, "message": "Fake 模式可用（未发起网络请求）"}
    if not effective.configured:
        return {"ok": False, "message": describe_missing(effective)}
    try:
        # 测试按钮只发一次最小请求：不重试，超时上限收紧，避免界面长时间等待
        probe_settings = settings.model_copy(
            update={
                "llm_max_retries": 0,
                "llm_timeout_seconds": min(30.0, float(settings.llm_timeout_seconds)),
            }
        )
        structurer = _build_structurer(effective, probe_settings)
        completion = structurer._call_with_retries(
            TEST_SYSTEM_PROMPT,
            TEST_USER_PROMPT,
            max_tokens=TEST_MAX_TOKENS,
        )
        preview = completion.content.strip().replace(chr(10), " ")[:60]
        return {
            "ok": True,
            "message": f"{effective.label} 连接成功（{effective.model}）：{preview}",
        }
    except LLMError as exc:
        return {"ok": False, "message": exc.message}
    except Exception as exc:  # noqa: BLE001
        logger.warning("测试大模型连接失败：%s", exc)
        return {"ok": False, "message": f"连接失败：{exc}"}
