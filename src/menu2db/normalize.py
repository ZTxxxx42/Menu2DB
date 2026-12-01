"""确定性规则层：文本/分类/单位归一、价格解析、行对账、批次校验。

纯函数实现，不依赖数据库与网络，便于表驱动单测。
金额一律使用 Decimal 转换后以「分」为整数保存，绝不使用 float 运算。
"""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation
from typing import Any

from .schemas import (
    WARNING_LEVELS,
    WARNING_MESSAGES,
    ExtractionRow,
    PriceKind,
    WarningCode,
    to_decimal,
    yuan_to_cents,
)

# ---------------------------------------------------------------------------
# 文本归一
# ---------------------------------------------------------------------------

_INVISIBLE_RE = re.compile(r"[\u200b\u200c\u200d\u2060\ufeff]")
_WS_RE = re.compile(r"\s+")


def normalize_text(value: Any) -> str:
    """NFKC（全角转半角/兼容字符归一）+ 去不可见字符 + 压缩空白。"""
    if value is None:
        return ""
    text = unicodedata.normalize("NFKC", str(value))
    text = text.replace("\u2212", "-")
    text = _INVISIBLE_RE.sub("", text)
    text = _WS_RE.sub(" ", text)
    return text.strip()


def make_warning(code: str, message: str | None = None) -> RowWarning:
    return RowWarning(
        code=code,
        level=WARNING_LEVELS.get(code, "warn"),
        message=message or WARNING_MESSAGES.get(code, code),
    )


@dataclass
class RowWarning:
    code: str
    level: str
    message: str

    def as_dict(self) -> dict[str, str]:
        return {"code": self.code, "level": self.level, "message": self.message}


def _add_warning(warnings: list[RowWarning], code: str, message: str | None = None) -> None:
    code = str(code)
    if any(warning.code == code for warning in warnings):
        return
    warnings.append(make_warning(code, message))


# ---------------------------------------------------------------------------
# 中文数字
# ---------------------------------------------------------------------------

_CN_DIGITS = {
    "零": 0,
    "〇": 0,
    "一": 1,
    "二": 2,
    "两": 2,
    "三": 3,
    "四": 4,
    "五": 5,
    "六": 6,
    "七": 7,
    "八": 8,
    "九": 9,
}
_CN_UNITS = {"十": 10, "百": 100, "千": 1000}
_CN_ALLOWED = set(_CN_DIGITS) | set(_CN_UNITS) | {"万", "点"}


def _parse_standard_cn(text: str) -> int | None:
    total = 0
    section = 0
    number = 0
    seen = False
    for char in text:
        if char in _CN_DIGITS:
            number = _CN_DIGITS[char]
            seen = True
        elif char in _CN_UNITS:
            unit = _CN_UNITS[char]
            if number == 0:
                number = 1
            section += number * unit
            number = 0
            seen = True
        elif char == "万":
            section += number
            if section == 0:
                return None
            total += section * 10000
            section = 0
            number = 0
            seen = True
        else:
            return None
    if not seen:
        return None
    return total + section + number


def parse_chinese_number(text: str) -> tuple[Decimal, bool] | None:
    """解析中文数字，返回 (值, 是否口语简写)。如 三十八 -> 38，一百二 -> 120。"""
    value = normalize_text(text).replace(" ", "")
    for word in ("人民币", "元", "块", "钱", "整", "正", "圆"):
        value = value.replace(word, "")
    if not value or any(char not in _CN_ALLOWED for char in value):
        return None

    if "点" in value:
        integer_part, _, decimal_part = value.partition("点")
        if not decimal_part or any(char not in _CN_DIGITS for char in decimal_part):
            return None
        base = _parse_standard_cn(integer_part)
        if base is None:
            return None
        fraction = Decimal(0)
        for index, char in enumerate(decimal_part, start=1):
            fraction += Decimal(_CN_DIGITS[char]) / (Decimal(10) ** index)
        return (Decimal(base) + fraction), False

    colloquial = False
    match = re.fullmatch(r"(.+?)([百千万])([一二两三四五六七八九])", value)
    if match and "零" not in match.group(1) + match.group(2):
        prefix, unit_char, digit_char = match.groups()
        base = _parse_standard_cn(prefix + unit_char)
        if base is not None:
            unit_value = 10000 if unit_char == "万" else _CN_UNITS[unit_char]
            result = Decimal(base + _CN_DIGITS[digit_char] * (unit_value // 10))
            return result, True
        colloquial = False

    base = _parse_standard_cn(value)
    if base is None:
        return None
    return Decimal(base), colloquial


# ---------------------------------------------------------------------------
# 分类归一
# ---------------------------------------------------------------------------

_ENUM_PREFIX_RE = re.compile(
    r"^[（(【\[]?\s*(?:第\s*)?(?:[一二三四五六七八九十百]+|\d+)\s*(?:[章节部分])?"
    r"(?:[)）】\]]\s*|[、.．,，:：\-—·]\s*|\s+)"
)
_DECOR = (
    " \t\r\n\u3000【】[]()（）{}<>《》「」『』\"'“”‘’"
    ".,，。、;；:：!！?？~～-_—–|/*#·•◆◇■□●○★☆+＋"
)

_CATEGORY_SYNONYMS = {
    "热炒": "热菜",
    "炒菜": "热菜",
    "冷菜": "凉菜",
    "面食": "主食",
    "饭类": "主食",
    "面": "主食",
    "饭": "主食",
    "饮品": "饮料",
    "酒水": "饮料",
    "甜点": "甜品",
    "组合": "套餐",
    "项目": "服务",
    "服务项目": "服务",
}


def _category_base(name: Any) -> str:
    text = normalize_text(name)
    for _ in range(2):
        stripped = _ENUM_PREFIX_RE.sub("", text, count=1)
        if stripped == text:
            break
        text = stripped
    text = text.strip(_DECOR)
    if len(text) > 1 and text.endswith("类"):
        text = text[:-1].strip(_DECOR)
    return text


def normalize_category(name: Any) -> str:
    """去序号/标点，并按同义词表归一到规范分类名。"""
    base = _category_base(name)
    return _CATEGORY_SYNONYMS.get(base, base)


def is_category_merged(name: Any) -> bool:
    base = _category_base(name)
    return bool(base) and _CATEGORY_SYNONYMS.get(base, base) != base


# ---------------------------------------------------------------------------
# 单位归一
# ---------------------------------------------------------------------------

_UNIT_ALIASES = {
    "份": "份",
    "人份": "份",
    "例": "例",
    "斤": "斤",
    "kg": "kg",
    "千克": "kg",
    "公斤": "kg",
    "克": "克",
    "g": "克",
    "两": "两",
    "个": "个",
    "只": "只",
    "位": "位",
    "人": "人",
    "桌": "桌",
    "小时": "小时",
    "钟头": "小时",
    "h": "小时",
    "次": "次",
    "天": "天",
    "日": "天",
    "月": "月",
    "㎡": "㎡",
    "m2": "㎡",
    "平方米": "㎡",
    "平米": "㎡",
    "ml": "ml",
    "毫升": "ml",
    "l": "L",
    "升": "L",
}
_UNIT_ALIASES_CF = {key.casefold(): value for key, value in _UNIT_ALIASES.items()}
_UNIT_WORDS = tuple(sorted(_UNIT_ALIASES, key=len, reverse=True))
_UNIT_ALT = "|".join(re.escape(word) for word in _UNIT_WORDS)
_UNIT_NEAR_RE = re.compile(rf"(?:/|每|一)\s*(?P<u>{_UNIT_ALT})", re.IGNORECASE)
_UNIT_TRAIL_RE = re.compile(rf"(?<=\d)\s*(?P<u>{_UNIT_ALT})\s*$", re.IGNORECASE)
_UNIT_ONLY_RE = re.compile(rf"^\s*(?P<u>{_UNIT_ALT})\s*$", re.IGNORECASE)


def normalize_unit(value: Any) -> str | None:
    """单位词表归一；未知单位保留原样（<=10 字符），空/货币词返回 None。"""
    text = normalize_text(value).strip(" /／每")
    if not text:
        return None
    key = text.casefold()
    if key in _UNIT_ALIASES_CF:
        return _UNIT_ALIASES_CF[key]
    if key in {"元", "块", "钱", "rmb", "cny", "人民币", "圆"}:
        return None
    return text if len(text) <= 10 else None


def is_unit_word(value: Any) -> str | None:
    """仅当文本是已知单位词时返回规范单位。"""
    text = normalize_text(value).strip(" /／每")
    if not text:
        return None
    return _UNIT_ALIASES_CF.get(text.casefold())


def extract_unit_from_text(text: Any) -> str | None:
    """从价格原文抽取单位：38/份、每位68、80/小时、38元一份。"""
    source = normalize_text(text)
    if not source:
        return None
    matches: list[re.Match[str]] = []
    matches.extend(_UNIT_NEAR_RE.finditer(source))
    matches.extend(_UNIT_TRAIL_RE.finditer(source))
    for match in sorted(matches, key=lambda item: item.start()):
        unit = normalize_unit(match.group("u"))
        if unit is None:
            continue
        if unit == "次" and source[match.end() : match.end() + 1] == "性":
            continue
        return unit
    return None


# ---------------------------------------------------------------------------
# 价格解析
# ---------------------------------------------------------------------------

_NUMBER_TOKEN = (
    r"\d{1,3}(?:,\d{3})+(?:\.\d+)?"
    r"|\d{1,3}(?: \d{3})+(?:\.\d+)?"
    r"|\d+(?:\.\d+)?"
)
_NUM_RE = re.compile(rf"-?(?:{_NUMBER_TOKEN})")
_RANGE_RE = re.compile(
    rf"(?P<a>[¥￥]?\s*-?(?:{_NUMBER_TOKEN}))\s*(?:元|圆)?\s*(?:-|~|—|–|至|到)\s*(?P<b>[¥￥]?\s*-?(?:{_NUMBER_TOKEN}))"
)
_DISCOUNT_RE = re.compile(r"(?:[0-9]+(?:\.[0-9]+)?|[一二三四五六七八九十百千万]+)\s*折")
_FREE_RE = re.compile(r"(免费|赠送|不收钱|不要钱|(?<![\d.,])0\s*元|零元|(?<![\d.,])0\.0+\s*元)")
_MARKET_RE = re.compile(r"(时价|市价|面议|询价|另议|待定|以当日|按当日|实时价|按实价|价格面议|按市价)")
_SLASH_AMBIGUOUS_RE = re.compile(r"\d{1,3}(?:,\d{3})*(?:\.\d+)?\s*/\s*\d")
_SPACE_GROUPED_NUMBER_RE = re.compile(r"\d{1,3}(?: \d{3})+(?:\.\d+)?")
_WHITESPACE_BETWEEN_DIGITS_RE = re.compile(r"\d\s+\d")
_FROM_RE = re.compile(r"(起价|起步|起售|起订|以上|起)")
_CN_NOISE_WORDS = (
    *_UNIT_WORDS,
    "人民币",
    "元",
    "块",
    "钱",
    "整",
    "正",
    "圆",
    "每位",
    "每",
    "起价",
    "起步",
    "起售",
    "起订",
    "以上",
    "起",
)


@dataclass(frozen=True)
class ParsedPrice:
    kind: str = PriceKind.UNKNOWN.value
    min_cents: int | None = None
    max_cents: int | None = None
    unit: str | None = None
    warnings: tuple[str, ...] = ()
    error: str | None = None


def _amount_cents(token: str) -> tuple[Decimal, int] | None:
    cleaned = re.sub(r"[¥￥,，\s]", "", token)
    try:
        amount = to_decimal(cleaned)
    except (InvalidOperation, TypeError, ValueError):
        return None
    return amount, yuan_to_cents(amount)


def _chinese_candidate(source: str) -> str:
    text = source
    for word in _CN_NOISE_WORDS:
        # 「两」等既是单位又是中文数字的字不能删除，否则 两万五 会被破坏
        if any(char in _CN_ALLOWED for char in word):
            continue
        text = text.replace(word, "")
    return re.sub(r"[\s,，.。:：;；()（）【】\[\]/\|]", "", text)


def parse_price(
    text: Any,
    unit_hint: Any = None,
    kind_hint: str | None = None,
) -> ParsedPrice:
    """把价格原文解析为 ParsedPrice。

    支持固定价/区间/起价/时价/免费、¥/元、千分位、小数、中文数字与口语简写。
    解析失败返回 error 码（price_missing / price_unparsed / invalid_range /
    negative_price / not_a_price），由调用方转为警告。
    """
    source = normalize_text(text)
    unit = extract_unit_from_text(source) or normalize_unit(unit_hint)
    body = source.strip(" ¥￥$€£")

    if not body:
        if kind_hint == PriceKind.MARKET.value:
            return ParsedPrice(kind=PriceKind.MARKET.value, unit=unit)
        if kind_hint == PriceKind.FREE.value:
            return ParsedPrice(kind=PriceKind.FREE.value, min_cents=0, max_cents=0, unit=unit)
        return ParsedPrice(unit=unit, error=WarningCode.PRICE_MISSING.value)

    if _DISCOUNT_RE.search(source):
        return ParsedPrice(unit=unit, error=WarningCode.NOT_A_PRICE.value)

    if _FREE_RE.search(source):
        return ParsedPrice(kind=PriceKind.FREE.value, min_cents=0, max_cents=0, unit=unit)

    if _MARKET_RE.search(source):
        return ParsedPrice(kind=PriceKind.MARKET.value, unit=unit)

    if _SLASH_AMBIGUOUS_RE.search(source):
        return ParsedPrice(unit=unit, error=WarningCode.PRICE_UNPARSED.value)

    # 空格作为千分位仅接受「1-3 位 + 空格 + 3 位」；否则视为两个数字（如 30 40）→ 无法解析
    if _WHITESPACE_BETWEEN_DIGITS_RE.search(source) and not _SPACE_GROUPED_NUMBER_RE.search(
        source
    ):
        return ParsedPrice(unit=unit, error=WarningCode.PRICE_UNPARSED.value)

    is_from = bool(_FROM_RE.search(source))

    range_match = _RANGE_RE.search(source)
    if range_match:
        left = _amount_cents(range_match.group("a"))
        right = _amount_cents(range_match.group("b"))
        if left is None or right is None:
            return ParsedPrice(unit=unit, error=WarningCode.PRICE_UNPARSED.value)
        left_amount, left_cents = left
        right_amount, right_cents = right
        if left_amount < 0 or right_amount < 0:
            return ParsedPrice(unit=unit, error=WarningCode.NEGATIVE_PRICE.value)
        if left_cents > right_cents:
            return ParsedPrice(
                kind=PriceKind.RANGE.value,
                min_cents=left_cents,
                max_cents=right_cents,
                unit=unit,
                error=WarningCode.INVALID_RANGE.value,
            )
        return ParsedPrice(
            kind=PriceKind.RANGE.value,
            min_cents=left_cents,
            max_cents=right_cents,
            unit=unit,
        )

    number_match = _NUM_RE.search(source)
    amount: Decimal | None = None
    extra_warnings: list[str] = []
    if number_match:
        parsed = _amount_cents(number_match.group(0))
        if parsed is not None:
            amount = parsed[0]
    else:
        chinese = parse_chinese_number(_chinese_candidate(source))
        if chinese is not None:
            amount = chinese[0]
            if chinese[1]:
                extra_warnings.append(WarningCode.COLLOQUIAL_NUMERAL.value)

    if amount is None:
        return ParsedPrice(unit=unit, error=WarningCode.PRICE_UNPARSED.value)
    if amount < 0:
        return ParsedPrice(unit=unit, error=WarningCode.NEGATIVE_PRICE.value)

    cents = yuan_to_cents(amount)
    if cents == 0:
        extra_warnings.append(WarningCode.ZERO_PRICE.value)
        return ParsedPrice(
            kind=PriceKind.FREE.value,
            min_cents=0,
            max_cents=0,
            unit=unit,
            warnings=tuple(extra_warnings),
        )
    if is_from:
        return ParsedPrice(
            kind=PriceKind.FROM.value,
            min_cents=cents,
            unit=unit,
            warnings=tuple(extra_warnings),
        )
    return ParsedPrice(
        kind=PriceKind.FIXED.value,
        min_cents=cents,
        max_cents=cents,
        unit=unit,
        warnings=tuple(extra_warnings),
    )


# ---------------------------------------------------------------------------
# 行级对象与对账
# ---------------------------------------------------------------------------


@dataclass
class ReconciledRow:
    name: str = ""
    category_name: str = ""
    category_raw: str = ""
    spec: str = ""
    description: str = ""
    price_text: str = ""
    price_kind: str = PriceKind.UNKNOWN.value
    price_min_cents: int | None = None
    price_max_cents: int | None = None
    currency: str = "CNY"
    unit: str = ""
    confidence: float | None = None
    extra: dict[str, Any] = field(default_factory=dict)
    bbox: dict[str, float] | None = None
    warnings: list[RowWarning] = field(default_factory=list)
    source_row_index: int | None = None
    order: int = 0
    id: int | None = None
    edited: bool = False

    def codes(self) -> list[str]:
        return [warning.code for warning in self.warnings]

    def has_error(self) -> bool:
        return any(warning.level == "error" for warning in self.warnings)

    def has_warn(self) -> bool:
        return any(warning.level == "warn" for warning in self.warnings)

    def warning_dicts(self) -> list[dict[str, str]]:
        return [warning.as_dict() for warning in self.warnings]


@dataclass(frozen=True)
class ReconcileContext:
    price_max_yuan: int = 99999
    known_categories: tuple[str, ...] = ()
    page_index: int = 1
    # 双读合并等外部规则附加的 (warning_code, 中文说明)
    extra_warnings: tuple[tuple[str, str], ...] = ()


def _model_cents(value: Decimal | None) -> int | None:
    if value is None:
        return None
    try:
        return yuan_to_cents(value)
    except (InvalidOperation, TypeError, ValueError):
        return None


def _format_decimal(value: Decimal | None) -> str:
    return "" if value is None else format(value.normalize(), "f")


def _format_model_price(kind: str, price_min: Decimal | None, price_max: Decimal | None) -> str:
    low = _format_decimal(price_min)
    high = _format_decimal(price_max)
    if kind == PriceKind.RANGE.value and low and high:
        return f"{low}-{high}"
    if kind == PriceKind.FROM.value and low:
        return f"{low}起"
    if kind == PriceKind.FIXED.value and low:
        return low
    if kind == PriceKind.UNKNOWN.value:
        if low and high and low != high:
            return f"{low}-{high}"
        if low:
            return low
    return ""


def _cents_text(cents: int) -> str:
    """分 -> 元文本，去掉尾随 0 与小数点（3800 -> "38"，3850 -> "38.5"）。"""
    return format((Decimal(cents) / 100).normalize(), "f")


def canonical_price_text(
    kind: str,
    min_cents: int | None,
    max_cents: int | None,
    fallback: str,
) -> str:
    """把 price_text 统一为纯数字文本（元）；无法确定数字时返回 fallback 原文。

    fixed/from：min_cents 的元文本；range：``min-max``；market：时价；free：免费。
    """
    if kind in (PriceKind.FIXED.value, PriceKind.FROM.value) and min_cents is not None:
        return _cents_text(min_cents)
    if kind == PriceKind.RANGE.value and min_cents is not None and max_cents is not None:
        return f"{_cents_text(min_cents)}-{_cents_text(max_cents)}"
    if kind == PriceKind.MARKET.value:
        return "时价"
    if kind == PriceKind.FREE.value:
        return "免费"
    return fallback


def _normalize_currency(raw: Any, text: str) -> str:
    currency = normalize_text(raw).upper()
    aliases = {"RMB": "CNY", "人民币": "CNY", "¥": "CNY", "￥": "CNY"}
    if currency:
        return aliases.get(currency, currency[:8])
    if "$" in text or "美元" in text:
        return "USD"
    if "港币" in text:
        return "HKD"
    if "欧元" in text:
        return "EUR"
    return "CNY"


def _dedupe_spec_unit(row: ReconciledRow) -> None:
    """规格与单位重复时去重：spec=份、unit=份 时清空 spec。"""
    if row.spec and row.unit and is_unit_word(row.spec) == row.unit:
        row.spec = ""


def reconcile_row(raw_row: ExtractionRow, ctx: ReconcileContext) -> ReconciledRow:
    """规则解析覆盖模型数字字段；与模型值不一致时加 model_price_mismatch。"""
    warnings: list[RowWarning] = []
    for code in raw_row.warnings:
        _add_warning(warnings, str(code))
    for code, message in ctx.extra_warnings:
        _add_warning(warnings, code, message)

    model_kind = raw_row.price_kind.value
    model_min = _model_cents(raw_row.price_min)
    model_max = _model_cents(raw_row.price_max)

    price_text = normalize_text(raw_row.price_text)
    if not price_text and model_kind in (
        PriceKind.FIXED.value,
        PriceKind.RANGE.value,
        PriceKind.FROM.value,
        PriceKind.UNKNOWN.value,
    ):
        price_text = _format_model_price(model_kind, raw_row.price_min, raw_row.price_max)

    parsed = parse_price(price_text, unit_hint=raw_row.unit, kind_hint=model_kind)
    kind = model_kind
    price_min = model_min
    price_max = model_max
    for code in parsed.warnings:
        _add_warning(warnings, code)

    if parsed.error is None and parsed.kind != PriceKind.UNKNOWN.value:
        kind = parsed.kind
        price_min = parsed.min_cents
        price_max = parsed.max_cents
        if model_kind not in (PriceKind.UNKNOWN.value, kind) or (model_min is not None and model_min != price_min) or (
            model_max is not None and model_max != price_max
        ):
            _add_warning(warnings, WarningCode.MODEL_PRICE_MISMATCH.value)
    elif parsed.error:
        _add_warning(warnings, parsed.error)
        if kind == PriceKind.UNKNOWN.value and parsed.kind != PriceKind.UNKNOWN.value:
            kind = parsed.kind

    # currency 依赖货币符号，必须基于规范化前的原文计算；随后再把 price_text 统一为数字。
    currency = _normalize_currency(raw_row.currency, price_text)
    if parsed.error is None and kind != PriceKind.UNKNOWN.value:
        price_text = canonical_price_text(kind, price_min, price_max, price_text)

    unit = parsed.unit or normalize_unit(raw_row.unit)
    spec = normalize_text(raw_row.spec)
    if unit is None and spec:
        inferred = is_unit_word(spec)
        if inferred:
            unit = inferred
            _add_warning(warnings, WarningCode.UNIT_INFERRED.value)

    category_raw = normalize_text(raw_row.category)
    category = normalize_category(category_raw)
    if category_raw and is_category_merged(category_raw):
        _add_warning(warnings, WarningCode.CATEGORY_MERGED.value)

    row = ReconciledRow(
        name=normalize_text(raw_row.name),
        category_name=category,
        category_raw=category_raw,
        spec=spec,
        description=normalize_text(raw_row.description),
        price_text=price_text,
        price_kind=kind,
        price_min_cents=price_min,
        price_max_cents=price_max,
        currency=currency,
        unit=unit or "",
        confidence=raw_row.confidence,
        extra=dict(raw_row.extra or {}),
        bbox=raw_row.bbox.model_dump() if raw_row.bbox is not None else None,
        warnings=warnings,
        source_row_index=raw_row.row_index,
        order=raw_row.row_index,
    )
    _dedupe_spec_unit(row)
    return row


def manual_row(
    *,
    name: Any,
    price_text: Any = "",
    unit: Any = None,
    spec: Any = "",
    description: Any = "",
    category_name: Any = "",
    extra: dict[str, Any] | None = None,
) -> ReconciledRow:
    """从人工补行输入构造行对象，价格按原文规则解析。"""
    text = normalize_text(price_text)
    # 货币符号只存在于输入原文中，先算 currency 再规范化 price_text。
    currency = _normalize_currency("CNY", text)
    parsed = parse_price(text, unit_hint=unit)
    warnings: list[RowWarning] = []
    if parsed.error is None and parsed.kind != PriceKind.UNKNOWN.value:
        kind = parsed.kind
        price_min = parsed.min_cents
        price_max = parsed.max_cents
        text = canonical_price_text(kind, price_min, price_max, text)
        for code in parsed.warnings:
            _add_warning(warnings, code)
    else:
        kind = PriceKind.UNKNOWN.value
        price_min = None
        price_max = None
        if parsed.error:
            _add_warning(warnings, parsed.error)

    category_raw = normalize_text(category_name)
    row = ReconciledRow(
        name=normalize_text(name),
        category_name=normalize_category(category_raw),
        category_raw=category_raw,
        spec=normalize_text(spec),
        description=normalize_text(description),
        price_text=text,
        price_kind=kind,
        price_min_cents=price_min,
        price_max_cents=price_max,
        currency=currency,
        unit=parsed.unit or is_unit_word(unit) or normalize_unit(unit) or "",
        confidence=None,
        extra=dict(extra or {}),
        warnings=warnings,
        edited=True,
    )
    _dedupe_spec_unit(row)
    return row


def refresh_price_from_text(row: ReconciledRow) -> ParsedPrice:
    """PATCH 价格原文后重跑解析：规则结果覆盖数字字段，成功后统一为纯数字文本。"""
    original = row.price_text
    parsed = parse_price(original, unit_hint=row.unit)
    row.warnings = [
        warning
        for warning in row.warnings
        if warning.code
        not in {WarningCode.MODEL_PRICE_MISMATCH.value, WarningCode.COLLOQUIAL_NUMERAL.value}
    ]
    if parsed.error is None and parsed.kind != PriceKind.UNKNOWN.value:
        row.price_kind = parsed.kind
        row.price_min_cents = parsed.min_cents
        row.price_max_cents = parsed.max_cents
        row.price_text = canonical_price_text(
            row.price_kind, row.price_min_cents, row.price_max_cents, original
        )
        if parsed.unit:
            row.unit = parsed.unit
        for code in parsed.warnings:
            _add_warning(row.warnings, code)
    else:
        row.price_kind = PriceKind.UNKNOWN.value
        row.price_min_cents = None
        row.price_max_cents = None
        if parsed.error:
            _add_warning(row.warnings, parsed.error)
    _dedupe_spec_unit(row)
    return parsed


# ---------------------------------------------------------------------------
# 批次校验与汇总
# ---------------------------------------------------------------------------

_RECOMPUTED_CODES = frozenset(
    {
        WarningCode.NAME_MISSING.value,
        WarningCode.PRICE_MISSING.value,
        WarningCode.PRICE_UNPARSED.value,
        WarningCode.INVALID_RANGE.value,
        WarningCode.NEGATIVE_PRICE.value,
        WarningCode.LOW_CONFIDENCE.value,
        WarningCode.CATEGORY_MISSING.value,
        WarningCode.UNUSUAL_PRICE.value,
        WarningCode.ZERO_PRICE.value,
        WarningCode.DUPLICATE_POSSIBLE.value,
        WarningCode.PRICE_CONFLICT.value,
    }
)


def _row_level_codes(row: ReconciledRow, price_max_cents: int) -> list[str]:
    codes: list[str] = []
    if not normalize_text(row.name):
        codes.append(WarningCode.NAME_MISSING.value)

    kind = row.price_kind
    price_min = row.price_min_cents
    price_max = row.price_max_cents
    if (price_min is not None and price_min < 0) or (price_max is not None and price_max < 0):
        codes.append(WarningCode.NEGATIVE_PRICE.value)

    if kind == PriceKind.RANGE.value:
        if price_min is None or price_max is None:
            codes.append(WarningCode.PRICE_MISSING.value)
        elif price_min > price_max:
            codes.append(WarningCode.INVALID_RANGE.value)
    elif kind in (PriceKind.FIXED.value, PriceKind.FROM.value):
        if price_min is None:
            codes.append(WarningCode.PRICE_MISSING.value)
        elif price_max is not None and price_max < price_min:
            codes.append(WarningCode.INVALID_RANGE.value)
    elif kind == PriceKind.UNKNOWN.value and price_min is None and price_max is None:
        codes.append(
            WarningCode.PRICE_UNPARSED.value
            if normalize_text(row.price_text)
            else WarningCode.PRICE_MISSING.value
        )

    if (
        kind not in (PriceKind.FREE.value, PriceKind.MARKET.value, PriceKind.UNKNOWN.value)
        and price_min == 0
    ):
        codes.append(WarningCode.ZERO_PRICE.value)

    if kind not in (PriceKind.FREE.value, PriceKind.MARKET.value):
        top = max((value for value in (price_min, price_max) if value is not None), default=None)
        if top is not None and top > price_max_cents:
            codes.append(WarningCode.UNUSUAL_PRICE.value)

    if not normalize_text(row.category_name):
        codes.append(WarningCode.CATEGORY_MISSING.value)

    if row.confidence is not None and row.confidence < 0.6:
        codes.append(WarningCode.LOW_CONFIDENCE.value)
    return codes


def _apply_cross_row_warnings(rows: Iterable[ReconciledRow]) -> None:
    groups: dict[tuple[str, str, str, str], list[ReconciledRow]] = {}
    for row in rows:
        if not normalize_text(row.name):
            continue
        key = (
            row.category_name.casefold(),
            row.name.casefold(),
            row.spec.casefold(),
            row.unit.casefold(),
        )
        groups.setdefault(key, []).append(row)

    for group in groups.values():
        if len(group) < 2:
            continue
        signatures = {(row.price_kind, row.price_min_cents, row.price_max_cents) for row in group}
        if len(signatures) > 1:
            for row in group:
                _add_warning(row.warnings, WarningCode.PRICE_CONFLICT.value)
        exact: dict[tuple[str, int | None, int | None], list[ReconciledRow]] = {}
        for row in group:
            exact.setdefault(
                (row.price_kind, row.price_min_cents, row.price_max_cents), []
            ).append(row)
        for same in exact.values():
            for row in same[1:]:
                _add_warning(row.warnings, WarningCode.DUPLICATE_POSSIBLE.value)


def validate_rows(rows: Sequence[ReconciledRow], price_max_yuan: int = 99999) -> dict[str, int]:
    """重算行级与跨行告警（保留模型侧/解析侧 info 与 warn），返回 summary。"""
    price_max_cents = int(price_max_yuan) * 100
    for row in rows:
        row.warnings = [warning for warning in row.warnings if warning.code not in _RECOMPUTED_CODES]
    for row in rows:
        for code in _row_level_codes(row, price_max_cents):
            _add_warning(row.warnings, code)
    _apply_cross_row_warnings(rows)
    return summarize_rows(rows)


def validate_batch(rows: Sequence[ReconciledRow], price_max_yuan: int = 99999) -> dict[str, int]:
    return validate_rows(rows, price_max_yuan)


def summarize_rows(rows: Sequence[ReconciledRow]) -> dict[str, int]:
    return {
        "rows": len(rows),
        "errors": sum(1 for row in rows if row.has_error()),
        "warnings": sum(1 for row in rows if row.has_warn()),
        "low_confidence": sum(
            1 for row in rows if row.confidence is not None and row.confidence < 0.6
        ),
    }


def problem_rows(rows: Sequence[ReconciledRow]) -> list[dict[str, Any]]:
    """确认被拦截时返回有 error 的行，供前端定位。"""
    problems: list[dict[str, Any]] = []
    for row in rows:
        if not row.has_error():
            continue
        problems.append(
            {
                "id": row.id,
                "order": row.order,
                "name": row.name,
                "codes": [warning.code for warning in row.warnings if warning.level == "error"],
                "warnings": row.warning_dicts(),
            }
        )
    return problems
