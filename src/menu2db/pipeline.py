"""识别编排：Job 注册表、线程池、单页识别、草稿写入、校验与确认入库。"""

from __future__ import annotations

import json
import logging
import threading
from collections import Counter
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from datetime import datetime
from pathlib import Path
from typing import Any

from sqlalchemy import delete, func, select, update
from sqlalchemy.orm import Session

from . import llm, normalize, ocr, ocr_settings
from .config import Settings, get_settings
from .db import SessionLocal
from .models import Batch, Category, DraftItem, Item, Page, now
from .normalize import ReconcileContext, ReconciledRow, RowWarning
from .schemas import (
    WARNING_LEVELS,
    WARNING_MESSAGES,
    ExtractionCategory,
    ExtractionPage,
    ExtractionRow,
    WarningCode,
    format_yuan,
    yuan_to_cents,
)

logger = logging.getLogger(__name__)

MODE_OCR_LLM = "ocr_llm"
MODE_VLM = "vlm"
MODE_DUAL = "dual"
DEFAULT_EXTRACT_MODE = MODE_OCR_LLM
EXTRACT_MODES = (
    {"id": MODE_OCR_LLM, "label": "OCR + 文本模型", "requires_vision": False},
    {"id": MODE_VLM, "label": "视觉模型直读", "requires_vision": True},
    {"id": MODE_DUAL, "label": "双读交叉校验", "requires_vision": True},
)
_MODE_IDS = {mode["id"] for mode in EXTRACT_MODES}

_DB_WRITE_LOCK = threading.RLock()
_executor_lock = threading.Lock()
_executor: ThreadPoolExecutor | None = None
_ocr_provider_lock = threading.Lock()
_ocr_provider: ocr.OcrProvider | None = None


class PipelineError(Exception):
    code = "pipeline_error"
    status_code = 400

    def __init__(self, message: str, *, details: dict[str, Any] | None = None) -> None:
        super().__init__(message)
        self.message = message
        self.details = details or {}


class NotFound(PipelineError):
    code = "not_found"
    status_code = 404


class BadRequest(PipelineError):
    code = "bad_request"
    status_code = 400


class JobRunning(PipelineError):
    code = "job_running"
    status_code = 409


class EditedRowsPresent(PipelineError):
    code = "edited_rows_present"
    status_code = 409


class BatchConfirmed(PipelineError):
    code = "batch_confirmed"
    status_code = 409


class ConfirmBlocked(PipelineError):
    code = "confirm_blocked"
    status_code = 409


class OcrUnavailable(PipelineError):
    code = "ocr_unavailable"
    status_code = 400


class LlmNotConfigured(PipelineError):
    code = "llm_not_configured"
    status_code = 400


class InvalidExtractMode(PipelineError):
    code = "invalid_extract_mode"
    status_code = 400


class VisionNotSupported(PipelineError):
    code = "vision_not_supported"
    status_code = 400


class NoOcrData(PipelineError):
    code = "no_ocr_data"
    status_code = 409


def normalize_extract_mode(mode: object) -> str | None:
    value = str(mode or "").strip().lower()
    return value if value in _MODE_IDS else None


def mode_requires_vision(mode: str) -> bool:
    return mode in (MODE_VLM, MODE_DUAL)


@dataclass
class Job:
    batch_id: int
    page_ids: list[int]
    total: int
    status: str = "running"
    done: int = 0
    errors: int = 0
    running_page_id: int | None = None
    skipped_page_ids: list[int] = field(default_factory=list)
    started_at: datetime = field(default_factory=now)
    finished_at: datetime | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "batch_id": self.batch_id,
            "status": self.status,
            "total": self.total,
            "done": self.done,
            "running_page_id": self.running_page_id,
            "skipped_page_ids": list(self.skipped_page_ids),
            "errors": self.errors,
            "started_at": self.started_at,
            "finished_at": self.finished_at,
        }


class JobRegistry:
    def __init__(self) -> None:
        self._jobs: dict[int, Job] = {}
        self._lock = threading.Lock()

    def start(
        self,
        batch_id: int,
        page_ids: list[int],
        skipped_page_ids: list[int] | None = None,
    ) -> Job:
        with self._lock:
            current = self._jobs.get(batch_id)
            if current is not None and current.status in ("queued", "running"):
                raise JobRunning("该批次已有识别任务在运行，请等待完成")
            job = Job(
                batch_id=batch_id,
                page_ids=list(page_ids),
                total=len(page_ids),
                skipped_page_ids=list(skipped_page_ids or []),
            )
            if not page_ids:
                job.status = "done"
                job.finished_at = now()
            self._jobs[batch_id] = job
            return job

    def get(self, batch_id: int) -> dict[str, Any] | None:
        with self._lock:
            job = self._jobs.get(batch_id)
            return job.to_dict() if job else None

    def active(self, batch_id: int) -> bool:
        with self._lock:
            job = self._jobs.get(batch_id)
            return bool(job and job.status in ("queued", "running"))

    def any_active(self) -> bool:
        """是否有任意批次任务在运行（只读）。"""
        with self._lock:
            return any(job.status in ("queued", "running") for job in self._jobs.values())

    @contextmanager
    def idle_guard(self) -> Iterator[bool]:
        """持有注册表锁返回当前是否空闲，防止检查与切换之间启动新任务。"""
        with self._lock:
            yield not any(
                job.status in ("queued", "running") for job in self._jobs.values()
            )

    def discard(self, batch_id: int) -> None:
        with self._lock:
            self._jobs.pop(batch_id, None)

    def set_running_page(self, batch_id: int, page_id: int | None) -> None:
        with self._lock:
            job = self._jobs.get(batch_id)
            if job is not None:
                job.running_page_id = page_id

    def page_done(self, batch_id: int, page_id: int, error: bool) -> bool:
        """记录一页完成；返回 True 表示任务全部结束。"""
        with self._lock:
            job = self._jobs.get(batch_id)
            if job is None:
                return False
            job.done = min(job.done + 1, job.total)
            if error:
                job.errors += 1
            if job.running_page_id == page_id:
                job.running_page_id = None
            if job.done >= job.total:
                job.status = "done"
                job.finished_at = now()
                return True
            return False


registry = JobRegistry()


def has_active_jobs() -> bool:
    """是否有识别/结构化任务在运行（只读 helper，不改变任务状态）。"""
    return registry.any_active()


def _get_executor(settings: Settings) -> ThreadPoolExecutor:
    global _executor
    with _executor_lock:
        if _executor is None:
            _executor = ThreadPoolExecutor(
                max_workers=max(1, int(settings.llm_concurrency)),
                thread_name_prefix="menu2db-llm",
            )
        return _executor


def _get_ocr_provider(settings: Settings) -> ocr.OcrProvider:
    """OCR 会话常驻复用，避免每页重启 PaddleOCR 进程。"""
    global _ocr_provider
    with _ocr_provider_lock:
        if _ocr_provider is None:
            # get_ocr_provider 内部按 ocr_settings 解析有效 provider（PP-OCRv6 /
            # OpenAI 兼容），保存 OCR 设置后由 reset_ocr_provider 触发重建。
            _ocr_provider = ocr.get_ocr_provider(settings)
        return _ocr_provider


def reset_ocr_provider() -> None:
    """关闭并清空常驻 OCR Provider；下次识别按最新设置惰性创建。"""
    global _ocr_provider
    with _ocr_provider_lock:
        provider = _ocr_provider
        _ocr_provider = None
        if provider is not None:
            try:
                provider.close()
            except Exception:
                logger.warning("关闭 OCR 会话失败", exc_info=True)


def shutdown() -> None:
    global _executor
    with _executor_lock:
        if _executor is not None:
            _executor.shutdown(wait=False, cancel_futures=True)
            _executor = None
    reset_ocr_provider()


def recover_interrupted_batches() -> int:
    """进程启动时把残留的 recognizing 批次恢复为 ready（页已由 db.init_db 置为 failed）。"""
    try:
        with SessionLocal() as session:
            result = session.execute(
                update(Batch).where(Batch.status == "recognizing").values(status="ready", updated_at=now())
            )
            session.commit()
            if result.rowcount:
                logger.warning("启动恢复：%s 个批次状态已从 recognizing 置为 ready", result.rowcount)
            return result.rowcount
    except Exception:
        logger.exception("恢复残留识别批次失败")
        return 0


def start_recognition(
    batch_id: int,
    *,
    page_ids: list[int] | None = None,
    force: bool = False,
    settings: Settings | None = None,
    mode: str | None = None,
) -> Job:
    return _start_extraction(
        batch_id,
        page_ids=page_ids,
        force=force,
        settings=settings,
        mode=mode,
        restructure=False,
    )


def start_restructure(
    batch_id: int,
    *,
    page_ids: list[int] | None = None,
    force: bool = False,
    settings: Settings | None = None,
) -> Job:
    return _start_extraction(
        batch_id,
        page_ids=page_ids,
        force=force,
        settings=settings,
        mode=None,
        restructure=True,
    )


def _start_extraction(
    batch_id: int,
    *,
    page_ids: list[int] | None,
    force: bool,
    settings: Settings | None,
    mode: str | None,
    restructure: bool,
) -> Job:
    """识别/重新结构化的公共启动逻辑（inline 同步，background 线程池）。"""
    settings = settings or get_settings()
    effective = llm.get_effective_llm(settings)
    if not effective.configured:
        raise LlmNotConfigured(llm.missing_config_message(settings))
    requested_mode: str | None = None
    if mode is not None:
        requested_mode = normalize_extract_mode(mode)
        if requested_mode is None:
            raise InvalidExtractMode(f"不支持的识别模式：{mode}")
    explicit = page_ids is not None

    with SessionLocal() as session:
        batch = session.get(Batch, batch_id)
        if batch is None:
            raise NotFound("批次不存在")
        if batch.status == "confirmed":
            raise BatchConfirmed("批次已确认入库，不能再重新识别或重新结构化")
        actual_mode = (
            requested_mode
            or normalize_extract_mode(batch.extract_mode)
            or DEFAULT_EXTRACT_MODE
        )
        if restructure and actual_mode == MODE_VLM:
            raise NoOcrData(
                "视觉直读模式没有 OCR 文本，无法重新结构化",
                details={"batch_id": batch_id},
            )
        if mode_requires_vision(actual_mode) and not llm.supports_vision(
            effective.provider, effective.model
        ):
            raise VisionNotSupported(
                f"当前模型 {effective.provider}/{effective.model} 不支持视觉输入，"
                "请切换到支持视觉的模型（如 qwen-vl-max、glm-4v、gpt-5、claude）"
            )
        if (
            not restructure
            and actual_mode in (MODE_OCR_LLM, MODE_DUAL)
            and not ocr.ocr_available(settings)
        ):
            provider = ocr_settings.get_effective_ocr(settings).provider
            if provider == "paddle_vl":
                raise OcrUnavailable(
                    "PaddleOCR-VL-1.6 模型未下载：请先下载到 "
                    f"{ocr.paddle_vl_cache_dir(settings)}（约 1.9GB），"
                    "或在「OCR 引擎」设置中切换到 PP-OCRv6"
                )
            raise OcrUnavailable(
                "本地 OCR 环境不可用，请检查 OCR_MODE / OCR_PYTHON 配置与 PaddleOCR MCP 安装"
            )

        pages = list(
            session.scalars(select(Page).where(Page.batch_id == batch_id).order_by(Page.idx))
        )
        if not pages:
            raise BadRequest("批次没有可处理的页")
        page_map = {page.id: page for page in pages}

        if explicit:
            wanted = list(dict.fromkeys(page_ids or []))
            if not wanted:
                raise BadRequest("未选择任何页")
            missing = [page_id for page_id in wanted if page_id not in page_map]
            if missing:
                raise BadRequest("包含不属于该批次的页", details={"page_ids": missing})
            selected = [page_map[page_id] for page_id in wanted]
        else:
            selected = pages

        skipped_page_ids: list[int] = []
        if restructure:
            if explicit:
                missing_ocr = [page.id for page in selected if not page.raw_ocr]
                if missing_ocr:
                    raise NoOcrData(
                        "所选页缺少 OCR 原始数据，无法重新结构化",
                        details={"page_ids": missing_ocr},
                    )
            else:
                skipped_page_ids = [page.id for page in selected if not page.raw_ocr]
                selected = [page for page in selected if page.raw_ocr]
                if not selected:
                    raise NoOcrData(
                        "没有可重新结构化的 OCR 数据",
                        details={"batch_id": batch_id},
                    )

        edited_pages: set[int] = set()
        if not force:
            edited_pages = set(
                session.scalars(
                    select(DraftItem.page_id).where(
                        DraftItem.batch_id == batch_id,
                        DraftItem.edited.is_(True),
                        DraftItem.page_id.is_not(None),
                    )
                )
            )
        if explicit:
            blocked = [page.id for page in selected if page.id in edited_pages]
            if blocked:
                raise EditedRowsPresent(
                    "该页存在人工修改的草稿行，重新处理会覆盖，请确认后传 force=true",
                    details={"page_ids": blocked},
                )
        todo = [page.id for page in selected if page.id not in edited_pages]
        if not todo:
            raise EditedRowsPresent(
                "所选页都含人工修改的草稿行，已跳过；如需覆盖请传 force=true",
                details={"page_ids": [page.id for page in selected]},
            )

        job = registry.start(batch_id, todo, skipped_page_ids=skipped_page_ids)
        batch.status = "recognizing"
        batch.provider = effective.provider
        batch.model = effective.model
        batch.extract_mode = actual_mode
        batch.updated_at = now()
        for page_id in todo:
            page_map[page_id].extract_mode = actual_mode
        try:
            session.commit()
        except Exception:
            registry.discard(batch_id)
            raise

    if settings.recognition_mode == "inline":
        _run_inline(
            batch_id,
            todo,
            force=force,
            settings=settings,
            effective=effective,
            mode=actual_mode,
            restructure=restructure,
        )
        return job

    executor = _get_executor(settings)
    for page_id in todo:
        executor.submit(
            _page_task,
            batch_id,
            page_id,
            force,
            settings,
            effective,
            actual_mode,
            restructure,
        )
    return job


def _run_inline(
    batch_id: int,
    page_ids: list[int],
    *,
    force: bool,
    settings: Settings,
    effective: llm.EffectiveLLM | None = None,
    mode: str = DEFAULT_EXTRACT_MODE,
    restructure: bool = False,
) -> None:
    finished = False
    for page_id in page_ids:
        ok = _recognize_page_safe(
            page_id,
            force=force,
            settings=settings,
            effective=effective,
            mode=mode,
            restructure=restructure,
        )
        finished = registry.page_done(batch_id, page_id, not ok) or finished
    if finished:
        _finalize_batch(batch_id)


def _page_task(
    batch_id: int,
    page_id: int,
    force: bool,
    settings: Settings,
    effective: llm.EffectiveLLM | None = None,
    mode: str = DEFAULT_EXTRACT_MODE,
    restructure: bool = False,
) -> None:
    try:
        ok = _recognize_page_safe(
            page_id,
            force=force,
            settings=settings,
            effective=effective,
            mode=mode,
            restructure=restructure,
        )
    except Exception:
        logger.exception("处理页 %s 时发生未预期异常", page_id)
        ok = False
    try:
        if registry.page_done(batch_id, page_id, not ok):
            _finalize_batch(batch_id)
    except Exception:
        logger.exception("更新批次 %s 的进度失败", batch_id)


def _finalize_batch(batch_id: int) -> None:
    try:
        with SessionLocal() as session:
            batch = session.get(Batch, batch_id)
            if batch is None or batch.status == "confirmed":
                return
            batch.status = "ready"
            batch.updated_at = now()
            session.commit()
    except Exception:
        logger.exception("批次 %s 状态收尾失败", batch_id)


def _recognize_page_safe(
    page_id: int,
    *,
    force: bool,
    settings: Settings,
    effective: llm.EffectiveLLM | None = None,
    mode: str = DEFAULT_EXTRACT_MODE,
    restructure: bool = False,
) -> bool:
    try:
        return recognize_page(
            page_id,
            force=force,
            settings=settings,
            effective=effective,
            mode=mode,
            restructure=restructure,
        )
    except PipelineError as exc:
        logger.warning("页 %s 处理被拒绝：%s", page_id, exc.message)
        if isinstance(exc, (BatchConfirmed, EditedRowsPresent, InvalidExtractMode, NotFound, VisionNotSupported)):
            return False
        _mark_failed(page_id, exc)
        return False
    except Exception as exc:
        logger.exception("页 %s 处理失败", page_id)
        _mark_failed(page_id, exc)
        return False


@dataclass
class ExtractionPayload:
    extraction: ExtractionPage
    extract_mode: str
    raw_ocr: str | None
    raw_response: str | None
    raw_secondary: str | None
    provider: str
    model: str
    prompt_version: str
    latency_ms: int
    tokens_in: int | None
    tokens_out: int | None
    extra_warnings: dict[int, list[tuple[str, str]]] = field(default_factory=dict)


def recognize_page(
    page_id: int,
    *,
    force: bool = False,
    settings: Settings | None = None,
    effective: llm.EffectiveLLM | None = None,
    mode: str | None = None,
    restructure: bool = False,
) -> bool:
    """识别/重新结构化单页：网络调用期间不持有数据库事务。"""
    settings = settings or get_settings()
    effective = effective or llm.get_effective_llm(settings)
    requested_mode = normalize_extract_mode(mode) if mode is not None else None
    if mode is not None and requested_mode is None:
        raise InvalidExtractMode(f"不支持的识别模式：{mode}")

    with SessionLocal() as session:
        page = session.get(Page, page_id)
        if page is None:
            raise NotFound("页不存在")
        batch = session.get(Batch, page.batch_id)
        if batch is None:
            raise NotFound("批次不存在")
        if batch.status == "confirmed":
            raise BatchConfirmed("批次已确认入库，不能再重新识别")
        if not force:
            edited = session.scalar(
                select(func.count())
                .select_from(DraftItem)
                .where(DraftItem.page_id == page_id, DraftItem.edited.is_(True))
            )
            if edited:
                raise EditedRowsPresent(
                    "该页存在人工修改的草稿行，重新处理会覆盖，请确认后传 force=true",
                    details={"page_ids": [page_id]},
                )
        actual_mode = (
            requested_mode
            or normalize_extract_mode(page.extract_mode)
            or normalize_extract_mode(batch.extract_mode)
            or DEFAULT_EXTRACT_MODE
        )
        if restructure and not page.raw_ocr:
            raise NoOcrData(
                "该页没有 OCR 原始数据，无法重新结构化",
                details={"page_ids": [page_id]},
            )
        if restructure and actual_mode == MODE_VLM:
            raise NoOcrData(
                "视觉直读模式没有 OCR 文本，无法重新结构化",
                details={"page_ids": [page_id]},
            )
        if mode_requires_vision(actual_mode) and not llm.supports_vision(
            effective.provider, effective.model
        ):
            raise VisionNotSupported(
                f"当前模型 {effective.provider}/{effective.model} 不支持视觉输入"
            )
        page.status = "running"
        page.attempts = int(page.attempts or 0) + 1
        page.error = None
        page.extract_mode = actual_mode
        batch_id = page.batch_id
        page_index = int(page.idx)
        total_pages = int(batch.page_count or 1)
        known = tuple(
            session.scalars(
                select(Category.normalized_name)
                .where(Category.batch_id == batch_id)
                .order_by(Category.sort_order)
            )
        )
        processed_path = page.processed_path
        stored_raw_ocr = page.raw_ocr
        session.commit()

    registry.set_running_page(batch_id, page_id)
    try:
        payload = _extract_page(
            page_id=page_id,
            mode=actual_mode,
            restructure=restructure,
            stored_raw_ocr=stored_raw_ocr,
            processed_path=processed_path,
            page_index=page_index,
            total_pages=total_pages,
            known=known,
            settings=settings,
            effective=effective,
        )
        _persist_success(page_id, payload, force=force, settings=settings)
        return True
    except Exception as exc:
        if isinstance(exc, (ocr.OcrError, llm.LLMError)):
            logger.warning("页 %s 处理失败：%s", page_id, exc)
        else:
            logger.exception("页 %s 处理失败", page_id)
        _mark_failed(page_id, exc)
        return False


def _read_image_bytes(path_value: str) -> bytes:
    try:
        return Path(path_value).read_bytes()
    except OSError as exc:
        raise llm.LLMRequestError(f"读取页面图片失败：{exc}") from exc


def _ocr_from_stored(raw_text: str | None) -> ocr.OcrPageResult:
    if not raw_text:
        raise NoOcrData("缺少 OCR 原始数据")
    try:
        data = json.loads(raw_text)
        return ocr.parse_ocr_payload(data)
    except (json.JSONDecodeError, ocr.OcrError) as exc:
        raise NoOcrData(f"OCR 原始数据无法解析：{exc}") from exc


def _error_message(exc: BaseException | None) -> str:
    if exc is None:
        return "未知错误"
    if isinstance(exc, (llm.LLMError, ocr.OcrError, PipelineError)):
        return exc.message
    return str(exc)


def _append_page_warning(extraction: ExtractionPage, code: WarningCode) -> ExtractionPage:
    warnings = list(extraction.page_warnings)
    if code not in warnings:
        warnings.append(code)
    return extraction.model_copy(update={"page_warnings": warnings})


def _sum_optional(values: list[int | None]) -> int | None:
    if all(value is None for value in values):
        return None
    return sum(value or 0 for value in values)


def _strip_untrusted_bboxes(
    result: llm.StructureResult, ocr_result: ocr.OcrPageResult
) -> llm.StructureResult:
    """方向校正后的 bbox 只供模型配对，不进入前端高亮。"""
    if ocr_result.bbox_reliable:
        return result
    rows = [row.model_copy(update={"bbox": None}) for row in result.page.rows]
    page = result.page.model_copy(update={"rows": rows})
    return replace(result, page=page)


def _payload_from_result(
    result: llm.StructureResult,
    *,
    mode: str,
    raw_ocr: str | None,
    raw_secondary: str | None,
) -> ExtractionPayload:
    return ExtractionPayload(
        extraction=result.page,
        extract_mode=mode,
        raw_ocr=raw_ocr,
        raw_response=result.raw_response,
        raw_secondary=raw_secondary,
        provider=result.provider,
        model=result.model,
        prompt_version=result.prompt_version,
        latency_ms=result.latency_ms,
        tokens_in=result.tokens_in,
        tokens_out=result.tokens_out,
    )


def _run_dual(
    *,
    structurer: llm.BaseLLM,
    ocr_result: ocr.OcrPageResult | None,
    ocr_error: BaseException | None,
    image_bytes: bytes,
    raw_ocr: str | None,
    page_index: int,
    total_pages: int,
    known: tuple[str, ...],
    effective: llm.EffectiveLLM,
) -> ExtractionPayload:
    primary: llm.StructureResult | None = None
    secondary: llm.StructureResult | None = None
    primary_error = ocr_error
    if ocr_result is not None:
        try:
            primary = structurer.structure(
                ocr_result,
                page_index=page_index,
                total_pages=total_pages,
                known_categories=known,
            )
        except llm.LLMError as exc:
            primary_error = exc
    elif primary_error is None:
        primary_error = llm.LLMRequestError("OCR 结果不可用")

    secondary_error: BaseException | None = None
    try:
        secondary = structurer.structure_image(
            image_bytes,
            page_index=page_index,
            total_pages=total_pages,
            known_categories=known,
        )
    except llm.LLMError as exc:
        secondary_error = exc

    if primary is None and secondary is None:
        raise llm.LLMRequestError(
            "双读均失败：OCR+文本模型："
            + _error_message(primary_error)
            + "；视觉模型："
            + _error_message(secondary_error)
        )

    extra_warnings: dict[int, list[tuple[str, str]]] = {}
    if primary is not None and secondary is not None:
        extraction, extra_warnings = merge_dual_pages(primary.page, secondary.page)
    elif primary is not None:
        extraction = primary.page
    else:
        extraction = secondary.page  # type: ignore[union-attr]

    if primary is None or secondary is None:
        extraction = _append_page_warning(extraction, WarningCode.DUAL_READ_SINGLE)

    prompt_version = (
        primary.prompt_version
        if primary is not None
        else (secondary.prompt_version if secondary is not None else "")
    )
    return ExtractionPayload(
        extraction=extraction,
        extract_mode=MODE_DUAL,
        raw_ocr=raw_ocr,
        raw_response=primary.raw_response if primary is not None else None,
        raw_secondary=secondary.raw_response if secondary is not None else None,
        provider=effective.provider,
        model=effective.model,
        prompt_version=prompt_version,
        latency_ms=(primary.latency_ms if primary else 0)
        + (secondary.latency_ms if secondary else 0),
        tokens_in=_sum_optional(
            [
                primary.tokens_in if primary else None,
                secondary.tokens_in if secondary else None,
            ]
        ),
        tokens_out=_sum_optional(
            [
                primary.tokens_out if primary else None,
                secondary.tokens_out if secondary else None,
            ]
        ),
        extra_warnings=extra_warnings,
    )


def _extract_page(
    *,
    page_id: int,
    mode: str,
    restructure: bool,
    stored_raw_ocr: str | None,
    processed_path: str,
    page_index: int,
    total_pages: int,
    known: tuple[str, ...],
    settings: Settings,
    effective: llm.EffectiveLLM,
) -> ExtractionPayload:
    structurer = llm.get_structurer(settings, effective)
    image_bytes = _read_image_bytes(processed_path) if mode_requires_vision(mode) else None

    ocr_result: ocr.OcrPageResult | None = None
    raw_ocr: str | None = None
    ocr_error: BaseException | None = None
    if mode in (MODE_OCR_LLM, MODE_DUAL):
        if restructure:
            raw_ocr = stored_raw_ocr
            try:
                ocr_result = _ocr_from_stored(stored_raw_ocr)
            except (NoOcrData, OSError) as exc:
                if mode == MODE_DUAL:
                    ocr_error = exc
                else:
                    raise
        else:
            try:
                ocr_result = _get_ocr_provider(settings).ocr_image(Path(processed_path))
                raw_ocr = ocr_result.to_json()
                _persist_ocr(page_id, ocr_result)
            except (ocr.OcrError, OSError) as exc:
                if mode == MODE_DUAL:
                    ocr_error = exc
                else:
                    raise

    if mode == MODE_OCR_LLM:
        if ocr_result is None:
            raise NoOcrData("缺少 OCR 结果，无法进行文本结构化")
        result = structurer.structure(
            ocr_result,
            page_index=page_index,
            total_pages=total_pages,
            known_categories=known,
        )
        result = _strip_untrusted_bboxes(result, ocr_result)
        return _payload_from_result(
            result,
            mode=mode,
            raw_ocr=raw_ocr,
            raw_secondary=None,
        )

    if mode == MODE_VLM:
        assert image_bytes is not None
        result = structurer.structure_image(
            image_bytes,
            page_index=page_index,
            total_pages=total_pages,
            known_categories=known,
        )
        return _payload_from_result(
            result,
            mode=mode,
            raw_ocr=None,
            raw_secondary=None,
        )

    assert image_bytes is not None
    return _run_dual(
        structurer=structurer,
        ocr_result=ocr_result,
        ocr_error=ocr_error,
        image_bytes=image_bytes,
        raw_ocr=raw_ocr,
        page_index=page_index,
        total_pages=total_pages,
        known=known,
        effective=effective,
    )


def _row_name_key(row: ExtractionRow) -> str:
    return normalize.normalize_text(row.name).casefold()


def _row_key(row: ExtractionRow) -> tuple[str, str]:
    return (
        _row_name_key(row),
        normalize.normalize_text(row.spec).casefold(),
    )


def _cents(value: object) -> int | None:
    if value is None:
        return None
    try:
        return yuan_to_cents(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return None


def _price_signature(row: ExtractionRow) -> tuple[str, int | None, int | None]:
    parsed = normalize.parse_price(
        row.price_text or "",
        unit_hint=row.unit,
        kind_hint=row.price_kind.value,
    )
    if parsed.error is None and parsed.kind != "unknown":
        return parsed.kind, parsed.min_cents, parsed.max_cents
    return row.price_kind.value, _cents(row.price_min), _cents(row.price_max)


def _price_label(row: ExtractionRow) -> str:
    if (row.price_text or "").strip():
        return row.price_text.strip()
    low = format_yuan(_cents(row.price_min))
    high = format_yuan(_cents(row.price_max))
    if low and high and low != high:
        return f"{low}-{high}"
    return low or high or "（空）"


def _min_confidence(*values: float | None) -> float | None:
    present = [value for value in values if value is not None]
    return min(present) if present else None


def _lower_confidence(value: float | None) -> float:
    return 0.4 if value is None else max(0.05, round(value * 0.6, 2))


def _merge_page_warnings(
    primary: ExtractionPage,
    secondary: ExtractionPage,
) -> list[WarningCode]:
    merged: list[WarningCode] = []
    for code in [*primary.page_warnings, *secondary.page_warnings]:
        if code not in merged:
            merged.append(code)
    return merged


def _merge_categories(
    primary: ExtractionPage,
    secondary: ExtractionPage,
) -> list[ExtractionCategory]:
    categories: list[ExtractionCategory] = []
    seen: set[str] = set()
    for category in [*primary.categories, *secondary.categories]:
        normalized = normalize.normalize_category(category.name)
        if not normalized or normalized in seen:
            continue
        seen.add(normalized)
        categories.append(ExtractionCategory(name=normalized, order=len(categories) + 1))
    return categories


def merge_dual_pages(
    primary: ExtractionPage,
    secondary: ExtractionPage,
) -> tuple[ExtractionPage, dict[int, list[tuple[str, str]]]]:
    """确定性合并双读结果：OCR+LLM 为主，按规范化 name(+spec) 配对，价格用分比较。"""
    primary_rows = list(primary.rows)
    secondary_rows = list(secondary.rows)
    exact_index: dict[tuple[str, str], list[int]] = {}
    name_index: dict[str, list[int]] = {}
    for index, row in enumerate(secondary_rows):
        exact_index.setdefault(_row_key(row), []).append(index)
        name_index.setdefault(_row_name_key(row), []).append(index)
    primary_name_counts = Counter(_row_name_key(row) for row in primary_rows)

    used: set[int] = set()
    merged_rows: list[ExtractionRow] = []
    extra_warnings: dict[int, list[tuple[str, str]]] = {}

    for row in primary_rows:
        candidates = [index for index in exact_index.get(_row_key(row), []) if index not in used]
        match_index = candidates[0] if candidates else None
        if match_index is None:
            name = _row_name_key(row)
            name_candidates = [index for index in name_index.get(name, []) if index not in used]
            if primary_name_counts[name] == 1 and len(name_candidates) == 1:
                candidate = name_candidates[0]
                # 仅当一方 spec 缺失时才降级为按名称匹配，避免把不同规格强行配对
                if not _row_key(row)[1] or not _row_key(secondary_rows[candidate])[1]:
                    match_index = candidate

        new_index = len(merged_rows) + 1
        if match_index is None:
            merged_rows.append(row.model_copy(update={"row_index": new_index}))
            extra_warnings[new_index] = [
                (WarningCode.DUAL_READ_SINGLE.value, "仅 OCR+文本模型识别到该行")
            ]
            continue

        used.add(match_index)
        other = secondary_rows[match_index]
        same_price = _price_signature(row) == _price_signature(other)
        if same_price:
            confidence = _min_confidence(row.confidence, other.confidence)
            merged_rows.append(
                row.model_copy(update={"row_index": new_index, "confidence": confidence})
            )
        else:
            confidence = _lower_confidence(_min_confidence(row.confidence, other.confidence))
            message = (
                "双读价格不一致：OCR+文本模型「"
                + _price_label(row)
                + "」 vs 视觉模型「"
                + _price_label(other)
                + "」"
            )
            merged_rows.append(
                row.model_copy(update={"row_index": new_index, "confidence": confidence})
            )
            extra_warnings[new_index] = [(WarningCode.DUAL_READ_CONFLICT.value, message)]

    for index, row in enumerate(secondary_rows):
        if index in used:
            continue
        new_index = len(merged_rows) + 1
        merged_rows.append(row.model_copy(update={"row_index": new_index}))
        extra_warnings[new_index] = [
            (WarningCode.DUAL_READ_SINGLE.value, "仅视觉模型识别到该行")
        ]

    merged_page = ExtractionPage(
        schema_version="1.0",
        page=primary.page,
        categories=_merge_categories(primary, secondary),
        rows=merged_rows,
        page_warnings=_merge_page_warnings(primary, secondary),
    )
    return merged_page, extra_warnings


def _error_text(exc: BaseException) -> str:
    if isinstance(exc, (ocr.OcrError, llm.LLMError)):
        return exc.message[:2000]
    if isinstance(exc, PipelineError):
        return exc.message[:2000]
    return f"识别失败：{type(exc).__name__}: {exc}"[:2000]


def _mark_failed(page_id: int, exc: BaseException) -> None:
    try:
        with _DB_WRITE_LOCK, SessionLocal() as session:
            page = session.get(Page, page_id)
            if page is None:
                return
            page.status = "failed"
            page.error = _error_text(exc)
            raw = getattr(exc, "raw_response", None)
            if raw and not page.raw_response:
                page.raw_response = str(raw)
            session.commit()
    except Exception:
        logger.exception("记录页 %s 失败状态时出错", page_id)


def _persist_ocr(page_id: int, ocr_result: ocr.OcrPageResult) -> None:
    """先落 OCR 原始结果，便于大模型失败时仍可追溯。"""
    try:
        with _DB_WRITE_LOCK, SessionLocal() as session:
            page = session.get(Page, page_id)
            if page is None:
                return
            page.raw_ocr = ocr_result.to_json()
            session.commit()
    except Exception:
        logger.warning("保存页 %s 的 OCR 原始结果失败", page_id, exc_info=True)


def _persist_success(
    page_id: int,
    payload: ExtractionPayload,
    *,
    force: bool,
    settings: Settings,
) -> None:
    with _DB_WRITE_LOCK, SessionLocal() as session:
        page = session.get(Page, page_id)
        if page is None:
            return
        # dual/vlm 失败或降级时 raw_ocr 可能为 None：不要用它覆盖已存 OCR，保证可「仅重新结构化」
        if payload.raw_ocr is not None:
            page.raw_ocr = payload.raw_ocr
        page.raw_response = payload.raw_response
        page.raw_secondary = payload.raw_secondary
        page.raw_json = payload.extraction.model_dump_json()
        page.prompt_version = payload.prompt_version or None
        page.provider = payload.provider
        page.model = payload.model
        page.latency_ms = payload.latency_ms
        page.tokens_in = payload.tokens_in
        page.tokens_out = payload.tokens_out
        page.extract_mode = payload.extract_mode
        page.recognized_at = now()
        page.status = "ok"
        page.error = None
        _persist_drafts(
            session,
            page,
            payload.extraction,
            force=force,
            settings=settings,
            extra_warnings=payload.extra_warnings,
        )
        revalidate_batch(
            session,
            page.batch_id,
            price_max_yuan=settings.price_max_yuan,
            commit=False,
        )
        session.commit()


def _load_warnings(raw: str | None) -> list[RowWarning]:
    try:
        data = json.loads(raw or "[]")
    except (TypeError, json.JSONDecodeError):
        return []
    warnings: list[RowWarning] = []
    if not isinstance(data, list):
        return warnings
    for item in data:
        if not isinstance(item, dict) or not item.get("code"):
            continue
        code = str(item["code"])
        warnings.append(
            RowWarning(
                code=code,
                level=str(item.get("level") or WARNING_LEVELS.get(code, "warn")),
                message=str(item.get("message") or WARNING_MESSAGES.get(code, code)),
            )
        )
    return warnings


def _load_extra(raw: str | None) -> dict[str, Any]:
    try:
        data = json.loads(raw or "{}")
    except (TypeError, json.JSONDecodeError):
        return {}
    return data if isinstance(data, dict) else {}


def draft_to_row(draft: DraftItem) -> ReconciledRow:
    return ReconciledRow(
        id=draft.id,
        order=int(draft.order or 0),
        name=draft.name or "",
        category_name=draft.category_name or "",
        spec=draft.spec or "",
        description=draft.description or "",
        price_text=draft.price_text or "",
        price_kind=draft.price_kind or "unknown",
        price_min_cents=draft.price_min_cents,
        price_max_cents=draft.price_max_cents,
        currency=draft.currency or "CNY",
        unit=draft.unit or "",
        confidence=draft.confidence,
        extra=_load_extra(draft.extra),
        warnings=_load_warnings(draft.warnings),
        source_row_index=draft.source_row_index,
        edited=bool(draft.edited),
    )


def sync_row_to_draft(draft: DraftItem, row: ReconciledRow) -> None:
    draft.name = row.name
    draft.category_name = row.category_name
    draft.spec = row.spec
    draft.description = row.description
    draft.price_text = row.price_text
    draft.price_kind = row.price_kind
    draft.price_min_cents = row.price_min_cents
    draft.price_max_cents = row.price_max_cents
    draft.currency = row.currency
    draft.unit = row.unit
    draft.confidence = row.confidence
    draft.extra = json.dumps(row.extra, ensure_ascii=False)
    draft.warnings = json.dumps(row.warning_dicts(), ensure_ascii=False)


def _category_cache(session: Session, batch_id: int) -> dict[str, Category]:
    return {
        category.normalized_name: category
        for category in session.scalars(select(Category).where(Category.batch_id == batch_id))
    }


def _ensure_category(
    session: Session,
    batch_id: int,
    name: Any,
    page_id: int | None,
    sort_order: int,
    cache: dict[str, Category],
) -> Category | None:
    normalized = normalize.normalize_category(name)
    if not normalized:
        return None
    if normalized in cache:
        return cache[normalized]
    category = Category(
        batch_id=batch_id,
        page_id=page_id,
        name=normalized,
        normalized_name=normalized,
        sort_order=int(sort_order or 0),
    )
    session.add(category)
    session.flush()
    cache[normalized] = category
    return category


def ensure_category(
    session: Session,
    batch_id: int,
    name: Any,
    *,
    page_id: int | None = None,
    sort_order: int = 0,
) -> Category | None:
    with _DB_WRITE_LOCK:
        cache = _category_cache(session, batch_id)
        return _ensure_category(session, batch_id, name, page_id, sort_order, cache)


def _persist_drafts(
    session: Session,
    page: Page,
    extraction: ExtractionPage,
    *,
    force: bool,
    settings: Settings,
    extra_warnings: dict[int, list[tuple[str, str]]] | None = None,
) -> None:
    if not force:
        edited = session.scalar(
            select(func.count())
            .select_from(DraftItem)
            .where(DraftItem.page_id == page.id, DraftItem.edited.is_(True))
        )
        if edited:
            raise EditedRowsPresent(
                "该页存在人工修改的草稿行，重新识别会覆盖，请确认后传 force=true",
                details={"page_ids": [page.id]},
            )

    session.execute(delete(DraftItem).where(DraftItem.page_id == page.id))
    session.flush()
    cache = _category_cache(session, page.batch_id)

    for index, category in enumerate(extraction.categories, start=1):
        _ensure_category(
            session,
            page.batch_id,
            category.name,
            page.id,
            category.order or index,
            cache,
        )

    for raw_row in extraction.rows:
        extra = (
            tuple(extra_warnings.get(raw_row.row_index, ()))
            if extra_warnings
            else ()
        )
        ctx = ReconcileContext(
            price_max_yuan=settings.price_max_yuan,
            page_index=page.idx,
            extra_warnings=extra,
        )
        row = normalize.reconcile_row(raw_row, ctx)
        category_id: int | None = None
        if row.category_name:
            category = _ensure_category(
                session,
                page.batch_id,
                row.category_name,
                page.id,
                row.order,
                cache,
            )
            category_id = category.id if category else None
        session.add(
            DraftItem(
                batch_id=page.batch_id,
                page_id=page.id,
                source_row_index=row.source_row_index,
                order=int(row.order or 0),
                category_id=category_id,
                category_name=row.category_name,
                name=row.name,
                spec=row.spec,
                description=row.description,
                price_text=row.price_text,
                price_kind=row.price_kind,
                price_min_cents=row.price_min_cents,
                price_max_cents=row.price_max_cents,
                currency=row.currency,
                unit=row.unit,
                confidence=row.confidence,
                warnings=json.dumps(row.warning_dicts(), ensure_ascii=False),
                extra=json.dumps(row.extra, ensure_ascii=False),
                edited=False,
            )
        )
    session.flush()


def revalidate_batch(
    session: Session,
    batch_id: int,
    *,
    price_max_yuan: int | None = None,
    commit: bool = False,
) -> dict[str, int]:
    """重算整批草稿的告警并写回，返回 summary。调用方负责事务。"""
    session.flush()
    drafts = list(
        session.scalars(
            select(DraftItem)
            .where(DraftItem.batch_id == batch_id)
            .order_by(DraftItem.order, DraftItem.id)
        )
    )
    rows = [draft_to_row(draft) for draft in drafts]
    limit = int(price_max_yuan if price_max_yuan is not None else get_settings().price_max_yuan)
    summary = normalize.validate_batch(rows, price_max_yuan=limit)
    for draft, row in zip(drafts, rows, strict=False):
        draft.warnings = json.dumps(row.warning_dicts(), ensure_ascii=False)
    if commit:
        session.commit()
    return summary


def confirm_batch(
    batch_id: int,
    *,
    reviewed_all: bool,
    settings: Settings | None = None,
) -> tuple[int, Batch]:
    """确认入库：重算全批校验，有 error 则拒绝；否则事务复制草稿为 items。"""
    if not reviewed_all:
        raise ConfirmBlocked(
            "请先勾选「我已对照原图逐项核对」再确认入库",
            details={"reason": "not_reviewed"},
        )
    limit = (settings or get_settings()).price_max_yuan
    with _DB_WRITE_LOCK, SessionLocal() as session:
        batch = session.get(Batch, batch_id)
        if batch is None:
            raise NotFound("批次不存在")
        if batch.status == "confirmed":
            raise BatchConfirmed("批次已确认入库")
        if registry.active(batch_id):
            raise JobRunning("识别任务仍在进行，请等待完成后再确认入库")

        drafts = list(
            session.scalars(
                select(DraftItem)
                .where(DraftItem.batch_id == batch_id)
                .order_by(DraftItem.order, DraftItem.id)
            )
        )
        if not drafts:
            raise ConfirmBlocked("没有可入库的草稿行", details={"reason": "no_rows"})

        rows = [draft_to_row(draft) for draft in drafts]
        summary = normalize.validate_batch(rows, price_max_yuan=limit)
        for draft, row in zip(drafts, rows, strict=False):
            draft.warnings = json.dumps(row.warning_dicts(), ensure_ascii=False)

        problems = normalize.problem_rows(rows)
        if problems:
            session.commit()
            raise ConfirmBlocked(
                "存在 error 级问题，请修复后再确认入库",
                details={"summary": summary, "problem_rows": problems},
            )

        page_indices = {
            page.id: page.idx
            for page in session.scalars(select(Page).where(Page.batch_id == batch_id))
        }
        session.execute(delete(Item).where(Item.batch_id == batch_id))
        for draft in drafts:
            session.add(
                Item(
                    batch_id=batch_id,
                    draft_item_id=draft.id,
                    source_page_index=page_indices.get(draft.page_id),
                    order=int(draft.order or 0),
                    category_id=draft.category_id,
                    category_name=draft.category_name,
                    name=draft.name,
                    spec=draft.spec,
                    description=draft.description,
                    price_text=draft.price_text,
                    price_kind=draft.price_kind,
                    price_min_cents=draft.price_min_cents,
                    price_max_cents=draft.price_max_cents,
                    currency=draft.currency,
                    unit=draft.unit,
                    confidence=draft.confidence,
                    warnings=draft.warnings,
                    extra=draft.extra,
                )
            )
        batch.status = "confirmed"
        batch.confirmed_at = now()
        batch.updated_at = now()
        session.commit()
        return len(drafts), batch


def add_manual_draft(
    session: Session,
    batch_id: int,
    *,
    page_id: int | None = None,
    category_name: str | None = None,
    name: str,
    spec: str | None = None,
    description: str | None = None,
    price_text: str | None = None,
    unit: str | None = None,
    extra: dict[str, Any] | None = None,
) -> DraftItem:
    """人工补行（模型漏行）：规则解析价格、补齐分类与顺序，并重算告警。"""
    with _DB_WRITE_LOCK:
        batch = session.get(Batch, batch_id)
        if batch is None:
            raise NotFound("批次不存在")
        if batch.status == "confirmed":
            raise BatchConfirmed("批次已确认入库，不能再补行")
        if page_id is not None:
            page = session.get(Page, page_id)
            if page is None or page.batch_id != batch_id:
                raise BadRequest("page_id 不属于该批次", details={"page_id": page_id})
        row = normalize.manual_row(
            name=name,
            price_text=price_text or "",
            unit=unit,
            spec=spec or "",
            description=description or "",
            category_name=category_name or "",
            extra=extra,
        )
        category = ensure_category(
            session,
            batch_id,
            row.category_name,
            page_id=page_id,
            sort_order=row.order,
        )
        max_order = session.scalar(
            select(func.max(DraftItem.order)).where(DraftItem.batch_id == batch_id)
        )
        draft = DraftItem(
            batch_id=batch_id,
            page_id=page_id,
            source_row_index=None,
            order=int(max_order or 0) + 1,
            category_id=category.id if category else None,
            edited=True,
        )
        sync_row_to_draft(draft, row)
        session.add(draft)
        session.flush()
        revalidate_batch(session, batch_id, commit=False)
        return draft


@contextmanager
def write_lock() -> Iterator[None]:
    """跨线程串行化草稿写入（分类去重、顺序分配），不覆盖长耗时的网络调用。"""
    with _DB_WRITE_LOCK:
        yield
