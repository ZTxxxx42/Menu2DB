"""API 全链路测试（离网 inline）：上传、识别、校对、确认、导出与错误结构。"""

from __future__ import annotations

import csv
import io
import json

import pytest
from fastapi.testclient import TestClient
from openpyxl import load_workbook

from menu2db import llm, ocr, pipeline
from menu2db.api import create_app
from menu2db.config import Settings
from menu2db.db import SessionLocal
from menu2db.exporters import BASE_COLUMNS
from menu2db.models import Page


def _item_by_name(items, name):
    return next(item for item in items if item["name"] == name)


def _warning_codes(item):
    return [warning["code"] for warning in item["warnings"]]


def test_full_ocr_llm_flow(client, make_batch, standard_extraction, ocr_fixture, data_dir):
    batch_id, page_id = make_batch(text_fixture=standard_extraction, ocr_fixture=ocr_fixture)
    assert (data_dir / "batches" / str(batch_id)).exists()

    detail = client.get(f"/api/batches/{batch_id}").json()
    assert detail["batch"]["status"] == "ready"
    assert detail["pages"][0]["status"] == "ok"
    assert detail["summary"] == {"rows": 4, "errors": 1, "warnings": 0, "low_confidence": 0}
    assert {category["name"] for category in detail["categories"]} == {"热菜", "主食"}

    page = client.get(f"/api/pages/{page_id}").json()
    items = page["items"]
    assert len(items) == 4
    gongbao = _item_by_name(items, "宫保鸡丁")
    assert gongbao["price_min_cents"] == 3800
    assert gongbao["unit"] == "份"
    assert gongbao["category_name"] == "热菜"
    assert "category_merged" in _warning_codes(gongbao)
    shiling = _item_by_name(items, "时令菜")
    assert "price_unparsed" in _warning_codes(shiling)
    assert page["raw_json"]["schema_version"] == "1.0"
    assert len(page["raw_json"]["rows"]) == 4

    # 未确认批次不可导出
    response = client.get(f"/api/batches/{batch_id}/export", params={"format": "csv"})
    assert response.status_code == 409
    assert response.json()["error"]["code"] == "batch_not_confirmed"

    # PATCH 改价（规则重算）
    response = client.patch(f"/api/draft-items/{gongbao['id']}", json={"price_text": "¥42/份"})
    assert response.status_code == 200
    assert response.json()["item"]["price_min_cents"] == 4200
    assert response.json()["item"]["edited"] is True
    assert response.json()["summary"]["errors"] == 1

    # 手动补行（模型漏行）
    response = client.post(
        f"/api/batches/{batch_id}/draft-items",
        json={
            "page_id": page_id,
            "category_name": "甜点",
            "name": "芒果布丁",
            "price_text": "18元",
            "extra": {"辣度": "中辣"},
        },
    )
    assert response.status_code == 201
    assert response.json()["item"]["order"] == 5
    assert response.json()["item"]["price_min_cents"] == 1800
    assert response.json()["item"]["category_name"] == "甜品"

    # confirm：未勾选 → 拦截；勾选但有 error → 拦截并定位问题行
    response = client.post(f"/api/batches/{batch_id}/confirm", json={"reviewed_all": False})
    assert response.status_code == 409
    assert response.json()["error"]["details"]["reason"] == "not_reviewed"

    response = client.post(f"/api/batches/{batch_id}/confirm", json={"reviewed_all": True})
    assert response.status_code == 409
    error = response.json()["error"]
    assert error["code"] == "confirm_blocked"
    problem = error["details"]["problem_rows"][0]
    assert problem["id"] == shiling["id"]
    assert problem["codes"] == ["price_unparsed"]

    # 修复价格后确认入库
    response = client.patch(f"/api/draft-items/{shiling['id']}", json={"price_text": "38元"})
    assert response.status_code == 200
    assert response.json()["summary"]["errors"] == 0

    response = client.post(f"/api/batches/{batch_id}/confirm", json={"reviewed_all": True})
    assert response.status_code == 201
    assert response.json()["items_created"] == 5
    assert response.json()["batch"]["status"] == "confirmed"
    assert response.json()["batch"]["confirmed_at"] is not None

    # 确认后草稿只读、不可重识别
    assert client.patch(f"/api/draft-items/{gongbao['id']}", json={"name": "x"}).status_code == 409
    assert client.post(f"/api/batches/{batch_id}/recognize").status_code == 409
    assert (
        client.post(
            f"/api/batches/{batch_id}/draft-items",
            json={"name": "补一条", "price_text": "10元"},
        ).status_code
        == 409
    )

    # CSV 导出（utf-8-sig、列顺序、extra 拍平）
    response = client.get(f"/api/batches/{batch_id}/export", params={"format": "csv"})
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/csv")
    assert response.content.startswith(b"\xef\xbb\xbf")
    reader = csv.reader(io.StringIO(response.content.decode("utf-8-sig")))
    rows = list(reader)
    assert rows[0] == BASE_COLUMNS + ["extra.辣度"]
    assert len(rows) == 6
    by_name = {row[1]: row for row in rows[1:]}
    assert by_name["宫保鸡丁"][4] == "42.00"
    assert by_name["宫保鸡丁"][12] == "1"
    assert by_name["芒果布丁"][-1] == "中辣"
    assert by_name["时令菜"][4] == "38.00"

    # JSON 导出结构
    response = client.get(f"/api/batches/{batch_id}/export", params={"format": "json"})
    assert response.status_code == 200
    exported = response.json()
    assert exported["batch"]["id"] == batch_id
    assert len(exported["items"]) == 5
    exported_gongbao = next(item for item in exported["items"] if item["name"] == "宫保鸡丁")
    assert exported_gongbao["price_min_cents"] == 4200
    assert exported_gongbao["price_min_yuan"] == "42.00"

    # XLSX 导出用 openpyxl 读回
    response = client.get(f"/api/batches/{batch_id}/export", params={"format": "xlsx"})
    assert response.status_code == 200
    workbook = load_workbook(io.BytesIO(response.content))
    sheet = workbook.active
    assert sheet.title == "价目表"
    header = [cell.value for cell in sheet[1]]
    assert header == BASE_COLUMNS + ["extra.辣度"]
    data = list(sheet.iter_rows(min_row=2, values_only=True))
    assert len(data) == 5
    xlsx_row = next(row for row in data if row[1] == "宫保鸡丁")
    assert float(xlsx_row[4]) == 42.0
    assert xlsx_row[12] == 1

    # 删除批次并清理磁盘
    assert client.delete(f"/api/batches/{batch_id}").status_code == 204
    assert client.get(f"/api/batches/{batch_id}").status_code == 404
    assert not (data_dir / "batches" / str(batch_id)).exists()


def test_upload_multiple_files_and_list(client, upload, make_png):
    png = make_png()
    response = upload(
        title=None,
        files=[
            ("files", ("菜单一.png", png, "image/png")),
            ("files", ("菜单二.png", png, "image/png")),
        ],
    )
    assert response.status_code == 201
    body = response.json()
    assert body["batch"]["page_count"] == 2
    assert body["batch"]["source_kind"] == "images"
    assert body["batch"]["title"] == "菜单一"
    assert [page["idx"] for page in body["pages"]] == [1, 2]

    # files[] 别名同样可用
    response = upload(field="files[]")
    assert response.status_code == 201

    listing = client.get("/api/batches").json()
    assert listing["total"] == 2
    assert all("row_count" in batch and "warning_count" in batch for batch in listing["batches"])
    draft_only = client.get("/api/batches", params={"status": "draft"}).json()
    assert draft_only["total"] == 2


def test_vlm_mode_no_raw_ocr_and_restructure_conflict(
    client, make_batch, vlm_extraction, ocr_fixture, db_session
):
    batch_id, page_id = make_batch(mode="vlm", vision_fixture=vlm_extraction, ocr_fixture=ocr_fixture)
    detail = client.get(f"/api/batches/{batch_id}").json()
    assert detail["batch"]["extract_mode"] == "vlm"
    assert detail["pages"][0]["status"] == "ok"

    with db_session as session:
        page = session.get(Page, page_id)
        assert page.raw_ocr is None
        assert page.raw_secondary is None

    page_detail = client.get(f"/api/pages/{page_id}").json()
    assert len(page_detail["items"]) == 2
    response = client.post(f"/api/pages/{page_id}/restructure")
    assert response.status_code == 409
    assert response.json()["error"]["code"] == "no_ocr_data"


def test_dual_consistent_no_conflict(client, make_batch, clean_extraction, ocr_fixture):
    _batch_id, page_id = make_batch(
        mode="dual",
        text_fixture=clean_extraction,
        vision_fixture=clean_extraction,
        ocr_fixture=ocr_fixture,
    )
    page = client.get(f"/api/pages/{page_id}").json()
    assert page["page"]["status"] == "ok"
    assert page["raw_json"]["page_warnings"] == []
    items = page["items"]
    assert all("dual_read_conflict" not in _warning_codes(item) for item in items)
    assert all("dual_read_single" not in _warning_codes(item) for item in items)
    assert _item_by_name(items, "宫保鸡丁")["confidence"] == 0.93


def test_dual_conflict_warning_contains_both_prices(
    client, make_batch, clean_extraction, dual_conflict_extraction, ocr_fixture
):
    _batch_id, page_id = make_batch(
        mode="dual",
        text_fixture=clean_extraction,
        vision_fixture=dual_conflict_extraction,
        ocr_fixture=ocr_fixture,
    )
    items = client.get(f"/api/pages/{page_id}").json()["items"]
    gongbao = _item_by_name(items, "宫保鸡丁")
    codes = _warning_codes(gongbao)
    assert "dual_read_conflict" in codes
    assert "low_confidence" in codes
    assert gongbao["price_min_cents"] == 3800
    assert gongbao["confidence"] == 0.54
    messages = [warning["message"] for warning in gongbao["warnings"]]
    conflict_message = next(message for message in messages if "双读价格不一致" in message)
    assert "¥38/份" in conflict_message
    assert "¥42/份" in conflict_message


def test_dual_single_row_warnings(
    client, make_batch, clean_extraction, dual_partial_extraction, dual_extra_row_extraction, ocr_fixture
):
    # 视觉路缺一行：文本路独有的行标 dual_read_single
    _batch_id, page_id = make_batch(
        mode="dual",
        text_fixture=clean_extraction,
        vision_fixture=dual_partial_extraction,
        ocr_fixture=ocr_fixture,
    )
    items = client.get(f"/api/pages/{page_id}").json()["items"]
    assert "dual_read_single" in _warning_codes(_item_by_name(items, "水煮鱼"))

    # 视觉路多一行：视觉路独有的行也标 dual_read_single
    _batch_id, page_id = make_batch(
        mode="dual",
        text_fixture=clean_extraction,
        vision_fixture=dual_extra_row_extraction,
        ocr_fixture=ocr_fixture,
    )
    items = client.get(f"/api/pages/{page_id}").json()["items"]
    paihuang = _item_by_name(items, "拍黄瓜")
    assert "dual_read_single" in _warning_codes(paihuang)
    messages = [warning["message"] for warning in paihuang["warnings"]]
    assert any("仅视觉模型" in message for message in messages)


def test_dual_vision_route_failure_degrades(client, make_batch, clean_extraction, ocr_fixture, monkeypatch):
    monkeypatch.setenv("FAKE_LLM_VISION_ERROR", "视觉失败")
    _batch_id, page_id = make_batch(
        mode="dual",
        text_fixture=clean_extraction,
        ocr_fixture=ocr_fixture,
    )
    page = client.get(f"/api/pages/{page_id}").json()
    assert page["page"]["status"] == "ok"
    assert "dual_read_single" in page["raw_json"]["page_warnings"]
    assert len(page["items"]) == 2


def test_dual_ocr_route_failure_degrades(client, make_batch, vlm_extraction, monkeypatch):
    monkeypatch.setenv("FAKE_OCR_ERROR", "OCR 失败")
    _batch_id, page_id = make_batch(
        mode="dual",
        vision_fixture=vlm_extraction,
    )
    with SessionLocal() as session:
        page = session.get(Page, page_id)
        assert page.raw_ocr is None
    page_detail = client.get(f"/api/pages/{page_id}").json()
    assert page_detail["page"]["status"] == "ok"
    assert "dual_read_single" in page_detail["raw_json"]["page_warnings"]
    assert len(page_detail["items"]) == 2


def test_recognize_mode_override_persisted_and_invalid_mode(
    client, make_batch, standard_extraction, vlm_extraction, ocr_fixture, db_session
):
    batch_id, page_id = make_batch(
        text_fixture=standard_extraction,
        vision_fixture=vlm_extraction,
        ocr_fixture=ocr_fixture,
        recognize=False,
    )
    response = client.post(f"/api/batches/{batch_id}/recognize", json={"mode": "vlm"})
    assert response.status_code == 202
    assert response.json()["job"]["status"] == "done"
    detail = client.get(f"/api/batches/{batch_id}").json()
    assert detail["batch"]["extract_mode"] == "vlm"
    assert detail["pages"][0]["extract_mode"] == "vlm"
    with db_session as session:
        assert session.get(Page, page_id).raw_ocr is None

    response = client.post(f"/api/batches/{batch_id}/recognize", json={"mode": "bogus"})
    assert response.status_code == 400
    assert response.json()["error"]["code"] == "invalid_extract_mode"

    # 再次覆盖回 ocr_llm，模式持久化
    response = client.post(f"/api/batches/{batch_id}/recognize", json={"mode": "ocr_llm"})
    assert response.status_code == 202
    assert client.get(f"/api/batches/{batch_id}").json()["batch"]["extract_mode"] == "ocr_llm"

    response = client.post(
        "/api/batches",
        files=[("files", ("menu.png", b"\x89PNG\r\n\x1a\n" + b"0" * 16, "image/png"))],
        data={"extract_mode": "bogus"},
    )
    assert response.status_code == 400
    assert response.json()["error"]["code"] == "invalid_extract_mode"


def test_page_recognize_blocks_edited_rows_until_force(client, make_batch, standard_extraction, ocr_fixture):
    _batch_id, page_id = make_batch(text_fixture=standard_extraction, ocr_fixture=ocr_fixture)
    gongbao = _item_by_name(client.get(f"/api/pages/{page_id}").json()["items"], "宫保鸡丁")
    client.patch(f"/api/draft-items/{gongbao['id']}", json={"price_text": "¥42/份"})

    response = client.post(f"/api/pages/{page_id}/recognize")
    assert response.status_code == 409
    assert response.json()["error"]["code"] == "edited_rows_present"

    response = client.post(f"/api/pages/{page_id}/recognize", json={"force": True})
    assert response.status_code == 202
    items = client.get(f"/api/pages/{page_id}").json()["items"]
    assert _item_by_name(items, "宫保鸡丁")["price_min_cents"] == 3800
    assert _item_by_name(items, "宫保鸡丁")["edited"] is False


def test_config_and_settings_endpoints(client):
    config = client.get("/api/config").json()
    assert [mode["id"] for mode in config["extraction"]["modes"]] == ["ocr_llm", "vlm", "dual"]
    assert config["extraction"]["default"] == "ocr_llm"
    assert config["llm"]["current"]["supports_text"] is True
    assert config["llm"]["current"]["supports_vision"] is True
    for preset in config["llm"]["presets"]:
        assert "supports_text" in preset
        assert "supports_vision" in preset
        assert "api_key" not in preset

    response = client.post("/api/settings/llm/test")
    assert response.status_code == 200
    assert response.json()["ok"] is True
    assert "Fake" in response.json()["message"]

    response = client.put(
        "/api/settings/llm",
        json={"provider": "openai", "model": "gpt-5", "api_key": "sk-secret-e2e"},
    )
    assert response.status_code == 200
    assert response.json()["llm"]["current"]["provider"] == "openai"
    assert response.json()["llm"]["current"]["configured"] is True
    assert "sk-secret-e2e" not in response.text
    assert "sk-secret-e2e" not in client.get("/api/config").text

    # 空 api_key 保留旧值
    response = client.put(
        "/api/settings/llm", json={"provider": "openai", "model": "gpt-5-mini", "api_key": ""}
    )
    assert response.status_code == 200
    assert response.json()["llm"]["current"]["configured"] is True
    assert "sk-secret-e2e" not in response.text

    response = client.put("/api/settings/llm", json={"provider": "nope", "model": "x"})
    assert response.status_code == 400
    assert response.json()["error"]["code"] == "invalid_llm_settings"

    response = client.put("/api/settings/llm", json={"provider": "openai", "model": ""})
    assert response.status_code == 422
    assert response.json()["error"]["code"] == "validation_error"


def test_config_exposes_ocr_model_catalog(client):
    response = client.get("/api/config")
    assert response.status_code == 200
    config = response.json()["ocr"]
    assert [option["id"] for option in config["models"]] == [
        "PP-OCRv6",
        "PP-OCRv5",
        "PP-OCRv5-latin",
    ]
    assert config["model"] in {option["id"] for option in config["models"]}
    assert all(option["label"] and option["description"] for option in config["models"])
    latin = next(option for option in config["models"] if option["id"] == "PP-OCRv5-latin")
    assert "不适合中文" in latin["description"]


def test_legacy_settings_without_ocr_model_falls_back_to_env(tmp_path):
    settings = Settings(
        data_dir=tmp_path,
        ocr_mode="fake",
        ocr_model="PP-OCRv5-latin",
        llm_provider="fake",
    )
    llm.settings_path(settings).write_text(
        json.dumps(
            {
                "provider": "openai",
                "model": "gpt-5",
                "base_url": "https://api.openai.com/v1",
                "api_key": "sk-legacy-secret",
            }
        ),
        encoding="utf-8",
    )
    with TestClient(create_app(settings)) as legacy_client:
        response = legacy_client.get("/api/config")
    assert response.status_code == 200
    assert response.json()["ocr"]["model"] == "PP-OCRv5-latin"
    assert "sk-legacy-secret" not in response.text


@pytest.mark.parametrize("ocr_model", ["", "PP-OCRv4", "PaddleOCR-VL"])
def test_update_ocr_model_rejects_invalid_values(client, data_dir, ocr_model):
    before = client.get("/api/config").json()["ocr"]
    response = client.put(
        "/api/settings/llm",
        json={"provider": "openai", "model": "gpt-5", "ocr_model": ocr_model},
    )
    assert response.status_code == 400
    assert response.json()["error"]["code"] == "invalid_ocr_model"
    assert client.get("/api/config").json()["ocr"] == before
    assert not (data_dir / "llm_settings.json").exists()


def test_update_ocr_model_too_long_is_schema_error(client):
    response = client.put(
        "/api/settings/llm",
        json={"provider": "openai", "model": "gpt-5", "ocr_model": "P" * 41},
    )
    assert response.status_code == 422
    assert response.json()["error"]["code"] == "validation_error"


def test_update_ocr_model_conflict_only_when_active_job_changes_value(client):
    current = client.get("/api/config").json()["ocr"]["model"]
    changed = next(model for model in ("PP-OCRv6", "PP-OCRv5") if model != current)
    pipeline.registry.start(999999, [1])

    same = client.put(
        "/api/settings/llm",
        json={"provider": "openai", "model": "gpt-5", "ocr_model": current},
    )
    assert same.status_code == 200

    response = client.put(
        "/api/settings/llm",
        json={"provider": "openai", "model": "gpt-5", "ocr_model": changed},
    )
    assert response.status_code == 409
    assert response.json()["error"]["code"] == "ocr_switch_running"
    assert client.get("/api/config").json()["ocr"]["model"] == current


def test_update_ocr_model_closes_old_provider_and_recreates_lazily(client, monkeypatch):
    class FakeProvider:
        def __init__(self, settings):
            self.model = settings.ocr_model
            self.close_calls = 0

        def close(self):
            self.close_calls += 1

    created = []

    def factory(settings):
        provider = FakeProvider(settings)
        created.append(provider)
        return provider

    monkeypatch.setattr(ocr, "get_ocr_provider", factory)
    current = client.get("/api/config").json()["ocr"]["model"]
    changed = next(model for model in ("PP-OCRv6", "PP-OCRv5") if model != current)
    old_provider = FakeProvider(client.app.state.settings)
    monkeypatch.setattr(pipeline, "_ocr_provider", old_provider)

    same = client.put(
        "/api/settings/llm",
        json={"provider": "openai", "model": "gpt-5", "ocr_model": current},
    )
    assert same.status_code == 200
    assert pipeline._ocr_provider is old_provider
    assert old_provider.close_calls == 0
    assert created == []

    response = client.put(
        "/api/settings/llm",
        json={"provider": "openai", "model": "gpt-5", "ocr_model": changed},
    )
    assert response.status_code == 200
    assert old_provider.close_calls == 1
    assert pipeline._ocr_provider is None
    assert created == []

    new_provider = pipeline._get_ocr_provider(client.app.state.settings)
    assert new_provider is not old_provider
    assert new_provider.model == changed
    assert created == [new_provider]
    assert client.get("/api/config").json()["ocr"]["model"] == changed


def test_health_errors_and_image_etag(client, make_batch, standard_extraction, ocr_fixture):
    health = client.get("/api/health").json()
    assert health == {"status": "ok", "db": "ok"}

    batch_id, page_id = make_batch(text_fixture=standard_extraction, ocr_fixture=ocr_fixture)

    # 未知资源 404 与统一错误结构
    for path, code in [
        ("/api/batches/99999", "batch_not_found"),
        ("/api/pages/99999", "page_not_found"),
        ("/api/batches/99999/export", "batch_not_found"),
    ]:
        response = client.get(path)
        assert response.status_code == 404
        assert response.json()["error"]["code"] == code
        assert set(response.json()["error"]) == {"code", "message", "details"}
    response = client.patch("/api/draft-items/99999", json={"name": "x"})
    assert response.status_code == 404
    assert response.json()["error"]["code"] == "draft_item_not_found"
    response = client.post("/api/batches/99999/recognize")
    assert response.status_code == 404

    response = client.get("/api/batches", params={"status": "bogus"})
    assert response.status_code == 400
    assert response.json()["error"]["code"] == "invalid_status"

    # 422 请求体验证结构
    item_id = client.get(f"/api/pages/{page_id}").json()["items"][0]["id"]
    response = client.patch(f"/api/draft-items/{item_id}", json={"price_min_cents": -1})
    assert response.status_code == 422
    assert response.json()["error"]["code"] == "validation_error"
    assert response.json()["error"]["details"]["errors"]

    # 图片 ETag / 304
    response = client.get(f"/api/pages/{page_id}/image")
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("image/jpeg")
    etag = response.headers["etag"]
    assert etag.startswith('"') and etag.endswith('"')
    cached = client.get(f"/api/pages/{page_id}/image", headers={"If-None-Match": etag})
    assert cached.status_code == 304
    assert cached.content == b""

    response = client.get(f"/api/pages/{page_id}/image", params={"variant": "original"})
    assert response.status_code == 200
    assert response.headers["content-type"] == "image/png"

    # 页面路由 200（不依赖模板内容）
    root = client.get("/")
    assert root.status_code == 200
    assert root.headers["content-type"].startswith("text/html")
    review = client.get(f"/batches/{batch_id}")
    assert review.status_code == 200
    assert review.headers["content-type"].startswith("text/html")
    assert client.get("/batches/99999").status_code == 404


def test_numeric_patch_and_delete_draft(client, make_batch, standard_extraction, ocr_fixture):
    batch_id, page_id = make_batch(text_fixture=standard_extraction, ocr_fixture=ocr_fixture)
    items = client.get(f"/api/pages/{page_id}").json()["items"]
    target = _item_by_name(items, "米饭")

    response = client.patch(
        f"/api/draft-items/{target['id']}",
        json={"price_kind": "fixed", "price_min_cents": 5000, "price_max_cents": 5000},
    )
    assert response.status_code == 200
    assert response.json()["item"]["price_min_cents"] == 5000
    assert response.json()["summary"]["errors"] == 1

    assert client.delete(f"/api/draft-items/{target['id']}").status_code == 204
    remaining = client.get(f"/api/pages/{page_id}").json()["items"]
    assert len(remaining) == 3

    # 补一条无法解析价格的行，删除后可确认
    added = client.post(
        f"/api/batches/{batch_id}/draft-items",
        json={"category_name": "热菜", "name": "问题行", "price_text": "38/48"},
    )
    assert added.status_code == 201
    assert any(
        warning["code"] == "price_unparsed" for warning in added.json()["item"]["warnings"]
    )
    assert client.delete(f"/api/draft-items/{added.json()['item']['id']}").status_code == 204
    summary = client.get(f"/api/batches/{batch_id}").json()["summary"]
    assert summary["rows"] == 3
    assert summary["errors"] == 1


def test_price_kind_patch_reconciles_amounts(client, make_batch, make_doc, make_row, ocr_fixture):
    doc = make_doc(
        [
            make_row(
                1, "宫保鸡丁", category="热菜", price_text="¥38/份", price_kind="fixed",
                price_min=38, confidence=0.9, unit="份",
            ),
            make_row(
                2, "水煮鱼", category="热菜", price_text="48元", price_kind="fixed",
                price_min=48, confidence=0.9,
            ),
            make_row(
                3, "米饭", category="主食", price_text="2元", price_kind="fixed",
                price_min=2, confidence=0.9,
            ),
        ],
        categories=[{"name": "热菜", "order": 1}, {"name": "主食", "order": 2}],
    )
    batch_id, page_id = make_batch(text_fixture=doc, ocr_fixture=ocr_fixture)
    items = client.get(f"/api/pages/{page_id}").json()["items"]
    gongbao = _item_by_name(items, "宫保鸡丁")
    shuizhu = _item_by_name(items, "水煮鱼")
    mifan = _item_by_name(items, "米饭")

    # 仅改 price_kind=free：金额清算为 0/0
    response = client.patch(f"/api/draft-items/{gongbao['id']}", json={"price_kind": "free"})
    assert response.status_code == 200
    assert response.json()["item"]["price_kind"] == "free"
    assert response.json()["item"]["price_min_cents"] == 0
    assert response.json()["item"]["price_max_cents"] == 0

    # 仅改 price_kind=market：min/max 置空
    response = client.patch(f"/api/draft-items/{shuizhu['id']}", json={"price_kind": "market"})
    assert response.status_code == 200
    assert response.json()["item"]["price_kind"] == "market"
    assert response.json()["item"]["price_min_cents"] is None
    assert response.json()["item"]["price_max_cents"] is None

    # 从 free 切回 fixed：max 清空，min 保留 0（实现语义）
    client.patch(f"/api/draft-items/{mifan['id']}", json={"price_kind": "free"})
    response = client.patch(f"/api/draft-items/{mifan['id']}", json={"price_kind": "fixed"})
    assert response.status_code == 200
    assert response.json()["item"]["price_kind"] == "fixed"
    assert response.json()["item"]["price_min_cents"] == 0
    assert response.json()["item"]["price_max_cents"] is None

    confirm = client.post(f"/api/batches/{batch_id}/confirm", json={"reviewed_all": True})
    assert confirm.status_code == 201
    assert confirm.json()["items_created"] == 3

    # CSV：free 行价格列 0.00/免费，不能残留 38.00；market 行空价格/时价
    exported = client.get(f"/api/batches/{batch_id}/export", params={"format": "csv"})
    rows = list(csv.reader(io.StringIO(exported.content.decode("utf-8-sig"))))
    by_name = {row[1]: row for row in rows[1:]}
    assert by_name["宫保鸡丁"][4] == "0.00"
    assert by_name["宫保鸡丁"][7] == "免费"
    assert by_name["宫保鸡丁"][4] != "38.00"
    assert by_name["水煮鱼"][4] == ""
    assert by_name["水煮鱼"][7] == "时价"
    assert by_name["米饭"][4] == "0.00"
    assert by_name["米饭"][7] == "固定价"

    # XLSX 读回同样断言
    xlsx = client.get(f"/api/batches/{batch_id}/export", params={"format": "xlsx"})
    workbook = load_workbook(io.BytesIO(xlsx.content))
    data = list(workbook.active.iter_rows(min_row=2, values_only=True))
    xlsx_by_name = {row[1]: row for row in data}
    assert float(xlsx_by_name["宫保鸡丁"][4]) == 0.0
    assert xlsx_by_name["宫保鸡丁"][7] == "免费"
    assert xlsx_by_name["水煮鱼"][4] is None
    assert xlsx_by_name["水煮鱼"][7] == "时价"


def test_origin_guard_blocks_cross_origin_uploads(client, make_png):
    png = make_png()
    files = [("files", ("menu.png", png, "image/png"))]
    response = client.post(
        "/api/batches",
        files=files,
        data={"title": "跨源"},
        headers={"Origin": "http://evil.example"},
    )
    assert response.status_code == 403
    assert response.json()["error"]["code"] == "origin_forbidden"

    for origin in ("http://127.0.0.1:8000", "http://localhost:8000"):
        response = client.post(
            "/api/batches",
            files=files,
            data={"title": "同源"},
            headers={"Origin": origin},
        )
        assert response.status_code == 201, response.text

    response = client.post("/api/batches", files=files, data={"title": "无 Origin"})
    assert response.status_code == 201
    assert client.get("/api/batches").json()["total"] == 3


def test_batch_restructure_skips_pages_without_raw_ocr(
    client, upload, make_png, db_session, monkeypatch, clean_extraction
):
    png = make_png()
    response = upload(
        title="双页批次",
        files=[
            ("files", ("p1.png", png, "image/png")),
            ("files", ("p2.png", png, "image/png")),
        ],
    )
    assert response.status_code == 201
    batch_id = response.json()["batch"]["id"]
    page1, page2 = [page["id"] for page in response.json()["pages"]]

    # 仅第 1 页有 raw_ocr，第 2 页应被整批 restructure 跳过
    with db_session as session:
        page = session.get(Page, page1)
        page.raw_ocr = json.dumps(
            {"width": 600, "height": 400, "text_lines": [{"text": "宫保鸡丁 38元"}]},
            ensure_ascii=False,
        )
        session.commit()

    monkeypatch.setenv("FAKE_LLM_FIXTURE", json.dumps(clean_extraction, ensure_ascii=False))
    response = client.post(f"/api/batches/{batch_id}/restructure")
    assert response.status_code == 202
    job = response.json()["job"]
    assert job["status"] == "done"
    assert job["skipped_page_ids"] == [page2]
    assert job["total"] == 1

    with db_session as session:
        assert session.get(Page, page1).status == "ok"
        assert session.get(Page, page2).status == "pending"


def test_batch_restructure_all_pages_without_raw_ocr_409(client, upload, make_png):
    png = make_png()
    response = upload(
        files=[
            ("files", ("p1.png", png, "image/png")),
            ("files", ("p2.png", png, "image/png")),
        ],
    )
    batch_id = response.json()["batch"]["id"]
    response = client.post(f"/api/batches/{batch_id}/restructure")
    assert response.status_code == 409
    assert response.json()["error"]["code"] == "no_ocr_data"
