"""OCR 引擎设置、自定义 OpenAI 兼容 OCR 适配器与模型一键下载测试。"""

from __future__ import annotations

import importlib
import io
import json
import os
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
        local_dir = kwargs.get("local_dir")
        if local_dir:
            target = Path(str(local_dir))
            target.mkdir(parents=True, exist_ok=True)
            (target / "model.safetensors").write_bytes(b"x")
        return str(self.target_dir or kwargs.get("local_dir") or "")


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


# ---------------------------------------------------------------------------
# 统一模型缓存展示与迁移
# ---------------------------------------------------------------------------

MOVE_API = "/api/settings/ocr/cache/move"
PPOCR_DIRS = ("PP-OCRv6_medium_det", "PP-OCRv6_medium_rec")


@pytest.fixture
def app_settings(client):
    return client.app.state.settings


def _write_file(path: Path, size: int = 1024) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"x" * size)
    return path


def _storage(client):
    return client.get("/api/settings/ocr").json()["storage"]


def _storage_model(storage, hint):
    for model in storage["models"]:
        blob = " ".join(str(model.get(key, "")) for key in ("id", "label", "path"))
        if hint in blob:
            return model
    raise AssertionError(f"storage.models 中找不到包含 {hint!r} 的条目：{storage['models']}")


def _fake_ppocr(model_dir: Path, size: int = 2048) -> None:
    _write_file(model_dir / "inference.pdmodel", size // 4)
    _write_file(model_dir / "inference.pdiparams", size)


def _fake_vl(cache_home: Path, size: int = 4096) -> Path:
    return _write_file(
        cache_home / "official_models" / "PaddleOCR-VL-1.6" / "model.safetensors", size
    )


def test_storage_reports_ppocr_present_and_vl_missing(
    client, app_settings, ascii_cache_home
):
    cache_home = ascii_cache_home / "cache"
    for name in PPOCR_DIRS:
        _fake_ppocr(cache_home / "official_models" / name)
    ocr_settings.save_cache_home(str(cache_home), settings=app_settings)

    storage = _storage(client)
    assert storage["cache_home"] == str(cache_home)

    ppocr = _storage_model(storage, "PP-OCRv6")
    assert ppocr["present"] is True
    assert ppocr["bytes"] > 0
    items = {item["name"]: item for item in ppocr["items"]}
    assert set(PPOCR_DIRS) <= set(items)
    for name in PPOCR_DIRS:
        assert items[name]["path"].endswith(name)
        assert items[name]["present"] is True
        assert items[name]["bytes"] > 0

    vl = _storage_model(storage, "PaddleOCR-VL")
    assert vl["present"] is False


def test_storage_reports_vl_present_after_model_downloaded(
    client, app_settings, ascii_cache_home
):
    cache_home = ascii_cache_home / "cache"
    _fake_vl(cache_home)
    ocr_settings.save_cache_home(str(cache_home), settings=app_settings)

    vl = _storage_model(_storage(client), "PaddleOCR-VL")
    assert vl["present"] is True
    assert vl["bytes"] > 0


def test_move_cache_home_moves_files_and_updates_settings(
    client, app_settings, data_dir, ascii_cache_home
):
    source = ascii_cache_home / "source"
    target = ascii_cache_home / "target"
    target.mkdir()
    original = _write_file(
        source / "official_models" / "PP-OCRv6_medium_det" / "inference.pdiparams", 4096
    )
    ocr_settings.save_cache_home(str(source), settings=app_settings)

    response = client.post(MOVE_API, json={"cache_home": str(target), "migrate": True})
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["migrated"]["bytes"] == 4096
    moved_items = body["migrated"]["items"]
    names = [item["name"] if isinstance(item, dict) else str(item) for item in moved_items]
    assert names == ["PP-OCRv6_medium_det"]
    assert body["storage"]["cache_home"] == str(target)

    moved = target / "official_models" / "PP-OCRv6_medium_det" / "inference.pdiparams"
    assert moved.is_file()
    assert moved.read_bytes() == b"x" * 4096
    assert not original.exists()

    assert _storage(client)["cache_home"] == str(target)
    record = json.loads((data_dir / "ocr_settings.json").read_text(encoding="utf-8"))
    assert record["cache_home"] == str(target)


def test_move_cache_home_rejects_existing_target_entry(
    client, app_settings, data_dir, ascii_cache_home
):
    source = ascii_cache_home / "source"
    target = ascii_cache_home / "target"
    source_file = _write_file(
        source / "official_models" / "PP-OCRv6_medium_det" / "inference.pdiparams", 1024
    )
    target_file = _write_file(
        target / "official_models" / "PP-OCRv6_medium_det" / "inference.pdiparams", 2048
    )
    ocr_settings.save_cache_home(str(source), settings=app_settings)

    response = client.post(MOVE_API, json={"cache_home": str(target), "migrate": True})
    assert response.status_code == 409, response.text
    assert response.json()["error"]["code"] == "cache_target_not_empty"
    # 源与目标均保持原样。
    assert source_file.read_bytes() == b"x" * 1024
    assert target_file.read_bytes() == b"x" * 2048
    assert _storage(client)["cache_home"] == str(source)
    record = json.loads((data_dir / "ocr_settings.json").read_text(encoding="utf-8"))
    assert record["cache_home"] == str(source)


@pytest.mark.parametrize("kind", ["relative", "chinese", "file"])
def test_move_cache_home_rejects_invalid_target(
    kind, client, app_settings, ascii_cache_home
):
    source = ascii_cache_home / "source"
    source_file = _write_file(
        source / "official_models" / "PP-OCRv6_medium_det" / "inference.pdiparams", 512
    )
    ocr_settings.save_cache_home(str(source), settings=app_settings)

    if kind == "relative":
        target = "relative/target"
    elif kind == "chinese":
        target = str(ascii_cache_home / "中文目标")
    else:
        target = str(_write_file(ascii_cache_home / "not-a-dir", 16))

    response = client.post(MOVE_API, json={"cache_home": target, "migrate": True})
    assert response.status_code == 400, response.text
    assert response.json()["error"]["code"] == "invalid_cache_home"
    assert source_file.is_file()
    assert _storage(client)["cache_home"] == str(source)


def test_move_cache_home_without_migrate_only_saves_directory(
    client, app_settings, data_dir, ascii_cache_home
):
    source = ascii_cache_home / "source"
    target = ascii_cache_home / "target"
    target.mkdir()
    original = _write_file(
        source / "official_models" / "PP-OCRv6_medium_det" / "inference.pdiparams", 1024
    )
    ocr_settings.save_cache_home(str(source), settings=app_settings)

    response = client.post(MOVE_API, json={"cache_home": str(target), "migrate": False})
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["migrated"]["bytes"] == 0
    assert not body["migrated"]["items"]
    # 文件未移动，仅保存了新目录。
    assert original.is_file()
    assert not (
        target / "official_models" / "PP-OCRv6_medium_det" / "inference.pdiparams"
    ).exists()
    assert _storage(client)["cache_home"] == str(target)
    record = json.loads((data_dir / "ocr_settings.json").read_text(encoding="utf-8"))
    assert record["cache_home"] == str(target)


def test_move_cache_home_conflicts_while_job_running(
    client, app_settings, ascii_cache_home, monkeypatch
):
    from menu2db import pipeline

    source = ascii_cache_home / "source"
    source_file = _write_file(
        source / "official_models" / "PP-OCRv6_medium_det" / "inference.pdiparams", 128
    )
    ocr_settings.save_cache_home(str(source), settings=app_settings)
    monkeypatch.setattr(pipeline, "has_active_jobs", lambda: True)

    target = ascii_cache_home / "target"
    target.mkdir()
    response = client.post(MOVE_API, json={"cache_home": str(target), "migrate": True})
    assert response.status_code == 409, response.text
    assert response.json()["error"]["code"] == "ocr_job_running"
    assert source_file.is_file()
    assert _storage(client)["cache_home"] == str(source)


def test_move_cache_home_conflicts_while_download_running(
    client, app_settings, ascii_cache_home, fake_download, reset_download
):
    module = _download_module()
    source = ascii_cache_home / "source"
    source_file = _write_file(
        source / "official_models" / "PP-OCRv6_medium_det" / "inference.pdiparams", 256
    )
    ocr_settings.save_cache_home(str(source), settings=app_settings)

    download_home = ascii_cache_home / "downloads"
    fake_download.mode = "block"
    fake_download.target_dir = _target_dir(download_home)
    started = client.post(
        DOWNLOAD_API, json={"model": DOWNLOAD_MODEL, "cache_home": str(download_home)}
    )
    assert started.status_code == 202, started.text
    assert fake_download.started.wait(3)

    target = ascii_cache_home / "target"
    target.mkdir()
    response = client.post(MOVE_API, json={"cache_home": str(target), "migrate": True})
    assert response.status_code == 409, response.text
    assert response.json()["error"]["code"] == "ocr_download_running"
    assert source_file.is_file()

    fake_download.release.set()
    _wait_for(module, lambda state: state.get("status") == "done")


# ---------------------------------------------------------------------------
# PP-OCRv6 预下载与打开模型文件夹
# ---------------------------------------------------------------------------

PPOCR_REPOS = (
    "PP-OCRv6_medium_det",
    "PP-OCRv6_medium_rec",
    "PP-DocLayoutV3",
    "PP-LCNet_x1_0_doc_ori",
    "PP-LCNet_x1_0_textline_ori",
    "UVDoc",
)
OPEN_API = "/api/settings/ocr/models/open"


def _call_repo(call) -> str:
    args, kwargs = call
    if args:
        return str(args[0])
    return str(kwargs.get("repo_id") or kwargs.get("model_id") or "")


def _call_local_dir(call) -> Path | None:
    args, kwargs = call
    if kwargs.get("local_dir"):
        return Path(str(kwargs["local_dir"]))
    if len(args) > 1:
        return Path(str(args[1]))
    return None


def test_api_download_ppocr_fetches_all_repos(
    client, ascii_cache_home, fake_download, reset_download
):
    module = _download_module()
    cache_home = ascii_cache_home / "cache"
    response = client.post(
        DOWNLOAD_API, json={"model": "PP-OCRv6", "cache_home": str(cache_home)}
    )
    assert response.status_code == 202, response.text

    done = _wait_for(module, lambda state: state.get("status") == "done")
    assert done["percent"] == 100
    repos = [_call_repo(call).split("/")[-1] for call in fake_download.calls]
    assert repos == list(PPOCR_REPOS)
    for call, name in zip(fake_download.calls, PPOCR_REPOS):
        assert _call_local_dir(call) == cache_home / "official_models" / name


def test_api_download_ppocr_skips_existing_repo(
    client, ascii_cache_home, fake_download, reset_download
):
    module = _download_module()
    cache_home = ascii_cache_home / "cache"
    existing = cache_home / "official_models" / "PP-OCRv6_medium_det"
    existing_file = _write_file(existing / "inference.pdiparams", 512)

    response = client.post(
        DOWNLOAD_API, json={"model": "PP-OCRv6", "cache_home": str(cache_home)}
    )
    assert response.status_code == 202, response.text
    _wait_for(module, lambda state: state.get("status") == "done")

    skipped = "PP-OCRv6_medium_det"
    repos = [_call_repo(call).split("/")[-1] for call in fake_download.calls]
    assert repos == [name for name in PPOCR_REPOS if name != skipped]
    assert existing_file.is_file()


@pytest.fixture
def opened_paths(monkeypatch):
    calls: list[str] = []

    def fake_startfile(path):
        calls.append(str(path))

    monkeypatch.setattr(os, "startfile", fake_startfile, raising=False)
    from menu2db import api as api_module

    if hasattr(api_module, "startfile"):
        monkeypatch.setattr(api_module, "startfile", fake_startfile)
    return calls


def test_open_model_folder_ppocr(client, app_settings, ascii_cache_home, opened_paths):
    cache_home = ascii_cache_home / "cache"
    for name in PPOCR_DIRS:
        _fake_ppocr(cache_home / "official_models" / name)
    ocr_settings.save_cache_home(str(cache_home), settings=app_settings)
    path = _storage_model(_storage(client), "PP-OCRv6")["path"]

    response = client.post(OPEN_API, json={"model_id": "paddle_ppocr"})
    assert response.status_code == 200, response.text
    assert response.json()["path"] == path
    assert opened_paths == [path]


def test_open_model_folder_vl(client, app_settings, ascii_cache_home, opened_paths):
    cache_home = ascii_cache_home / "cache"
    _fake_vl(cache_home)
    ocr_settings.save_cache_home(str(cache_home), settings=app_settings)
    path = _storage_model(_storage(client), "PaddleOCR-VL")["path"]

    response = client.post(OPEN_API, json={"model_id": "paddle_vl"})
    assert response.status_code == 200, response.text
    assert response.json()["path"] == path
    assert opened_paths == [path]


@pytest.mark.parametrize("model_id", ["paddle_ppocr", "paddle_vl"])
def test_open_model_folder_missing_path(
    model_id, client, app_settings, ascii_cache_home, opened_paths
):
    cache_home = ascii_cache_home / "empty"
    cache_home.mkdir()
    ocr_settings.save_cache_home(str(cache_home), settings=app_settings)

    response = client.post(OPEN_API, json={"model_id": model_id})
    assert response.status_code == 400, response.text
    assert response.json()["error"]["code"] == "model_path_missing"
    assert opened_paths == []


def test_open_model_folder_unknown_id(client, opened_paths):
    response = client.post(OPEN_API, json={"model_id": "unknown_model"})
    assert response.status_code == 400, response.text
    assert response.json()["error"]["code"] == "model_not_found"
    assert opened_paths == []


# ---------------------------------------------------------------------------
# OCR 运行设备（auto / cpu / gpu）
# ---------------------------------------------------------------------------


def _device_available(devices, name):
    if isinstance(devices, dict):
        entry = devices.get(name)
        if isinstance(entry, dict):
            return bool(entry.get("available"))
        if entry is not None:
            return bool(entry)
        raise AssertionError(f"devices 中没有 {name!r}：{devices}")
    for item in devices:
        if name in {item.get("id"), item.get("name")}:
            return bool(item.get("available"))
    raise AssertionError(f"devices 中没有 {name!r}：{devices}")


def test_save_ocr_settings_persists_device(tmp_path):
    settings = _settings(tmp_path)
    ocr_settings.save_ocr_settings(
        provider="custom_openai",
        base_url="http://127.0.0.1:8765/v1",
        model="my-ocr",
        api_key="sk-local",
        settings=settings,
    )
    ocr_settings.save_ocr_settings(
        provider="custom_openai",
        base_url="http://127.0.0.1:8765/v1",
        model="my-ocr",
        device="gpu",
        settings=settings,
    )
    assert ocr_settings.get_effective_ocr(settings).device == "gpu"
    record = json.loads((tmp_path / "ocr_settings.json").read_text(encoding="utf-8"))
    assert record["device"] == "gpu"
    # 其他字段保留。
    assert record["provider"] == "custom_openai"
    assert record["model"] == "my-ocr"
    assert record["api_key"] == "sk-local"


def test_effective_device_falls_back_on_cpu_runtime(tmp_path):
    settings = _settings(tmp_path)
    ocr_settings.save_ocr_settings(provider="paddle_ppocr", device="gpu", settings=settings)

    cpu_settings = settings.model_copy(update={"menu2db_runtime": "cpu"})
    assert ocr_settings.get_effective_ocr(cpu_settings).device == "cpu"
    # 保存的文件值保持不变，回退只影响有效配置。
    record = json.loads((tmp_path / "ocr_settings.json").read_text(encoding="utf-8"))
    assert record["device"] == "gpu"

    gpu_settings = settings.model_copy(update={"menu2db_runtime": "gpu"})
    assert ocr_settings.get_effective_ocr(gpu_settings).device == "gpu"


def test_public_ocr_settings_runtime_and_devices(client, app_settings):
    data = client.get("/api/settings/ocr").json()
    assert data["runtime"] == "unknown"
    assert _device_available(data["devices"], "gpu") is False

    gpu_settings = app_settings.model_copy(update={"menu2db_runtime": "gpu"})
    client.app.state.settings = gpu_settings
    try:
        data = client.get("/api/settings/ocr").json()
    finally:
        client.app.state.settings = app_settings
    assert data["runtime"] == "gpu"
    assert _device_available(data["devices"], "gpu") is True


def test_put_ocr_device_reports_restart_required(client):
    response = client.put("/api/settings/ocr", json={"device": "gpu"})
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["restart_required"] is True
    assert body["restart_message"]

    response = client.put("/api/settings/ocr", json={"device": "cpu"})
    assert response.status_code == 200, response.text
    assert response.json().get("restart_required") is False


@pytest.mark.parametrize("device", ["tpu", "GPU"])
def test_put_ocr_device_rejects_invalid(client, device):
    response = client.put("/api/settings/ocr", json={"device": device})
    assert response.status_code in (400, 422), response.text
