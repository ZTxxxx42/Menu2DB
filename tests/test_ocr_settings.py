"""OCR 引擎设置与自定义 OpenAI 兼容 OCR 适配器测试。"""

from __future__ import annotations

import io
from pathlib import Path

import httpx
import pytest
from PIL import Image

from menu2db import ocr, ocr_settings
from menu2db.config import Settings
from menu2db.ocr_settings import EffectiveOcr

_REAL_CLIENT = httpx.Client


def _settings(tmp_path, **overrides):
    values = {
        "data_dir": tmp_path,
        "ocr_mode": "mcp",
        "llm_provider": "fake",
        "ocr_cache_home": str(tmp_path / "models"),
    }
    values.update(overrides)
    return Settings(**values)


def _install_mock(monkeypatch, handler):
    transport = httpx.MockTransport(handler)

    def factory(*args, **kwargs):
        kwargs["transport"] = transport
        return _REAL_CLIENT(*args, **kwargs)

    monkeypatch.setattr(httpx, "Client", factory)


def test_public_ocr_settings_lists_engines_without_key(tmp_path):
    settings = _settings(tmp_path)
    data = ocr_settings.public_ocr_settings(settings)
    ids = [option["id"] for option in data["options"]]
    assert ids == ["paddle_ppocr", "paddle_vl", "qwen3_vl", "deepseek_ocr", "custom_openai"]
    assert data["provider"] == "paddle_ppocr"
    assert data["api_key_set"] is False
    assert "api_key" not in data
    paddle_vl = next(option for option in data["options"] if option["id"] == "paddle_vl")
    assert paddle_vl["available"] is False
    assert "1.9GB" in paddle_vl["hint"]
    custom = next(option for option in data["options"] if option["id"] == "custom_openai")
    assert custom["requires_key"] is False


def test_custom_ocr_settings_persist_and_mask_key(tmp_path):
    settings = _settings(tmp_path)
    saved = ocr_settings.save_ocr_settings(
        provider="custom_openai",
        base_url="http://127.0.0.1:8765/v1",
        model="my-ocr",
        api_key="sk-local",
        settings=settings,
    )
    assert saved.provider == "custom_openai"
    assert saved.api_key == "sk-local"
    data = ocr_settings.public_ocr_settings(settings)
    assert data["base_url"] == "http://127.0.0.1:8765/v1"
    assert data["api_key_set"] is True
    assert "sk-local" not in str(data)

    kept = ocr_settings.save_ocr_settings(
        provider="custom_openai",
        base_url="http://127.0.0.1:8765/v1",
        model="my-ocr",
        api_key="",
        settings=settings,
    )
    assert kept.api_key == "sk-local"


def test_openai_compat_ocr_client_parses_text_lines(tmp_path, monkeypatch):
    settings = _settings(tmp_path)
    effective = EffectiveOcr(
        provider="custom_openai",
        label="自定义 OCR",
        model="my-ocr",
        base_url="http://127.0.0.1:8765/v1",
        api_key="",
        requires_key=False,
    )

    def handler(request):
        assert request.url.path == "/v1/chat/completions"
        return httpx.Response(
            200,
            json={
                "choices": [
                    {"message": {"role": "assistant", "content": "宫保鸡丁 38\n米饭 2"}},
                ]
            },
        )

    _install_mock(monkeypatch, handler)
    image_path = tmp_path / "menu.png"
    buffer = io.BytesIO()
    Image.new("RGB", (120, 80), "white").save(buffer, "PNG")
    image_path.write_bytes(buffer.getvalue())

    result = ocr.OpenAiCompatOcrClient(settings, effective).ocr_image(image_path)
    assert [line.text for line in result.lines] == ["宫保鸡丁 38", "米饭 2"]
    assert (result.width, result.height) == (120, 80)


def test_custom_ocr_endpoint_test(tmp_path, monkeypatch):
    settings = _settings(tmp_path)

    def handler(request):
        assert request.url.path == "/v1/models"
        return httpx.Response(200, json={"data": [{"id": "my-ocr"}]})

    _install_mock(monkeypatch, handler)
    result = ocr_settings.test_ocr(
        settings,
        provider="custom_openai",
        base_url="http://127.0.0.1:8765/v1",
        model="my-ocr",
    )
    assert result["ok"] is True


def test_paddle_vl_requires_cached_model(tmp_path):
    settings = _settings(tmp_path)
    result = ocr_settings.test_ocr(settings, provider="paddle_vl")
    assert result["ok"] is False
    assert "尚未下载" in str(result["message"])


def test_paddle_vl_available_when_model_cached(tmp_path):
    settings = _settings(tmp_path)
    model_dir = (
        Path(settings.ocr_cache_home) / "official_models" / ocr.PADDLE_VL_MODEL
    )
    model_dir.mkdir(parents=True)
    (model_dir / "model.safetensors").write_bytes(b"x")

    data = ocr_settings.public_ocr_settings(settings)
    paddle_vl = next(option for option in data["options"] if option["id"] == "paddle_vl")
    assert paddle_vl["available"] is True
    assert ocr_settings.test_ocr(settings, provider="paddle_vl")["ok"] is True


def test_get_ocr_provider_rejects_uncached_vl(tmp_path):
    settings = _settings(tmp_path)
    ocr_settings.save_ocr_settings(provider="paddle_vl", settings=settings)
    with pytest.raises(ocr.OcrError) as exc_info:
        ocr.get_ocr_provider(settings)
    assert exc_info.value.code == "ocr_unavailable"
    assert "模型未下载" in exc_info.value.message
