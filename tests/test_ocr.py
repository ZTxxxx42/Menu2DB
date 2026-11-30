"""OCR 层单测：Fake provider、bbox 归一、payload 解析与 MCP 失败中文错误。"""

from __future__ import annotations

import time
from pathlib import Path

import pytest

from menu2db import ocr
from menu2db.config import Settings
from menu2db.ocr import (
    FakeOcrProvider,
    OcrError,
    PaddleOcrMcpClient,
    normalize_bbox,
    ocr_available,
    parse_ocr_payload,
    parse_ocr_texts,
)


def test_ocr_model_catalog():
    options = list(ocr.OCR_MODEL_OPTIONS)
    assert [option["id"] for option in options] == ["PP-OCRv6", "PaddleOCR-VL-1.6"]
    assert all(option["label"] and option["description"] for option in options)
    assert ocr.ocr_tool_name("PP-OCRv6") == "ocr"
    assert ocr.ocr_tool_name("PaddleOCR-VL-1.6") == "paddleocr_vl"


@pytest.mark.parametrize(
    "value,expected",
    [
        ("PP-OCRv6", "PP-OCRv6"),
        (" PaddleOCR-VL-1.6 ", "PaddleOCR-VL-1.6"),
    ],
)
def test_normalize_ocr_model_accepts_whitelist(value, expected):
    assert ocr.normalize_ocr_model(value) == expected


@pytest.mark.parametrize(
    "value",
    [
        None,
        "",
        " ",
        "PP-OCRv4",
        "PP-OCRv5",
        "PP-OCRv5-latin",
        "PaddleOCR-VL",
        "PP-StructureV3",
        42,
    ],
)
def test_normalize_ocr_model_rejects_invalid_values(value):
    with pytest.raises(ValueError):
        ocr.normalize_ocr_model(value)


def test_parse_markdown_texts_from_paddleocr_vl():
    result = ocr.parse_markdown_texts(
        [
            '## 餐后主食\n\n| 品名 | 价格 |\n| --- | --- |\n| 扬州蛋炒饭 | 15 |\n<img src="x.jpg"/><div style="text-align:center;"></div>',
            "Pages: 1",
        ]
    )
    assert [line.text for line in result.lines] == [
        "餐后主食",
        "| 品名 | 价格 |",
        "| 扬州蛋炒饭 | 15 |",
    ]
    assert result.raw["format"] == "markdown"


def test_drop_out_of_bounds_bboxes_after_rotation():
    result = ocr.OcrPageResult(
        lines=(
            ocr.OcrLine("菜名", bbox=(10, 10, 100, 40)),
            ocr.OcrLine("价格", bbox=(10, 1500, 80, 1560)),
        ),
        raw={"text_lines": [{"text": "菜名"}]},
    )
    cleaned = ocr._drop_out_of_bounds_bboxes(result, 1706, 1280)
    assert all(line.bbox is None for line in cleaned.lines)
    assert all(item["bbox"] is None for item in cleaned.raw["text_lines"])


def test_fake_provider_parses_fixture():
    provider = FakeOcrProvider(
        fixture={
            "width": 600,
            "height": 400,
            "text_lines": [
                {"text": "宫保鸡丁", "confidence": 95, "bbox": [10, 20, 160, 40]},
                {"text": "38元", "confidence": 0.8},
            ],
        }
    )
    result = provider.ocr_image(Path("whatever.png"))
    assert [line.text for line in result.lines] == ["宫保鸡丁", "38元"]
    assert result.lines[0].confidence == 0.95
    assert result.lines[0].bbox == (10.0, 20.0, 160.0, 40.0)
    assert result.width == 600
    assert "宫保鸡丁" in result.text


def test_fake_provider_sequence_fixture():
    provider = FakeOcrProvider(fixture=[{"text": "第一页"}, {"text": "第二页"}])
    assert provider.ocr_image(Path("x")).text == "第一页"
    assert provider.ocr_image(Path("x")).text == "第二页"
    assert provider.ocr_image(Path("x")).text == "第二页"


def test_fake_provider_error(monkeypatch):
    monkeypatch.setenv("FAKE_OCR_ERROR", "boom")
    provider = FakeOcrProvider()
    with pytest.raises(OcrError) as exc_info:
        provider.ocr_image(Path("x"))
    assert exc_info.value.code == "ocr_failed"
    assert "boom" in exc_info.value.message


def test_fake_provider_invalid_json_env(monkeypatch):
    monkeypatch.setenv("FAKE_OCR_FIXTURE", "{bad json")
    with pytest.raises(OcrError) as exc_info:
        FakeOcrProvider()
    assert exc_info.value.code == "ocr_unavailable"


def test_fake_provider_delay():
    provider = FakeOcrProvider(fixture={"text": "ok"}, delay=0.05)
    started = time.perf_counter()
    result = provider.ocr_image(Path("x"))
    elapsed = time.perf_counter() - started
    assert result.text == "ok"
    assert elapsed >= 0.04


@pytest.mark.parametrize(
    "value,expected",
    [
        ([[10, 20], [50, 20], [50, 40], [10, 40]], (10.0, 20.0, 50.0, 40.0)),
        ([50, 40, 10, 20], (10.0, 20.0, 50.0, 40.0)),
        ([10, 20, 50, 40], (10.0, 20.0, 50.0, 40.0)),
        ([10, 20, 30, 40, 50, 60, 70, 80], (10.0, 20.0, 70.0, 80.0)),
        ({"x0": 1, "y0": 2, "x1": 9, "y1": 8}, (1.0, 2.0, 9.0, 8.0)),
        ({"x": 1.0, "y": 2.0, "w": 3.0, "h": 4.0}, (1.0, 2.0, 4.0, 6.0)),
        ({"x": 1, "y": 2}, None),
        ([1, 2, 3], None),
        (None, None),
    ],
)
def test_normalize_bbox(value, expected):
    assert normalize_bbox(value) == expected


def test_normalize_bbox_rounding():
    assert normalize_bbox([[10.666, 20.333], [50.555, 40.111]]) == (10.67, 20.33, 50.55, 40.11)


def test_parse_ocr_payload_variants():
    result = parse_ocr_payload('{"width": 10, "text_lines": [{"text": "a", "score": 80}]}')
    assert result.lines[0].text == "a"
    assert result.lines[0].confidence == 0.8
    nested = parse_ocr_payload({"result": {"text_lines": [{"text": "b", "confidence": 0.7}]}})
    assert nested.lines[0].text == "b"
    as_list = parse_ocr_payload([{"text": "c"}, {"text_content": "d"}])
    assert [line.text for line in as_list.lines] == ["c", "d"]
    plain = parse_ocr_payload(["e", "f"])
    assert [line.text for line in plain.lines] == ["e", "f"]
    fallback = parse_ocr_payload({"text": "g\nh"})
    assert [line.text for line in fallback.lines] == ["g", "h"]


def test_parse_ocr_payload_confidence_clamped():
    result = parse_ocr_payload({"text_lines": [{"text": "a", "confidence": 150}]})
    assert result.lines[0].confidence == 1.0


def test_parse_ocr_payload_invalid():
    with pytest.raises(OcrError, match="不是合法 JSON"):
        parse_ocr_payload("not json")
    with pytest.raises(OcrError, match="顶层不是对象"):
        parse_ocr_payload(42)


def test_parse_ocr_texts():
    with pytest.raises(OcrError, match="未返回文本内容"):
        parse_ocr_texts([])
    merged = parse_ocr_texts(['{"text_lines": [{"text": "a"}]}', '{"text_lines": [{"text": "b"}]}'])
    assert [line.text for line in merged.lines] == ["a", "b"]
    fallback = parse_ocr_texts(["bad", '{"text_lines": [{"text": "c"}]}'])
    assert fallback.lines[0].text == "c"


def test_ocr_available_fake():
    settings = Settings(ocr_mode="fake")
    assert ocr_available(settings) is True


def test_real_mcp_client_failure_has_chinese_error(tmp_path):
    """OCR Python 不存在时应在离线情况下给出中文错误，而不是吞掉异常。"""
    image = tmp_path / "page.png"
    from PIL import Image

    Image.new("RGB", (10, 10), "white").save(image)
    settings = Settings(
        ocr_mode="mcp",
        ocr_python="C:/definitely-no-such-python-xyz.exe",
        ocr_timeout_seconds=10,
    )
    client = PaddleOcrMcpClient(settings)
    try:
        with pytest.raises(OcrError) as exc_info:
            client.ocr_image(image)
        assert exc_info.value.code == "ocr_unavailable"
        assert "OCR" in exc_info.value.message
    finally:
        client.close()
