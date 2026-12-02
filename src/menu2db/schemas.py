"""提取契约（严格 pydantic 模型）、告警词表、API DTO 与金额工具。"""

from __future__ import annotations

from datetime import datetime
from decimal import ROUND_HALF_UP, Decimal
from enum import StrEnum
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

SCHEMA_VERSION = "1.0"
_CENT = Decimal("0.01")


class PriceKind(StrEnum):
    FIXED = "fixed"
    RANGE = "range"
    FROM = "from"
    MARKET = "market"
    FREE = "free"
    UNKNOWN = "unknown"


class WarningLevel(StrEnum):
    ERROR = "error"
    WARN = "warn"
    INFO = "info"


class WarningCode(StrEnum):
    # error：阻止确认
    NAME_MISSING = "name_missing"
    PRICE_MISSING = "price_missing"
    PRICE_UNPARSED = "price_unparsed"
    INVALID_RANGE = "invalid_range"
    NEGATIVE_PRICE = "negative_price"
    NOT_A_PRICE = "not_a_price"
    # warn：展示并计入
    LOW_CONFIDENCE = "low_confidence"
    MODEL_PRICE_MISMATCH = "model_price_mismatch"
    PRICE_CONFLICT = "price_conflict"
    DUPLICATE_POSSIBLE = "duplicate_possible"
    UNUSUAL_PRICE = "unusual_price"
    ZERO_PRICE = "zero_price"
    MERGED_CELL = "merged_cell"
    SHARED_PRICE = "shared_price"
    UNREADABLE = "unreadable"
    BLURRY_REGION = "blurry_region"
    CATEGORY_MISSING = "category_missing"
    DUAL_READ_SINGLE = "dual_read_single"
    DUAL_READ_CONFLICT = "dual_read_conflict"
    # info
    UNIT_INFERRED = "unit_inferred"
    CATEGORY_MERGED = "category_merged"
    COLLOQUIAL_NUMERAL = "colloquial_numeral"


WARNING_LEVELS: dict[str, str] = {
    WarningCode.NAME_MISSING.value: "error",
    WarningCode.PRICE_MISSING.value: "error",
    WarningCode.PRICE_UNPARSED.value: "error",
    WarningCode.INVALID_RANGE.value: "error",
    WarningCode.NEGATIVE_PRICE.value: "error",
    WarningCode.NOT_A_PRICE.value: "error",
    WarningCode.LOW_CONFIDENCE.value: "warn",
    WarningCode.MODEL_PRICE_MISMATCH.value: "warn",
    WarningCode.PRICE_CONFLICT.value: "warn",
    WarningCode.DUPLICATE_POSSIBLE.value: "warn",
    WarningCode.UNUSUAL_PRICE.value: "warn",
    WarningCode.ZERO_PRICE.value: "warn",
    WarningCode.MERGED_CELL.value: "warn",
    WarningCode.SHARED_PRICE.value: "warn",
    WarningCode.UNREADABLE.value: "warn",
    WarningCode.BLURRY_REGION.value: "warn",
    WarningCode.CATEGORY_MISSING.value: "warn",
    WarningCode.DUAL_READ_SINGLE.value: "warn",
    WarningCode.DUAL_READ_CONFLICT.value: "warn",
    WarningCode.UNIT_INFERRED.value: "info",
    WarningCode.CATEGORY_MERGED.value: "info",
    WarningCode.COLLOQUIAL_NUMERAL.value: "info",
}

WARNING_MESSAGES: dict[str, str] = {
    WarningCode.NAME_MISSING.value: "缺少名称",
    WarningCode.PRICE_MISSING.value: "缺少价格",
    WarningCode.PRICE_UNPARSED.value: "价格无法解析，请人工填写",
    WarningCode.INVALID_RANGE.value: "价格区间无效（最低价高于最高价）",
    WarningCode.NEGATIVE_PRICE.value: "价格为负数",
    WarningCode.NOT_A_PRICE.value: "这不是价格（如折扣），请核对",
    WarningCode.LOW_CONFIDENCE.value: "模型置信度低，请对照原图核对",
    WarningCode.MODEL_PRICE_MISMATCH.value: "模型给出的价格与原文解析不一致，已采用原文解析",
    WarningCode.PRICE_CONFLICT.value: "同一商品存在多个不同价格",
    WarningCode.DUPLICATE_POSSIBLE.value: "疑似重复行",
    WarningCode.UNUSUAL_PRICE.value: "价格异常偏高，请核对",
    WarningCode.ZERO_PRICE.value: "价格为 0，请确认是否免费",
    WarningCode.MERGED_CELL.value: "原表为合并单元格，价格可能适用于相邻多行",
    WarningCode.SHARED_PRICE.value: "一个价格覆盖多个规格",
    WarningCode.UNREADABLE.value: "文字不清晰，价格可能识别错误",
    WarningCode.BLURRY_REGION.value: "图片局部模糊",
    WarningCode.CATEGORY_MISSING.value: "缺少分类",
    WarningCode.DUAL_READ_SINGLE.value: "双读仅一路成功，请核对",
    WarningCode.DUAL_READ_CONFLICT.value: "双读价格不一致，已采用 OCR+文本模型结果",
    WarningCode.UNIT_INFERRED.value: "单位由规格推断",
    WarningCode.CATEGORY_MERGED.value: "分类已按同义词合并",
    WarningCode.COLLOQUIAL_NUMERAL.value: "口语数字已按惯例解析（如「一百二」= 120）",
}

MODEL_WARNING_CODES = (
    WarningCode.MERGED_CELL.value,
    WarningCode.SHARED_PRICE.value,
    WarningCode.UNREADABLE.value,
    WarningCode.BLURRY_REGION.value,
)


# ---------------------------------------------------------------------------
# 提取契约（严格：不接受未声明字段）
# ---------------------------------------------------------------------------


class BBoxModel(BaseModel):
    model_config = ConfigDict(extra="forbid")

    x: float = Field(ge=0, le=1)
    y: float = Field(ge=0, le=1)
    w: float = Field(gt=0, le=1)
    h: float = Field(gt=0, le=1)


class ExtractionPageInfo(BaseModel):
    model_config = ConfigDict(extra="forbid")

    index: int = Field(ge=1)
    kind: Literal["menu", "price_list", "service_list", "other"] = "other"
    language: str = "zh-CN"
    notes: str = ""
    # 模型偶尔把页级告警写进 page.warnings；接受并合并到 page_warnings，避免整页失败。
    warnings: list[WarningCode] = Field(default_factory=list)


class ExtractionCategory(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str = Field(min_length=1, max_length=100)
    order: int = Field(default=1, ge=0)


class ExtractionRow(BaseModel):
    model_config = ConfigDict(extra="forbid")

    row_index: int = Field(ge=1)
    category: str | None = None
    name: str
    spec: str | None = None
    price_text: str | None = None
    price_kind: PriceKind = PriceKind.UNKNOWN
    price_min: Decimal | None = None
    price_max: Decimal | None = None
    currency: str = "CNY"
    unit: str | None = None
    description: str | None = None
    extra: dict[str, Any] = Field(default_factory=dict)
    confidence: float | None = Field(default=None, ge=0, le=1)
    warnings: list[WarningCode] = Field(default_factory=list)
    bbox: BBoxModel | None = None

    @field_validator("price_min", "price_max")
    @classmethod
    def _finite_price(cls, value: Decimal | None) -> Decimal | None:
        if value is not None and (not value.is_finite() or abs(value) > Decimal(1000000000)):
            raise ValueError("价格必须是有限数值")
        return value


class ExtractionPage(BaseModel):
    model_config = ConfigDict(extra="forbid")

    schema_version: Literal["1.0"] = "1.0"
    page: ExtractionPageInfo
    categories: list[ExtractionCategory] = Field(default_factory=list)
    rows: list[ExtractionRow] = Field(default_factory=list)
    page_warnings: list[WarningCode] = Field(default_factory=list)

    @model_validator(mode="after")
    def _merge_page_warnings(self) -> ExtractionPage:
        if self.page.warnings:
            self.page_warnings = list(dict.fromkeys([*self.page_warnings, *self.page.warnings]))
        return self


# ---------------------------------------------------------------------------
# 金额工具：元 -> 分（Decimal，四舍五入 HALF_UP），绝不使用 float 运算
# ---------------------------------------------------------------------------


def to_decimal(value: Decimal | float | str) -> Decimal:
    if isinstance(value, bool):
        raise TypeError("价格不能是布尔值")
    if isinstance(value, Decimal):
        result = value
    elif isinstance(value, int):
        result = Decimal(value)
    elif isinstance(value, float):
        result = Decimal(str(value))
    else:
        result = Decimal(str(value).strip().replace(",", "").replace("，", ""))
    if not result.is_finite():
        raise ValueError("价格必须是有限数值")
    return result


def yuan_to_cents(value: Decimal | float | str) -> int:
    """元转分：先量化到 0.01 元（HALF_UP），再乘 100。"""
    amount = to_decimal(value).quantize(_CENT, rounding=ROUND_HALF_UP)
    return int(amount * 100)


def cents_to_yuan(cents: int | None) -> Decimal | None:
    if cents is None:
        return None
    return (Decimal(cents) / 100).quantize(_CENT)


def format_yuan(cents: int | None) -> str:
    if cents is None:
        return ""
    return f"{Decimal(cents) / 100:.2f}"


# ---------------------------------------------------------------------------
# API DTO
# ---------------------------------------------------------------------------


class WarningOut(BaseModel):
    code: str
    level: str
    message: str


class BatchOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    title: str
    status: str
    source_kind: str
    page_count: int
    extract_mode: str = "ocr_llm"
    provider: str | None = None
    model: str | None = None
    note: str = ""
    created_at: datetime
    updated_at: datetime
    confirmed_at: datetime | None = None


class BatchListItem(BatchOut):
    row_count: int = 0
    warning_count: int = 0


class PageOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    idx: int
    original_name: str
    width: int | None = None
    height: int | None = None
    status: str
    attempts: int
    extract_mode: str = "ocr_llm"
    error: str | None = None


class CategoryOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    name: str
    normalized_name: str
    sort_order: int
    page_id: int | None = None


class DraftItemOut(BaseModel):
    id: int
    batch_id: int
    page_id: int | None
    source_row_index: int | None
    order: int
    category_id: int | None
    category_name: str
    name: str
    spec: str
    description: str
    price_text: str
    price_kind: str
    price_min_cents: int | None
    price_max_cents: int | None
    currency: str
    unit: str
    confidence: float | None
    warnings: list[WarningOut] = Field(default_factory=list)
    extra: dict[str, Any] = Field(default_factory=dict)
    edited: bool
    updated_at: datetime


class ItemOut(BaseModel):
    id: int
    batch_id: int
    draft_item_id: int | None
    source_page_index: int | None
    order: int
    category_id: int | None
    category_name: str
    name: str
    spec: str
    description: str
    price_text: str
    price_kind: str
    price_min_cents: int | None
    price_max_cents: int | None
    currency: str
    unit: str
    confidence: float | None
    extra: dict[str, Any] = Field(default_factory=dict)


class SummaryOut(BaseModel):
    rows: int = 0
    errors: int = 0
    warnings: int = 0
    low_confidence: int = 0


class JobOut(BaseModel):
    batch_id: int
    status: str
    total: int
    done: int
    running_page_id: int | None = None
    skipped_page_ids: list[int] = Field(default_factory=list)
    errors: int = 0
    started_at: datetime
    finished_at: datetime | None = None


class BatchDetailOut(BaseModel):
    batch: BatchOut
    pages: list[PageOut]
    categories: list[CategoryOut]
    summary: SummaryOut
    job: JobOut | None = None


class BatchListResponse(BaseModel):
    batches: list[BatchListItem]
    total: int


class PageDetailOut(BaseModel):
    page: PageOut
    items: list[DraftItemOut]
    raw_json: dict[str, Any] | None = None


class BatchCreatedOut(BaseModel):
    batch: BatchOut
    pages: list[PageOut]


class DraftItemResponse(BaseModel):
    item: DraftItemOut
    summary: SummaryOut


class RecognizeResponse(BaseModel):
    job: JobOut


class ConfirmResponse(BaseModel):
    items_created: int
    batch: BatchOut


# ---------------------------------------------------------------------------
# 写接口请求体
# ---------------------------------------------------------------------------


class RecognizeRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    page_ids: list[int] | None = None
    force: bool = False
    mode: str | None = Field(default=None, max_length=20)


class RestructureRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    page_ids: list[int] | None = None
    force: bool = False


class ConfirmRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    reviewed_all: bool = False


class LLMSettingsUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    provider: str = Field(min_length=1, max_length=40)
    model: str = Field(min_length=1, max_length=100)
    base_url: str | None = Field(default=None, max_length=300)
    api_key: str | None = Field(default=None, max_length=500)
    ocr_model: str | None = Field(default=None, max_length=40)


class LLMTestRequest(BaseModel):
    """测试连接允许未保存/未填完的表单值，失败统一返回 ok=false。"""

    model_config = ConfigDict(extra="forbid")

    provider: str = Field(default="", max_length=40)
    model: str = Field(default="", max_length=100)
    base_url: str | None = Field(default=None, max_length=300)
    api_key: str | None = Field(default=None, max_length=500)


class OcrSettingsUpdate(BaseModel):
    """OCR 引擎设置：api_key 为空/缺省表示保留已保存值。"""

    model_config = ConfigDict(extra="forbid")

    # provider 缺省时沿用当前生效引擎（允许只更新设备等单项设置）。
    provider: str | None = Field(default=None, max_length=40)
    base_url: str | None = Field(default=None, max_length=300)
    model: str | None = Field(default=None, max_length=100)
    api_key: str | None = Field(default=None, max_length=500)
    cache_home: str | None = Field(default=None, max_length=500)
    device: Literal["auto", "cpu", "gpu"] | None = None


class OcrTestRequest(BaseModel):
    """OCR 连接测试允许未保存/未填完的表单值，失败统一返回 ok=false。"""

    model_config = ConfigDict(extra="forbid")

    provider: str = Field(default="", max_length=40)
    base_url: str | None = Field(default=None, max_length=300)
    model: str | None = Field(default=None, max_length=100)
    api_key: str | None = Field(default=None, max_length=500)


class OcrModelOpenRequest(BaseModel):
    """打开模型文件夹：只接受内置模型 id，不允许任意路径。"""

    model_config = ConfigDict(extra="forbid")

    model_id: str = Field(min_length=1, max_length=40)


class OcrCacheMoveRequest(BaseModel):
    """缓存目录切换请求：migrate=true 时迁移已有模型，false 只保存新目录。"""

    model_config = ConfigDict(extra="forbid")

    cache_home: str = Field(min_length=1, max_length=500)
    migrate: bool = True


class OcrDownloadRequest(BaseModel):
    """PaddleOCR-VL 模型下载请求：model 必须命中白名单，cache_home 可选。"""

    model_config = ConfigDict(extra="forbid")

    model: str = Field(min_length=1, max_length=100)
    cache_home: str | None = Field(default=None, max_length=500)


class OcrRuntimeDownloadRequest(BaseModel):
    """本地 OCR 运行时下载请求：只接受 ocr_cpu / ocr_gpu，默认 CPU 版。"""

    model_config = ConfigDict(extra="forbid")

    target: Literal["ocr_cpu", "ocr_gpu"] = "ocr_cpu"


class DraftItemCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    page_id: int | None = None
    category_name: str | None = None
    name: str = Field(min_length=1, max_length=200)
    spec: str | None = Field(default=None, max_length=100)
    description: str | None = None
    price_text: str | None = Field(default=None, max_length=100)
    unit: str | None = Field(default=None, max_length=20)
    extra: dict[str, Any] | None = None


class DraftItemPatch(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str | None = Field(default=None, max_length=200)
    spec: str | None = Field(default=None, max_length=100)
    description: str | None = None
    price_text: str | None = Field(default=None, max_length=100)
    price_kind: PriceKind | None = None
    price_min_cents: int | None = Field(default=None, ge=0)
    price_max_cents: int | None = Field(default=None, ge=0)
    category_name: str | None = Field(default=None, max_length=100)
    unit: str | None = Field(default=None, max_length=20)
    extra: dict[str, Any] | None = None


