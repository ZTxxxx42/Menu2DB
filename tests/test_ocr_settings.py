"""OCR 引擎设置、自定义 OpenAI 兼容 OCR 适配器与模型一键下载测试。"""

from __future__ import annotations

import importlib
import io
import json
import re
import shutil
import sys
import tempfile
import threading
import time
import types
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


# ---------------------------------------------------------------------------
# OCR 模型一键下载：不联网、不真实下载（替换 modelscope.snapshot_download）
# ---------------------------------------------------------------------------

DOWNLOAD_API = "/api/settings/ocr/download"
DOWNLOAD_MODEL = "PaddleOCR-VL-1.6"


def _download_module():
    return importlib.import_module("menu2db.ocr_download")


def _wait_for(module, predicate, *, timeout=5.0):
    deadline = time.monotonic() + timeout
    state = module.download_status()
    while time.monotonic() < deadline:
        state = module.download_status()
        if predicate(state):
            return state
        time.sleep(0.01)
    raise AssertionError(f"等待下载状态超时，最后状态：{state}")


def _wait_calls(fake, *, timeout=5.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if fake.calls:
            return
        time.sleep(0.01)
    raise AssertionError("下载函数未被调用")


def _has_cjk(text):
    return bool(re.search(r"[\u4e00-\u9fff]", str(text)))


def _recorded_paths(fake):
    paths = set()
    for args, kwargs in fake.calls:
        for value in (*args, *kwargs.values()):
            if isinstance(value, (str, Path)):
                paths.add(Path(str(value)))
    return paths


def _ascii_temp_root():
    for candidate in (Path("C:/Temp"), Path(tempfile.gettempdir())):
        if candidate.is_dir() and str(candidate).isascii():
            return candidate
    pytest.skip("没有可用的 ASCII 临时目录")


@pytest.fixture
def ascii_cache_home():
    root = Path(tempfile.mkdtemp(prefix="menu2db-ocr-", dir=str(_ascii_temp_root())))
    yield root
    shutil.rmtree(root, ignore_errors=True)


class FakeSnapshotDownload:
    """modelscope.snapshot_download 替身：可阻塞、可抛错、可写假权重。"""

    def __init__(self):
        self.calls = []
        self.mode = "ok"  # ok | block | error
        self.started = threading.Event()
        self.release = threading.Event()
        self.release.set()
        self.target_dir = None

    def __call__(self, *args, **kwargs):
        self.calls.append((args, kwargs))
        if self.mode == "error":
            raise RuntimeError("模拟下载失败")
        if self.mode == "block":
            self.release.clear()
            self.started.set()
            if not self.release.wait(5):
                raise RuntimeError("测试未释放阻塞的下载")
        if self.target_dir is not None:
            self.target_dir.mkdir(parents=True, exist_ok=True)
            (self.target_dir / "model.safetensors").write_bytes(b"x")
        return str(self.target_dir or "")


@pytest.fixture
def fake_download(monkeypatch):
    module = _download_module()
    fake = FakeSnapshotDownload()
    monkeypatch.setattr(module, "snapshot_download", fake, raising=False)
    if "modelscope" in sys.modules:
        monkeypatch.setattr(sys.modules["modelscope"], "snapshot_download", fake, raising=False)
    else:
        package = types.ModuleType("modelscope")
        package.snapshot_download = fake
        monkeypatch.setitem(sys.modules, "modelscope", package)
    return fake


@pytest.fixture
def reset_download():
    module = _download_module()

    def _reset():
        helper = getattr(module, "reset_download", None)
        if callable(helper):
            helper()
            return
        # 兜底：后端未提供 reset 时恢复模块级初始状态。
        state = getattr(module, "_state", None)
        initial = getattr(module, "_initial_state", None)
        if isinstance(state, dict) and callable(initial):
            with module._lock:
                state.clear()
                state.update(initial())

    _reset()
    yield
    _reset()


def _target_dir(cache_home: Path) -> Path:
    return Path(cache_home) / "official_models" / DOWNLOAD_MODEL


def test_start_download_runs_to_done(ascii_cache_home, fake_download, reset_download):
    module = _download_module()
    cache_home = ascii_cache_home / "models"
    target = _target_dir(cache_home)
    fake_download.mode = "block"
    fake_download.target_dir = target
    settings = _settings(ascii_cache_home, ocr_cache_home=str(cache_home))

    module.start_download(
        model=DOWNLOAD_MODEL, cache_home=str(cache_home), settings=settings
    )
    assert fake_download.started.wait(3)
    assert module.download_status()["status"] == "running"

    fake_download.release.set()
    done = _wait_for(module, lambda state: state.get("status") == "done")
    assert done["percent"] == 100
    assert done["finished_at"]
    paths = _recorded_paths(fake_download)
    assert target in paths or target.parent in paths


def test_start_download_rejects_unknown_model(ascii_cache_home, fake_download, reset_download):
    module = _download_module()
    cache_home = ascii_cache_home / "models"
    settings = _settings(ascii_cache_home, ocr_cache_home=str(cache_home))
    with pytest.raises(ValueError):
        module.start_download(model="evil-model", cache_home=str(cache_home), settings=settings)
    assert fake_download.calls == []


@pytest.mark.parametrize("kind", ["relative", "chinese", "file"])
def test_start_download_rejects_invalid_cache_home(
    kind, ascii_cache_home, fake_download, reset_download
):
    module = _download_module()
    if kind == "relative":
        cache_home = "relative/models"
    elif kind == "chinese":
        cache_home = str(ascii_cache_home / "中文目录")
    else:
        existing = ascii_cache_home / "cache.txt"
        existing.write_text("x", encoding="utf-8")
        cache_home = str(existing)
    settings = _settings(ascii_cache_home)
    with pytest.raises(ValueError):
        module.start_download(
            model=DOWNLOAD_MODEL, cache_home=cache_home, settings=settings
        )
    assert fake_download.calls == []


def test_existing_model_skips_download(ascii_cache_home, fake_download, reset_download):
    module = _download_module()
    cache_home = ascii_cache_home / "models"
    target = _target_dir(cache_home)
    target.mkdir(parents=True)
    (target / "model.safetensors").write_bytes(b"x")
    settings = _settings(ascii_cache_home, ocr_cache_home=str(cache_home))

    module.start_download(
        model=DOWNLOAD_MODEL, cache_home=str(cache_home), settings=settings
    )
    done = _wait_for(module, lambda state: state.get("status") == "done")
    assert done["percent"] == 100
    assert fake_download.calls == []


def test_download_failure_sets_error_message(ascii_cache_home, fake_download, reset_download):
    module = _download_module()
    cache_home = ascii_cache_home / "models"
    fake_download.mode = "error"
    settings = _settings(ascii_cache_home, ocr_cache_home=str(cache_home))

    module.start_download(
        model=DOWNLOAD_MODEL, cache_home=str(cache_home), settings=settings
    )
    _wait_calls(fake_download)
    state = _wait_for(module, lambda value: value.get("status") == "error")
    assert _has_cjk(state["message"])


def test_api_download_conflict_while_running(
    client, ascii_cache_home, fake_download, reset_download
):
    module = _download_module()
    cache_home = ascii_cache_home / "models"
    fake_download.mode = "block"
    fake_download.target_dir = _target_dir(cache_home)
    payload = {"model": DOWNLOAD_MODEL, "cache_home": str(cache_home)}

    first = client.post(DOWNLOAD_API, json=payload)
    assert first.status_code == 202, first.text
    assert fake_download.started.wait(3)

    running = client.get(DOWNLOAD_API)
    assert running.status_code == 200
    assert running.json()["download"]["status"] == "running"

    second = client.post(DOWNLOAD_API, json=payload)
    assert second.status_code == 409

    fake_download.release.set()
    done = _wait_for(module, lambda state: state.get("status") == "done")
    assert done["percent"] == 100


@pytest.mark.parametrize("kind", ["model", "relative", "chinese", "file"])
def test_api_download_rejects_invalid_input(
    kind, client, ascii_cache_home, fake_download, reset_download
):
    if kind == "model":
        payload = {"model": "evil-model", "cache_home": str(ascii_cache_home / "models")}
    elif kind == "relative":
        payload = {"model": DOWNLOAD_MODEL, "cache_home": "relative/models"}
    elif kind == "chinese":
        payload = {"model": DOWNLOAD_MODEL, "cache_home": str(ascii_cache_home / "中文目录")}
    else:
        existing = ascii_cache_home / "cache.txt"
        existing.write_text("x", encoding="utf-8")
        payload = {"model": DOWNLOAD_MODEL, "cache_home": str(existing)}

    response = client.post(DOWNLOAD_API, json=payload)
    assert response.status_code == 400, response.text
    assert fake_download.calls == []


def test_api_download_persists_custom_cache_home(
    client, data_dir, ascii_cache_home, fake_download, reset_download
):
    module = _download_module()
    cache_home = ascii_cache_home / "models"
    fake_download.target_dir = _target_dir(cache_home)
    payload = {"model": DOWNLOAD_MODEL, "cache_home": str(cache_home)}

    response = client.post(DOWNLOAD_API, json=payload)
    assert response.status_code == 202, response.text
    _wait_for(module, lambda state: state.get("status") == "done")

    record = json.loads((data_dir / "ocr_settings.json").read_text(encoding="utf-8"))
    assert record["cache_home"] == str(cache_home)
    public = client.get("/api/settings/ocr").json()
    assert public["cache_home"] == str(cache_home)
