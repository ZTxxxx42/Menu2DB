"""LLM 适配层单测：预设能力、设置持久化、请求体、修复与退避。全部离网。"""

from __future__ import annotations

import io
import json

import httpx
import pytest
from PIL import Image

from menu2db import llm
from menu2db.config import Settings
from menu2db.ocr import OcrLine, OcrPageResult

_VALID_CONTENT = json.dumps(
    {
        "schema_version": "1.0",
        "page": {"index": 1, "kind": "price_list", "language": "zh-CN", "notes": ""},
        "categories": [],
        "rows": [
            {
                "row_index": 1,
                "name": "宫保鸡丁",
                "price_text": "38元",
                "price_kind": "fixed",
                "price_min": 38,
            }
        ],
        "page_warnings": [],
    },
    ensure_ascii=False,
)


def _settings(tmp_path, **overrides):
    values = {
        "data_dir": tmp_path,
        "llm_provider": "deepseek",
        "llm_model": "deepseek-flash",
        "llm_base_url": "https://api.deepseek.com",
        "llm_api_key": "sk-test",
    }
    values.update(overrides)
    return Settings(**values)


def _ocr():
    return OcrPageResult(lines=(OcrLine("宫保鸡丁 38元", confidence=0.9),), width=100, height=50)


def _png():
    buffer = io.BytesIO()
    Image.new("RGB", (10, 10), "white").save(buffer, "PNG")
    return buffer.getvalue()


_REAL_HTTPX_CLIENT = httpx.Client


def _install_mock(monkeypatch, handler):
    transport = httpx.MockTransport(handler)

    def factory(*args, **kwargs):
        kwargs["transport"] = transport
        return _REAL_HTTPX_CLIENT(*args, **kwargs)

    monkeypatch.setattr(httpx, "Client", factory)


def _openai_response(content, finish_reason="stop", usage=(10, 20)):
    return httpx.Response(
        200,
        json={
            "choices": [{"message": {"content": content}, "finish_reason": finish_reason}],
            "usage": {"prompt_tokens": usage[0], "completion_tokens": usage[1]},
        },
    )


def test_presets_include_capabilities(tmp_path):
    settings = _settings(tmp_path, llm_provider="fake")
    presets = {preset["id"]: preset for preset in llm.public_presets(settings)}
    assert set(presets) >= {
        "deepseek", "qwen", "zhipu", "moonshot", "openai", "ollama", "anthropic", "custom",
    }
    assert presets["deepseek"]["supports_text"] is True
    assert presets["deepseek"]["supports_vision"] is True
    assert "deepseek-flash" in presets["deepseek"]["vision_models"]
    assert "qwen4-max" in presets["qwen"]["vision_models"]
    assert presets["moonshot"]["supports_vision"] is True
    assert presets["ollama"]["requires_key"] is False
    # 扩充历史型号后，能力标记不应被削弱。
    assert presets["qwen"]["supports_vision"] is True
    assert presets["zhipu"]["supports_vision"] is True
    assert presets["openai"]["supports_vision"] is True
    assert presets["anthropic"]["supports_vision"] is True
    assert "qwen-vl-max" in presets["qwen"]["models"]
    assert "glm-4v-plus" in presets["zhipu"]["models"]
    assert "gpt-4o" in presets["openai"]["models"]
    assert "claude-sonnet-4-5" in presets["anthropic"]["models"]
    for preset in presets.values():
        assert "api_key" not in preset


# (provider, 新增历史型号, 仍居首位的最新型号)
HISTORY_MODELS = [
    ("deepseek", ("deepseek-chat", "deepseek-reasoner"), "deepseek-flash"),
    ("qwen", ("qwen-max", "qwen-plus", "qwen-turbo", "qwen-vl-max", "qwen-vl-plus"), "qwen4-max"),
    (
        "zhipu",
        ("glm-4-plus", "glm-4-air", "glm-4-flash", "glm-4v-plus", "glm-4v-flash"),
        "glm-5.3",
    ),
    (
        "moonshot",
        ("moonshot-v1-8k", "moonshot-v1-32k", "moonshot-v1-128k", "kimi-latest"),
        "kimi-k3.1-pro",
    ),
    (
        "openai",
        ("gpt-4o", "gpt-4o-mini", "gpt-4.1", "gpt-4.1-mini", "o3", "o4-mini"),
        "gpt-6.2-astra",
    ),
    (
        "anthropic",
        ("claude-sonnet-4-5", "claude-opus-4-1", "claude-haiku-4-5"),
        "claude-opus-5-5",
    ),
    (
        "ollama",
        ("deepseek-ocr:3b", "qwen2.5vl:3b", "llama3.2-vision:11b"),
        "qwen3-vl:8b",
    ),
]


@pytest.mark.parametrize("provider,added,latest", HISTORY_MODELS)
def test_presets_include_history_models(tmp_path, provider, added, latest):
    settings = _settings(tmp_path, llm_provider="fake")
    presets = {preset["id"]: preset for preset in llm.public_presets(settings)}
    models = presets[provider]["models"]
    # 最新型号仍在首位，历史型号追加在其后且不重复。
    assert models[0] == latest
    assert set(added) <= set(models)
    assert len(models) == len(set(models))


def test_model_options_marks_vision_and_labels():
    qwen = {option["id"]: option for option in llm.model_options("qwen", None)}
    assert qwen["qwen-vl-max"]["vision"] is True
    assert qwen["qwen-vl-max"]["label"].endswith("（视觉）")
    assert qwen["qwen-plus"]["vision"] is False
    assert qwen["qwen-plus"]["label"] == "qwen-plus"

    deepseek = {option["id"]: option for option in llm.model_options("deepseek", None)}
    assert deepseek["deepseek-chat"]["vision"] is False
    assert deepseek["deepseek-chat"]["label"] == "deepseek-chat"
    assert deepseek["deepseek-reasoner"]["vision"] is False
    assert deepseek["deepseek-reasoner"]["label"] == "deepseek-reasoner"

    ollama = {option["id"]: option for option in llm.model_options("ollama", None)}
    assert ollama["deepseek-ocr:3b"]["vision"] is True
    assert ollama["deepseek-ocr:3b"]["label"].endswith("（视觉）")


@pytest.mark.parametrize(
    "provider,model,expected",
    [
        ("fake", "fake", True),
        ("deepseek", "deepseek-flash", True),
        ("deepseek", "deepseek-v4-pro", False),
        ("qwen", "qwen4-max", True),
        ("qwen", "qwen3.8-flash", False),
        ("openai", "gpt-6-luna", True),
        ("moonshot", "kimi-k3", True),
        ("moonshot", "moonshot-v1-8k", False),
        ("custom", "my-model", True),
        ("custom", "", False),
    ],
)
def test_supports_vision_heuristic(provider, model, expected):
    assert llm.supports_vision(provider, model) is expected


def _discover_ids(result):
    return {item["id"] for item in result["models"]}


def _assert_no_unconfirmed(result):
    assert all("（未确认）" not in item["label"] for item in result["models"])


def test_discover_models_from_provider_api(tmp_path, monkeypatch):
    settings = _settings(tmp_path, llm_api_key="sk-test")

    def handler(request):
        assert str(request.url).endswith("/models")
        return httpx.Response(
            200,
            json={
                "data": [
                    {
                        "id": "deepseek-flash",
                        "name": "DeepSeek Flash",
                        "input_modalities": ["text", "image"],
                    },
                    {"id": "deepseek-v4-pro", "input_modalities": ["text"]},
                ]
            },
        )

    _install_mock(monkeypatch, handler)
    result = llm.discover_models(
        settings, provider="deepseek", model="deepseek-flash", api_key="sk-test"
    )
    assert result["ok"] is True
    assert result["source"] == "api"
    by_id = {item["id"]: item for item in result["models"]}
    # API 返回项 + 内置清单中未被返回的型号（追加到末尾并标记未确认）。
    assert {"deepseek-flash", "deepseek-v4-pro", "deepseek-chat", "deepseek-reasoner"} <= set(by_id)
    assert by_id["deepseek-flash"]["source"] == "api"
    assert by_id["deepseek-v4-pro"]["source"] == "api"
    assert "（未确认）" not in by_id["deepseek-flash"]["label"]
    assert "（未确认）" not in by_id["deepseek-v4-pro"]["label"]
    assert by_id["deepseek-chat"]["source"] == "preset"
    assert by_id["deepseek-reasoner"]["source"] == "preset"
    assert by_id["deepseek-chat"]["label"].endswith("（未确认）")
    assert by_id["deepseek-reasoner"]["label"].endswith("（未确认）")
    assert isinstance(result["message"], str) and result["message"]
    # 追加项沿用启发式视觉判断（deepseek-chat/reasoner 为纯文本）。
    vision = {item["id"]: item["vision"] for item in result["models"]}
    assert vision == {
        "deepseek-flash": True,
        "deepseek-v4-pro": False,
        "deepseek-chat": False,
        "deepseek-reasoner": False,
    }


def test_discover_models_falls_back_without_provider_api(tmp_path):
    settings = _settings(tmp_path, llm_api_key="")
    result = llm.discover_models(settings, provider="zhipu", model="glm-5.3")
    assert result["ok"] is True
    assert result["source"] == "preset"
    assert any(item["id"] == "glm-5.3" for item in result["models"])
    # 回退时展示完整内置清单，不应出现「（未确认）」标记。
    assert _discover_ids(result) == {option["id"] for option in llm.model_options("zhipu", None)}
    _assert_no_unconfirmed(result)


def test_discover_models_fallback_variants_keep_full_preset(tmp_path, monkeypatch):
    full_ids = {option["id"] for option in llm.model_options("deepseek", None)}

    # 401：服务商拒绝，回退完整内置清单。
    _install_mock(monkeypatch, lambda request: httpx.Response(401, text="unauthorized"))
    settings = _settings(tmp_path, llm_api_key="sk-test")
    result = llm.discover_models(
        settings, provider="deepseek", model="deepseek-flash", api_key="sk-test"
    )
    assert result["ok"] is False
    assert result["source"] == "preset"
    assert _discover_ids(result) == full_ids
    _assert_no_unconfirmed(result)

    # 空列表：服务商返回空，回退完整内置清单。
    _install_mock(monkeypatch, lambda request: httpx.Response(200, json={"data": []}))
    result = llm.discover_models(
        settings, provider="deepseek", model="deepseek-flash", api_key="sk-test"
    )
    assert result["ok"] is False
    assert result["source"] == "preset"
    assert _discover_ids(result) == full_ids
    _assert_no_unconfirmed(result)

    # 无 Key：不发请求，直接回退完整内置清单。
    no_key = _settings(tmp_path, llm_api_key="")
    result = llm.discover_models(no_key, provider="deepseek", model="deepseek-flash")
    assert result["ok"] is True
    assert result["source"] == "preset"
    assert _discover_ids(result) == full_ids
    _assert_no_unconfirmed(result)


def test_settings_file_persistence_and_key_retention(tmp_path):
    settings = _settings(tmp_path, llm_api_key="")
    saved = llm.save_llm_settings(provider="openai", model="gpt-5", api_key="sk-secret", settings=settings)
    assert saved.provider == "openai"
    assert saved.api_key == "sk-secret"
    assert saved.source == "file"
    assert (tmp_path / "llm_settings.json").is_file()

    saved = llm.save_llm_settings(provider="openai", model="gpt-5-mini", api_key="", settings=settings)
    assert saved.api_key == "sk-secret"
    assert saved.model == "gpt-5-mini"

    saved = llm.save_llm_settings(provider="openai", model="gpt-5-mini", api_key=None, settings=settings)
    assert saved.api_key == "sk-secret"


def test_invalid_env_ocr_model_falls_back_to_default(tmp_path):
    settings = _settings(tmp_path, ocr_model="not-a-supported-model")
    assert llm.get_ocr_model(settings) == "PP-OCRv6"


def test_llm_only_save_does_not_pin_env_ocr_model(tmp_path):
    settings = _settings(tmp_path, ocr_model="PP-OCRv6")
    llm.save_llm_settings(provider="openai", model="gpt-5", settings=settings)
    record = json.loads(llm.settings_path(settings).read_text(encoding="utf-8"))
    assert "ocr_model" not in record
    assert llm.get_ocr_model(settings) == "PP-OCRv6"


def test_llm_only_save_preserves_existing_saved_ocr_model(tmp_path):
    settings = _settings(tmp_path, ocr_model="PP-OCRv6")
    llm.save_llm_settings(
        provider="openai",
        model="gpt-5",
        ocr_model="PP-OCRv6",
        settings=settings,
    )
    llm.save_llm_settings(provider="openai", model="gpt-5-mini", settings=settings)
    record = json.loads(llm.settings_path(settings).read_text(encoding="utf-8"))
    assert record["ocr_model"] == "PP-OCRv6"
    assert llm.get_ocr_model(settings) == "PP-OCRv6"


def test_save_ocr_model_preserves_llm_settings_and_key(tmp_path):
    settings = _settings(tmp_path, llm_api_key="", ocr_model="PP-OCRv6")
    llm.save_llm_settings(
        provider="openai",
        model="gpt-5",
        api_key="sk-ocr-secret",
        settings=settings,
    )

    saved = llm.save_llm_settings(
        provider="openai",
        model="gpt-5",
        api_key="",
        ocr_model="PP-OCRv6",
        settings=settings,
    )
    record = json.loads(llm.settings_path(settings).read_text(encoding="utf-8"))
    assert saved.provider == "openai"
    assert saved.model == "gpt-5"
    assert saved.base_url == "https://api.openai.com/v1"
    assert saved.api_key == "sk-ocr-secret"
    assert record["provider"] == "openai"
    assert record["model"] == "gpt-5"
    assert record["base_url"] == "https://api.openai.com/v1"
    assert record["api_key"] == "sk-ocr-secret"
    assert record["ocr_model"] == "PP-OCRv6"


def test_public_api_never_returns_key(tmp_path):
    settings = _settings(tmp_path, llm_api_key="")
    llm.save_llm_settings(provider="openai", model="gpt-5", api_key="sk-secret", settings=settings)
    public = llm.public_current(settings)
    assert "api_key" not in public
    presets_text = json.dumps(llm.public_presets(settings), ensure_ascii=False)
    assert "sk-secret" not in presets_text
    assert "sk-secret" not in json.dumps(public, ensure_ascii=False)


def test_save_settings_validation(tmp_path):
    settings = _settings(tmp_path, llm_api_key="")
    with pytest.raises(ValueError, match="不支持的 provider"):
        llm.save_llm_settings(provider="fake", model="x", settings=settings)
    with pytest.raises(ValueError, match="不支持的 provider"):
        llm.save_llm_settings(provider="nope", model="x", settings=settings)
    with pytest.raises(ValueError, match="模型名不能为空"):
        llm.save_llm_settings(provider="openai", model="", settings=settings)
    with pytest.raises(ValueError, match="Base URL"):
        llm.save_llm_settings(provider="custom", model="x", settings=settings)


def test_missing_key_raises_config_error(tmp_path):
    settings = _settings(tmp_path, llm_api_key="")
    effective = llm.get_effective_llm(settings)
    assert effective.configured is False
    assert "API Key" in llm.missing_config_message(settings)
    with pytest.raises(llm.LLMConfigError) as exc_info:
        llm.get_structurer(settings)
    assert exc_info.value.code == "llm_not_configured"


def test_corrupt_or_invalid_settings_file_falls_back(tmp_path):
    settings = _settings(tmp_path, llm_api_key="")
    path = tmp_path / "llm_settings.json"
    path.write_text("{bad json", encoding="utf-8")
    assert llm.get_llm_settings(settings).source == "env"
    path.write_text(json.dumps({"provider": "bogus"}), encoding="utf-8")
    assert llm.get_llm_settings(settings).provider == "deepseek"


def test_openai_text_request_body(tmp_path, monkeypatch):
    captured = {}

    def handler(request):
        captured["url"] = str(request.url)
        captured["headers"] = dict(request.headers)
        captured["body"] = json.loads(request.content)
        return _openai_response(_VALID_CONTENT)

    _install_mock(monkeypatch, handler)
    settings = _settings(tmp_path)
    provider = llm.OpenAICompatProvider(settings, llm.get_effective_llm(settings))
    result = provider.structure(_ocr(), page_index=1, total_pages=1)
    assert result.page.rows[0].name == "宫保鸡丁"
    assert captured["url"] == "https://api.deepseek.com/chat/completions"
    assert captured["headers"]["authorization"] == "Bearer sk-test"
    body = captured["body"]
    assert body["model"] == "deepseek-flash"
    assert body["temperature"] == 0
    assert body["stream"] is False
    assert body["response_format"] == {"type": "json_object"}
    assert isinstance(body["messages"][1]["content"], str)
    assert "OCR 文本行" in body["messages"][1]["content"]


def test_openai_vision_request_body(tmp_path, monkeypatch):
    captured = {}

    def handler(request):
        captured["body"] = json.loads(request.content)
        return _openai_response(_VALID_CONTENT)

    _install_mock(monkeypatch, handler)
    settings = _settings(tmp_path)
    provider = llm.OpenAICompatProvider(settings, llm.get_effective_llm(settings))
    provider.structure_image(_png(), page_index=1, total_pages=1)
    content = captured["body"]["messages"][1]["content"]
    assert content[0]["type"] == "text"
    assert content[1]["type"] == "image_url"
    assert content[1]["image_url"]["url"].startswith("data:image/png;base64,")


def test_openai_json_mode_can_be_disabled(tmp_path, monkeypatch):
    captured = {}

    def handler(request):
        captured["body"] = json.loads(request.content)
        return _openai_response(_VALID_CONTENT)

    _install_mock(monkeypatch, handler)
    settings = _settings(tmp_path, llm_json_mode=False)
    provider = llm.OpenAICompatProvider(settings, llm.get_effective_llm(settings))
    provider.structure(_ocr(), page_index=1, total_pages=1)
    assert "response_format" not in captured["body"]


def test_anthropic_image_block_and_tokens(tmp_path, monkeypatch):
    captured = {}

    def handler(request):
        captured["url"] = str(request.url)
        captured["headers"] = dict(request.headers)
        captured["body"] = json.loads(request.content)
        return httpx.Response(
            200,
            json={
                "content": [{"type": "text", "text": _VALID_CONTENT}],
                "stop_reason": "end_turn",
                "usage": {"input_tokens": 3, "output_tokens": 4},
            },
        )

    _install_mock(monkeypatch, handler)
    settings = _settings(tmp_path)
    effective = llm.EffectiveLLM(
        provider="anthropic", label="Anthropic", model="claude-sonnet-5-5",
        base_url="https://api.anthropic.com", api_key="sk-ant",
        protocol="anthropic", requires_key=True, configured=True,
    )
    provider = llm.AnthropicProvider(settings, effective)
    result = provider.structure_image(_png(), page_index=1, total_pages=1)
    assert captured["url"] == "https://api.anthropic.com/v1/messages"
    assert captured["headers"]["x-api-key"] == "sk-ant"
    assert captured["headers"]["anthropic-version"] == "2023-06-01"
    blocks = captured["body"]["messages"][0]["content"]
    assert blocks[0]["type"] == "image"
    assert blocks[0]["source"]["type"] == "base64"
    assert blocks[0]["source"]["media_type"] == "image/png"
    assert blocks[1]["type"] == "text"
    assert result.tokens_in == 3
    assert result.tokens_out == 4
    assert result.page.rows[0].name == "宫保鸡丁"


def test_parse_extraction_content_fence_and_prose():
    fenced = "```json\n" + _VALID_CONTENT + "\n```"
    assert llm.parse_extraction_content(fenced).rows[0].name == "宫保鸡丁"
    prose = "这里是结果：" + _VALID_CONTENT + " 结束"
    assert llm.parse_extraction_content(prose).schema_version == "1.0"
    with pytest.raises(llm.ExtractedJSONError):
        llm.parse_extraction_content("")
    with pytest.raises(llm.ExtractedJSONError):
        llm.parse_extraction_content("完全不是 JSON")


def test_one_repair_call_when_invalid_then_valid(tmp_path, monkeypatch):
    calls = []

    def handler(request):
        calls.append(json.loads(request.content))
        if len(calls) == 1:
            return _openai_response("不是 JSON")
        return _openai_response(_VALID_CONTENT, usage=(7, 8))

    _install_mock(monkeypatch, handler)
    settings = _settings(tmp_path)
    provider = llm.OpenAICompatProvider(settings, llm.get_effective_llm(settings))
    result = provider.structure(_ocr(), page_index=1, total_pages=1)
    assert len(calls) == 2
    assert "上一次的输出" in calls[1]["messages"][1]["content"]
    assert result.tokens_in == 17
    assert result.tokens_out == 28


def test_truncated_output_raises(tmp_path, monkeypatch):
    def handler(request):
        return _openai_response("{}", finish_reason="length")

    _install_mock(monkeypatch, handler)
    settings = _settings(tmp_path)
    provider = llm.OpenAICompatProvider(settings, llm.get_effective_llm(settings))
    with pytest.raises(llm.LLMTruncatedError) as exc_info:
        provider.structure(_ocr(), page_index=1, total_pages=1)
    assert exc_info.value.code == "llm_truncated"
    assert "截断" in exc_info.value.message


def test_429_retries_then_succeeds(tmp_path, monkeypatch):
    calls = []
    delays = []

    def handler(request):
        calls.append(request)
        if len(calls) == 1:
            return httpx.Response(429, text="rate limited")
        return _openai_response(_VALID_CONTENT)

    _install_mock(monkeypatch, handler)
    monkeypatch.setattr(llm.time, "sleep", delays.append)
    settings = _settings(tmp_path, llm_max_retries=2)
    provider = llm.OpenAICompatProvider(settings, llm.get_effective_llm(settings))
    result = provider.structure(_ocr(), page_index=1, total_pages=1)
    assert result.page.rows[0].name == "宫保鸡丁"
    assert len(calls) == 2
    assert delays == [2]


def test_5xx_exhausts_retries(tmp_path, monkeypatch):
    delays = []

    def handler(request):
        return httpx.Response(500, text="boom")

    _install_mock(monkeypatch, handler)
    monkeypatch.setattr(llm.time, "sleep", delays.append)
    settings = _settings(tmp_path, llm_max_retries=1)
    provider = llm.OpenAICompatProvider(settings, llm.get_effective_llm(settings))
    with pytest.raises(llm.LLMRequestError) as exc_info:
        provider.structure(_ocr(), page_index=1, total_pages=1)
    assert "HTTP 500" in exc_info.value.message
    assert delays == [2]


def test_401_becomes_config_error(tmp_path, monkeypatch):
    def handler(request):
        return httpx.Response(401, text="unauthorized")

    _install_mock(monkeypatch, handler)
    settings = _settings(tmp_path)
    provider = llm.OpenAICompatProvider(settings, llm.get_effective_llm(settings))
    with pytest.raises(llm.LLMConfigError, match="鉴权失败"):
        provider.structure(_ocr(), page_index=1, total_pages=1)


def test_empty_choices_and_non_json_response(tmp_path, monkeypatch):
    _install_mock(monkeypatch, lambda request: httpx.Response(200, json={"choices": []}))
    settings = _settings(tmp_path)
    provider = llm.OpenAICompatProvider(settings, llm.get_effective_llm(settings))
    with pytest.raises(llm.LLMResponseError, match="choices"):
        provider.structure(_ocr(), page_index=1, total_pages=1)

    _install_mock(monkeypatch, lambda request: httpx.Response(200, text="not-json"))
    provider = llm.OpenAICompatProvider(settings, llm.get_effective_llm(settings))
    with pytest.raises(llm.LLMResponseError, match="不是 JSON 响应"):
        provider.structure(_ocr(), page_index=1, total_pages=1)


def test_fake_structurer_errors(tmp_path):
    settings = _settings(tmp_path, llm_provider="fake")
    bad = llm.FakeStructurer(settings, fixture={"not": "a contract"})
    with pytest.raises(llm.LLMResponseError, match="夹具不符合契约"):
        bad.structure(_ocr(), page_index=1, total_pages=1)
    failing = llm.FakeStructurer(settings, fixture=json.loads(_VALID_CONTENT), error="boom")
    with pytest.raises(llm.LLMRequestError, match="boom"):
        failing.structure(_ocr(), page_index=1, total_pages=1)
    vision_failing = llm.FakeStructurer(
        settings, fixture=json.loads(_VALID_CONTENT), vision_error="bad-vision"
    )
    with pytest.raises(llm.LLMRequestError, match="bad-vision"):
        vision_failing.structure_image(_png(), page_index=1, total_pages=1)


def test_test_llm_fake_ok(tmp_path):
    settings = _settings(tmp_path, llm_provider="fake")
    assert llm.test_llm(settings) == {"ok": True, "message": "Fake 模式可用（未发起网络请求）"}


def test_test_llm_json_mode_probe_contains_json_and_allows_reasoning(tmp_path, monkeypatch):
    captured = {}

    def handler(request):
        body = json.loads(request.content)
        captured["body"] = body
        prompt_text = " ".join(
            str(message.get("content", "")) for message in body["messages"]
        ).lower()
        if body.get("response_format") == {"type": "json_object"} and "json" not in prompt_text:
            return httpx.Response(
                400,
                json={"error": {"message": "Prompt must contain the word 'json'"}},
            )
        return _openai_response('{"ok": true}')

    _install_mock(monkeypatch, handler)
    result = llm.test_llm(_settings(tmp_path))
    assert result["ok"] is True, result
    assert captured["body"]["response_format"] == {"type": "json_object"}
    assert captured["body"]["max_tokens"] >= 512
