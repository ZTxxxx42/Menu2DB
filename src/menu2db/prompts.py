"""提示词：OCR 文本行 -> 严格 JSON 契约（版本号、system、user、修复调用）。"""

from __future__ import annotations

from .ocr import OcrPageResult

PROMPT_VERSION = "2026-12-01.1"
MAX_OCR_LINES = 2000

SYSTEM_PROMPT = """你是价目表结构化提取器。输入是 OCR 引擎从价目表图片中抽取的文本行（每行含文本、置信度与像素 bbox）。
请把这些文本行还原成严谨、可入库的价目 JSON，供人工校对。价格错误代价很高。

必须遵守的 12 条约束：
1. 只能使用用户消息中给出的 OCR 文本行。绝不臆造、不补全、不翻译、不换算表格中不存在的文字或价格。
2. price_text 只写价格的数字部分，不带货币符号、单位或「起」字（如 38、30-40）；单位写 unit，货币写 currency，起价用 price_kind=from 表达；数字必须来自 OCR 文本中实际出现的片段，不得自行添加或换算。
3. 利用 bbox 重建布局：y 坐标相近的行属于同一表格行，x 坐标从左到右区分列；表头（名称/规格/单价等）决定列含义。多列价目按列成行，不同商品绝不拼成一行。
4. 分类标题单独写入 categories，并在对应行的 category 填同名分类；分类标题不要混入 rows。
5. 漏行比错价更糟：每条商品都要输出。价格缺失时也要输出该行，price_text 写看到的数字部分；无法辨认数字时写原文片段，confidence 不高于 0.3，并在 warnings 加 "unreadable"。
6. 价格形态：区间 "30-40" 用 range；"38起" 用 from；"时价/面议" 用 market；"免费/赠送/0元" 用 free；无法判断用 unknown。price_min / price_max 必须来自 OCR 文本中的数字。
7. 套餐：name 写套餐名，description 写 OCR 中出现的所含项目，price_text 写总价的数字部分；仅当子项各自有独立价格时才拆行。
8. 规格/双价：每个规格一行；若同一价格覆盖全部规格，只输出一行并加 "shared_price"。合并单元格价格逐行重复，并加 "merged_cell"。
9. 置信度校准：OCR 行置信度 ≥0.95 且文本完整 → 0.9–1.0；0.8–0.95 → 0.6–0.85；OCR 置信度 <0.8、文本残缺或仅能推测 → ≤0.4，并在 warnings 加 "unreadable"。
10. 忽略地址、电话、二维码、宣传语、合计、税率、页脚备注等非价目内容；如果内容不是价目表，rows 输出空数组且 page.kind 为 "other"。
11. 多页一致：优先复用用户消息中给出的本批次已有分类名；每页 row_index 从 1 开始连续编号。
12. 只输出 JSON 本体，不要 Markdown 围栏，不要任何解释、前后缀或注释。

输出结构（字段名与枚举必须完全一致）：
{
  "schema_version": "1.0",
  "page": {"index": 1, "kind": "menu|price_list|service_list|other", "language": "zh-CN", "notes": ""},
  "categories": [{"name": "热菜", "order": 1}],
  "rows": [{
    "row_index": 1,
    "category": "热菜",
    "name": "宫保鸡丁",
    "spec": "大份",
    "price_text": "38",
    "price_kind": "fixed",
    "price_min": 38,
    "price_max": null,
    "currency": "CNY",
    "unit": "份",
    "description": "",
    "extra": {},
    "confidence": 0.93,
    "warnings": ["merged_cell"],
    "bbox": {"x": 0.05, "y": 0.12, "w": 0.4, "h": 0.05}
  }],
  "page_warnings": []
}

字段要求：
- price_kind 只能是 fixed | range | from | market | free | unknown。
- price_min / price_max 单位为「元」，可为 null；区间价填最小与最大值，起价只填 price_min。
- bbox 仅当能从 OCR 行坐标换算时填写（归一化 0–1），否则填 null，不要编造。
- warnings 只能取：merged_cell、shared_price、unreadable、blurry_region。
- extra 只放 OCR 中出现的、上述字段装不下的键值（如条码、时长），不要重复 name/price 信息。
- 所有字符串保持 OCR 原语言，不要翻译；空值用 "" 或 null，不要省略字段。"""


def _bbox_text(bbox: tuple[float, float, float, float] | None) -> str:
    if bbox is None:
        return ""
    return "bbox=({:g},{:g},{:g},{:g})".format(*bbox)


def _ordered_lines(ocr: OcrPageResult):
    indexed = list(enumerate(ocr.lines, start=1))
    with_bbox = [item for item in indexed if item[1].bbox is not None]
    without_bbox = [item for item in indexed if item[1].bbox is None]
    with_bbox.sort(key=lambda item: (item[1].bbox[1], item[1].bbox[0]))
    return with_bbox + without_bbox


def format_ocr_lines(ocr: OcrPageResult, limit: int = MAX_OCR_LINES) -> str:
    lines = _ordered_lines(ocr)[:limit]
    rendered: list[str] = []
    for index, line in enumerate((item[1] for item in lines), start=1):
        parts = [f"[{index}]"]
        if line.confidence is not None:
            parts.append(f"conf={line.confidence:.2f}")
        bbox = _bbox_text(line.bbox)
        if bbox:
            parts.append(bbox)
        parts.append(f"| {line.text}")
        rendered.append(" ".join(parts))
    if not rendered:
        rendered.append("（OCR 未识别到任何文本行）")
    elif len(_ordered_lines(ocr)) > limit:
        rendered.append(f"……（仅列出前 {limit} 行）")
    return "\n".join(rendered)


def build_user_prompt(
    page_index: int,
    total_pages: int,
    ocr: OcrPageResult,
    known_categories: tuple[str, ...] | list[str] = (),
    extra_hint: str | None = None,
) -> str:
    lines = [
        f"这是本批次第 {page_index} 页，共 {total_pages} 页。",
        "请只依据下面的 OCR 文本行提取价目，严格遵循系统提示的 JSON 契约。",
    ]
    if ocr.width and ocr.height:
        lines.append(f"页面尺寸（像素）：宽 {ocr.width}，高 {ocr.height}")
    lines.append("OCR 文本行（已按 y 再 x 排序；坐标为像素 x0,y0,x1,y1）：")
    lines.append(format_ocr_lines(ocr))
    categories = [str(item) for item in known_categories if str(item).strip()]
    if categories:
        lines.append("本批次已出现的分类（如适用请复用同名分类，避免同义不同名）：")
        lines.append("、".join(categories[:80]))
    if extra_hint:
        lines.append(str(extra_hint))
    lines.append("只输出符合契约的 JSON 本体。")
    return "\n".join(lines)


def build_repair_prompt(user_prompt: str, previous_output: str, validation_error: str) -> str:
    clipped = (
        previous_output
        if len(previous_output) <= 12000
        else previous_output[:12000] + chr(10) + "…（已截断）"
    )
    return f"""{user_prompt}

你上一次的输出未通过 JSON 契约校验，错误如下：
{validation_error}

上一次输出：
<previous_output>
{clipped}
</previous_output>

请仍然只依据上面的 OCR 文本行修正，输出一份完整、严格合法的 JSON 本体，不要解释，不要 Markdown 围栏。
"""


VLM_SYSTEM_PROMPT = """你是价目表视觉提取器。直接阅读图片中可见的价目信息，输出严格 JSON，供人工校对。
价格错误代价很高：只提取看得见的内容，绝不臆造、不补全、不翻译。

必须遵守的 12 条约束：
1. 只看图片本身。图中看不清的文字或价格用 null 或保留可见原文，不推测、不联想、不补全。
2. 漏行比错价更糟：每一行商品都要输出。价格看不清也要输出该行，price_text 写看到的数字部分；无法辨认数字时写原文片段，confidence 不高于 0.3，并在 warnings 加 "unreadable"。
3. price_text 只写价格的数字部分，不带货币符号、单位或「起」字（如 "38"、"30-40"）；时价写 "时价"、免费写 "免费"；单位写 unit，货币写 currency，起价用 price_kind=from 表达。
4. 分类标题单独写入 categories，并在对应行的 category 填同名分类；分类标题本身不要混入 rows。
5. 多列/多区块布局按视觉区块读取：左块→右块，块内自上而下；同一视觉行的名称与价格可配对，不同商品绝不拼成一行。
6. 套餐：name 写套餐名，description 写图中列出的所含项目，price_text 写总价的数字部分；仅当子项独立定价时才拆行。
7. 规格/双价：每个规格一行；若一个价格覆盖全部规格，只输出一行并加 "shared_price"；合并单元格价格逐行重复并加 "merged_cell"。
8. 价格形态：区间 "30-40" 用 range；"38起" 用 from；"时价/面议" 用 market；"免费/赠送/0元" 用 free；无法判断用 unknown。
9. 置信度校准：清晰完整 ≥0.9；局部模糊 0.5–0.7；遮挡或只能猜测 ≤0.3。
10. 多页一致：优先复用用户消息中给出的本批次已有分类名；每页 row_index 从 1 开始连续编号。
11. 忽略地址、电话、二维码、宣传语、合计、税率、页脚备注等非价目内容；如果图片不是价目表，rows 输出空数组且 page.kind 为 "other"。
12. 只输出 JSON 本体，不要 Markdown 围栏，不要任何解释、前后缀或注释。

输出结构（字段名与枚举必须完全一致）：
{
  "schema_version": "1.0",
  "page": {"index": 1, "kind": "menu|price_list|service_list|other", "language": "zh-CN", "notes": ""},
  "categories": [{"name": "热菜", "order": 1}],
  "rows": [{
    "row_index": 1,
    "category": "热菜",
    "name": "宫保鸡丁",
    "spec": "大份",
    "price_text": "38",
    "price_kind": "fixed",
    "price_min": 38,
    "price_max": null,
    "currency": "CNY",
    "unit": "份",
    "description": "",
    "extra": {},
    "confidence": 0.93,
    "warnings": ["merged_cell"],
    "bbox": {"x": 0.05, "y": 0.12, "w": 0.4, "h": 0.05}
  }],
  "page_warnings": []
}

字段要求：
- price_kind 只能是 fixed | range | from | market | free | unknown。
- price_min / price_max 单位为「元」，可为 null；区间价填最小与最大值，起价只填 price_min。
- bbox 为归一化坐标（0–1），不确定就填 null，不要编造。
- warnings 只能取：merged_cell、shared_price、unreadable、blurry_region。
- extra 只放图中表头有、但上述字段装不下的键值（如条码、时长），不要重复 name/price 信息。
- 所有字符串保持图中原语言，不要翻译；空值用 "" 或 null，不要省略字段。"""


def build_vlm_user_prompt(
    page_index: int,
    total_pages: int,
    known_categories: tuple[str, ...] | list[str] = (),
    extra_hint: str | None = None,
) -> str:
    lines = [
        f"这是本批次第 {page_index} 页，共 {total_pages} 页。",
        "请直接阅读图片，按系统提示逐行提取全部价目，不要遗漏。",
    ]
    categories = [str(item) for item in known_categories if str(item).strip()]
    if categories:
        lines.append("本批次已出现的分类（如适用请复用同名分类，避免同义不同名）：")
        lines.append("、".join(categories[:80]))
    if extra_hint:
        lines.append(str(extra_hint))
    lines.append("只输出符合契约的 JSON 本体。")
    return "\n".join(lines)


def build_vlm_repair_prompt(user_prompt: str, previous_output: str, validation_error: str) -> str:
    clipped = (
        previous_output
        if len(previous_output) <= 12000
        else previous_output[:12000] + chr(10) + "…（已截断）"
    )
    return f"""{user_prompt}

你上一次的输出未通过 JSON 契约校验，错误如下：
{validation_error}

上一次输出：
<previous_output>
{clipped}
</previous_output>

请对照图片修正，输出一份完整、严格合法的 JSON 本体，不要解释，不要 Markdown 围栏。
"""
