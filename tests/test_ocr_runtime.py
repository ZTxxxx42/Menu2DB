"""应用内 OCR 运行时下载测试：清单、校验、断点续传、zip slip 与 API。

全部离线：用假的 ``httpx.stream`` 提供 zip 字节流，site-packages 与清单都指向
``tmp_path``，不会触碰真实 ``.venv``。
"""

from __future__ import annotations

import hashlib
import io
import json
import sys
import threading
import time
import zipfile
from pathlib import Path

import pytest

from menu2db import ocr_runtime

RUNTIME_API = "/api/settings/ocr/runtime"
DOWNLOAD_API = "/api/settings/ocr/runtime/download"
TERMINAL = ("done", "error")


# ---------------------------------------------------------------------------
# 夹具与替身
# ---------------------------------------------------------------------------


@pytest.fixture(autouse=True)
def reset_runtime_state():
    """ocr_runtime 状态是模块级单例，用例前后都回到 idle。"""
    _reset_state()
    yield
    _wait_for(lambda state: state["status"] != "running", timeout=5.0)
    _reset_state()


def _reset_state() -> None:
    with ocr_runtime._lock:
        ocr_runtime._state.clear()
        ocr_runtime._state.update(ocr_runtime._initial_state())


@pytest.fixture
def runtime_env(tmp_path, monkeypatch):
    """隔离 site-packages 与清单路径。"""
    site = tmp_path / "site-packages"
    manifest = tmp_path / "manifest.json"
    monkeypatch.setenv("MENU2DB_SITE_PACKAGES", str(site))
    monkeypatch.setenv("MENU2DB_MANIFEST", str(manifest))
    monkeypatch.delenv("MENU2DB_INSTALL_DIR", raising=False)
    return {"root": tmp_path, "site": site, "manifest": manifest}


@pytest.fixture
def provider_reset(monkeypatch):
    """记录安装完成后是否触发了 OCR 缓存失效。"""
    from menu2db import pipeline

    calls: list[str] = []
    monkeypatch.setattr(pipeline, "reset_ocr_provider", lambda: calls.append("reset"))
    return calls


class FakeStreamResponse:
    def __init__(self, body: bytes, status_code: int):
        self._body = body
        self.status_code = status_code

    def __enter__(self):
        return self

    def __exit__(self, *exc_info):
        return False

    def iter_bytes(self, chunk_size: int = 1024):
        for index in range(0, len(self._body), chunk_size):
            yield self._body[index : index + chunk_size]

    def read(self) -> bytes:
        return self._body

    def raise_for_status(self) -> None:
        if self.status_code >= 400:
            raise RuntimeError(f"HTTP {self.status_code}")


class FakeStream:
    """替代 ``httpx.stream``：按 Range 头返回 206 剩余字节，并记录请求。"""

    def __init__(self, payload: bytes, *, supports_range: bool = True):
        self.payload = payload
        self.supports_range = supports_range
        self.requests: list[dict] = []
        self.started = threading.Event()
        self.release = threading.Event()
        self.release.set()
        self.block = False

    def __call__(self, method, url, *, headers=None, follow_redirects=True, timeout=None):
        headers = dict(headers or {})
        self.requests.append({"method": method, "url": url, "headers": headers})
        offset = 0
        if "Range" in headers and self.supports_range:
            offset = int(headers["Range"].split("=")[1].split("-")[0])
            body = self.payload[offset:]
            status = 206
        else:
            body = self.payload
            status = 200
        return FakeStreamResponse(self._maybe_block(body), status)

    def _maybe_block(self, body: bytes) -> bytes:
        if not self.block:
            return body
        self.started.set()
        if not self.release.wait(5):
            raise RuntimeError("测试未释放阻塞的下载")
        return body


@pytest.fixture
def fake_stream(monkeypatch):
    def _install(payload: bytes, *, supports_range: bool = True, block: bool = False) -> FakeStream:
        fake = FakeStream(payload, supports_range=supports_range)
        fake.block = block
        monkeypatch.setattr(ocr_runtime.httpx, "stream", fake)
        return fake

    return _install


def _wait_for(predicate, *, timeout: float = 5.0) -> dict:
    deadline = time.monotonic() + timeout
    state = ocr_runtime.download_status()
    while time.monotonic() < deadline:
        state = ocr_runtime.download_status()
        if predicate(state):
            return state
        time.sleep(0.01)
    raise AssertionError(f"等待运行时下载状态超时，最后状态：{state}")


def _wait_terminal() -> dict:
    return _wait_for(lambda state: state["status"] in TERMINAL)


def _make_zip(members: dict[str, bytes], destination: Path) -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as bundle:
        for name, data in members.items():
            bundle.writestr(zipfile.ZipInfo(name), data)
    payload = buffer.getvalue()
    destination.write_bytes(payload)
    return payload


def _write_manifest(manifest: Path, payload: bytes, *, sha256: str | None = None, size: int | None = None) -> dict:
    entry = {
        "url": "https://example.invalid/ocr-runtime.zip",
        "sha256": sha256 if sha256 is not None else hashlib.sha256(payload).hexdigest(),
        "size": len(payload) if size is None else size,
    }
    data = {"version": "test-1.0", "ocr_cpu": entry}
    manifest.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    return data


def _runtime_zip(tmp_path: Path, manifest: Path, *, members: dict[str, bytes] | None = None) -> bytes:
    payload = _make_zip(
        members or {"paddle/fake.txt": b"paddle-runtime", "paddle/__init__.py": b""},
        tmp_path / "runtime.zip",
    )
    _write_manifest(manifest, payload)
    return payload


# ---------------------------------------------------------------------------
# 路径与状态
# ---------------------------------------------------------------------------


def test_site_packages_and_manifest_path_priority(tmp_path, monkeypatch):
    monkeypatch.setenv("MENU2DB_SITE_PACKAGES", str(tmp_path / "site"))
    assert ocr_runtime.site_packages_dir() == tmp_path / "site"

    monkeypatch.delenv("MENU2DB_SITE_PACKAGES")
    assert ocr_runtime.site_packages_dir() == Path(sys.prefix) / "Lib" / "site-packages"

    install_dir = tmp_path / "install"
    monkeypatch.setenv("MENU2DB_MANIFEST", str(tmp_path / "explicit.json"))
    monkeypatch.setenv("MENU2DB_INSTALL_DIR", str(install_dir))
    assert ocr_runtime.manifest_path() == tmp_path / "explicit.json"

    monkeypatch.delenv("MENU2DB_MANIFEST")
    assert ocr_runtime.manifest_path() == install_dir / "manifest.json"

    monkeypatch.delenv("MENU2DB_INSTALL_DIR")
    assert ocr_runtime.manifest_path() == Path(ocr_runtime.__file__).resolve().parents[2] / "manifest.json"


def test_runtime_status_reports_install_and_version(runtime_env):
    site = runtime_env["site"]
    initial = ocr_runtime.runtime_status()
    assert initial["installed"] is False
    assert initial["version"] == ""
    assert initial["site_packages"] == str(site)
    assert initial["download"]["status"] == "idle"

    (site / "paddle").mkdir(parents=True)
    (site / ocr_runtime.METADATA_FILENAME).write_text(
        json.dumps({"version": "2026.1"}), encoding="utf-8"
    )

    current = ocr_runtime.runtime_status()
    assert current["installed"] is True
    assert current["version"] == "2026.1"


# ---------------------------------------------------------------------------
# 下载主流程
# ---------------------------------------------------------------------------


def test_download_success_extracts_files_and_marks_installed(runtime_env, fake_stream, provider_reset):
    payload = _runtime_zip(runtime_env["root"], runtime_env["manifest"])
    fake_stream(payload)

    snapshot = ocr_runtime.start_download("ocr_cpu")
    assert snapshot["status"] == "running"

    state = _wait_terminal()
    assert state["status"] == "done", state
    assert state["percent"] == 100
    assert state["downloaded_bytes"] == len(payload)
    assert state["version"] == "test-1.0"

    site = runtime_env["site"]
    assert (site / "paddle" / "fake.txt").read_bytes() == b"paddle-runtime"
    metadata = json.loads((site / ocr_runtime.METADATA_FILENAME).read_text(encoding="utf-8"))
    assert metadata["version"] == "test-1.0"
    assert metadata["target"] == "ocr_cpu"
    assert not (site / ocr_runtime.PART_TEMPLATE.format(target="ocr_cpu")).exists()
    assert ocr_runtime.runtime_status()["installed"] is True
    assert provider_reset == ["reset"]


def test_download_sha256_mismatch_removes_part_and_keeps_uninstalled(
    runtime_env, fake_stream
):
    payload = _runtime_zip(runtime_env["root"], runtime_env["manifest"])
    _write_manifest(runtime_env["manifest"], payload, sha256="0" * 64)
    fake_stream(payload)

    ocr_runtime.start_download("ocr_cpu")
    state = _wait_terminal()
    assert state["status"] == "error", state
    assert "SHA256" in state["message"]
    assert "校验失败" in state["message"]

    site = runtime_env["site"]
    assert not (site / ocr_runtime.PART_TEMPLATE.format(target="ocr_cpu")).exists()
    assert not (site / "paddle").exists()
    assert not (site / ocr_runtime.METADATA_FILENAME).exists()
    assert ocr_runtime.runtime_status()["installed"] is False


def test_start_download_twice_raises_while_running(runtime_env, fake_stream):
    payload = _runtime_zip(runtime_env["root"], runtime_env["manifest"])
    fake = fake_stream(payload, block=True)

    ocr_runtime.start_download("ocr_cpu")
    assert fake.started.wait(3)

    with pytest.raises(RuntimeError, match="正在下载"):
        ocr_runtime.start_download("ocr_cpu")

    fake.release.set()
    assert _wait_terminal()["status"] == "done"


def test_start_download_missing_manifest_raises_value_error(runtime_env, fake_stream):
    fake = fake_stream(b"unused")

    with pytest.raises(ValueError, match="未找到运行时清单"):
        ocr_runtime.start_download("ocr_cpu")

    assert fake.requests == []
    assert ocr_runtime.download_status()["status"] == "idle"


# ---------------------------------------------------------------------------
# 断点续传
# ---------------------------------------------------------------------------


def test_download_resumes_from_existing_part_with_range_header(runtime_env, fake_stream):
    payload = _runtime_zip(runtime_env["root"], runtime_env["manifest"])
    site = runtime_env["site"]
    site.mkdir(parents=True)
    part = site / ocr_runtime.PART_TEMPLATE.format(target="ocr_cpu")
    offset = len(payload) // 3
    part.write_bytes(payload[:offset])
    fake = fake_stream(payload)

    ocr_runtime.start_download("ocr_cpu")
    state = _wait_terminal()

    assert state["status"] == "done", state
    assert fake.requests[0]["headers"].get("Range") == f"bytes={offset}-"
    assert (site / "paddle" / "fake.txt").read_bytes() == b"paddle-runtime"
    assert not part.exists()


# ---------------------------------------------------------------------------
# Zip slip
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("member", "escaped"),
    [
        ("../evil.txt", "evil.txt"),
        ("/abs-evil.txt", None),
        ("C:/drive-evil.txt", None),
    ],
)
def test_zip_slip_is_rejected(member, escaped, runtime_env, fake_stream):
    payload = _make_zip(
        {"paddle/fake.txt": b"ok", member: b"evil"},
        runtime_env["root"] / "evil.zip",
    )
    _write_manifest(runtime_env["manifest"], payload)
    fake_stream(payload)

    ocr_runtime.start_download("ocr_cpu")
    state = _wait_terminal()

    assert state["status"] == "error", state
    assert "非法路径" in state["message"]
    # 安全成员可能已先落盘，但绝不能越过 site-packages 写出目标目录。
    if escaped is not None:
        assert not (runtime_env["root"] / escaped).exists()
    site = runtime_env["site"]
    for item in site.rglob("*") if site.exists() else ():
        assert item.resolve().is_relative_to(site.resolve())


def test_is_unsafe_member_rejects_absolute_and_parent_paths():
    for name in ("", "../evil.txt", "a/../b", "/abs.txt", "C:/x.txt", "C:\\x.txt", "\\\\srv\\share\\x"):
        assert ocr_runtime._is_unsafe_member(name) is True
    for name in ("paddle/fake.txt", "paddle/sub/模型.bin"):
        assert ocr_runtime._is_unsafe_member(name) is False


# ---------------------------------------------------------------------------
# API
# ---------------------------------------------------------------------------


def test_api_read_runtime_status_points_to_tmp(client, runtime_env):
    body = client.get(RUNTIME_API).json()
    assert body["ocr_runtime"]["site_packages"] == str(runtime_env["site"])
    assert body["ocr_runtime"]["installed"] is False

    settings_body = client.get("/api/settings/ocr").json()
    assert settings_body["ocr_runtime"]["site_packages"] == str(runtime_env["site"])
    assert settings_body["ocr_runtime"]["download"]["status"] == "idle"


def test_api_download_returns_202_and_installs(client, runtime_env, fake_stream, provider_reset):
    payload = _runtime_zip(runtime_env["root"], runtime_env["manifest"])
    fake_stream(payload)

    response = client.post(DOWNLOAD_API, json={"target": "ocr_cpu"})
    assert response.status_code == 202, response.text

    state = _wait_terminal()
    assert state["status"] == "done", state
    assert state["percent"] == 100

    body = client.get(RUNTIME_API).json()["ocr_runtime"]
    assert body["installed"] is True
    assert body["version"] == "test-1.0"
    assert body["download"]["status"] == "done"
    assert provider_reset == ["reset"]


def test_api_download_missing_manifest_returns_400(client, runtime_env, fake_stream):
    fake = fake_stream(b"unused")

    response = client.post(DOWNLOAD_API, json={})
    assert response.status_code == 400, response.text
    assert response.json()["error"]["code"] == "runtime_manifest_missing"
    assert fake.requests == []


def test_api_download_conflict_while_running_returns_409(client, runtime_env, fake_stream):
    payload = _runtime_zip(runtime_env["root"], runtime_env["manifest"])
    fake = fake_stream(payload, block=True)

    first = client.post(DOWNLOAD_API, json={"target": "ocr_cpu"})
    assert first.status_code == 202, first.text
    assert fake.started.wait(3)

    running = client.get(DOWNLOAD_API).json()["ocr_runtime"]["download"]
    assert running["status"] == "running"

    second = client.post(DOWNLOAD_API, json={"target": "ocr_cpu"})
    assert second.status_code == 409, second.text
    assert second.json()["error"]["code"] == "runtime_download_running"

    fake.release.set()
    assert _wait_terminal()["status"] == "done"
