"""FastAPI 应用：页面路由、契约内全部 /api 端点、统一错误 JSON。"""

from __future__ import annotations

import json
import logging
from collections.abc import Iterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Annotated, Any, Literal
from urllib.parse import quote, urlparse

from fastapi import APIRouter, Depends, FastAPI, File, Form, Query, Request, UploadFile
from fastapi.exceptions import RequestValidationError
from fastapi.responses import HTMLResponse, JSONResponse, Response
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from sqlalchemy import delete, func, select, text
from sqlalchemy.orm import Session
from starlette.exceptions import HTTPException as StarletteHTTPException

from . import (
    delivery,
    exporters,
    imaging,
    llm,
    normalize,
    ocr,
    ocr_download,
    ocr_runtime,
    ocr_settings,
    ocr_storage,
    pipeline,
)
from .config import Settings, get_settings
from .db import get_session, init_db
from .errors import ApiError, error_payload
from .models import Batch, Category, DraftItem, Item, Page
from .schemas import (
    WARNING_LEVELS,
    WARNING_MESSAGES,
    BatchCreatedOut,
    BatchDetailOut,
    BatchListItem,
    BatchListResponse,
    BatchOut,
    CategoryOut,
    ConfirmRequest,
    ConfirmResponse,
    DraftItemCreate,
    DraftItemOut,
    DraftItemPatch,
    DraftItemResponse,
    JobOut,
    LLMSettingsUpdate,
    LLMTestRequest,
    OcrCacheMoveRequest,
    OcrDownloadRequest,
    OcrModelOpenRequest,
    OcrRuntimeDownloadRequest,
    OcrSettingsUpdate,
    OcrTestRequest,
    PageDetailOut,
    PageOut,
    RecognizeRequest,
    RecognizeResponse,
    RestructureRequest,
    SummaryOut,
    WarningOut,
)

logger = logging.getLogger(__name__)

PACKAGE_DIR = Path(__file__).resolve().parent
PROJECT_DIR = PACKAGE_DIR.parent.parent


def _first_dir(*candidates: Path) -> Path:
    for candidate in candidates:
        if candidate.is_dir():
            return candidate
    return candidates[0]


TEMPLATES_DIR = _first_dir(PACKAGE_DIR / "templates", PROJECT_DIR / "templates")
STATIC_DIR = _first_dir(PACKAGE_DIR / "static", PROJECT_DIR / "static")


# ApiError / error_payload 统一由 .errors 提供（此处保留模块级名称，兼容既有引用）。


def get_app_settings(request: Request) -> Settings:
    return request.app.state.settings


DbSession = Annotated[Session, Depends(get_session)]
AppSettings = Annotated[Settings, Depends(get_app_settings)]

router = APIRouter()


# ---------------------------------------------------------------------------
# DTO 拼装
# ---------------------------------------------------------------------------


def _json_dict(raw: str | None) -> dict[str, Any]:
    try:
        data = json.loads(raw or "{}")
    except (TypeError, json.JSONDecodeError):
        return {}
    return data if isinstance(data, dict) else {}


def _warnings_out(raw: str | None) -> list[WarningOut]:
    try:
        data = json.loads(raw or "[]")
    except (TypeError, json.JSONDecodeError):
        return []
    result: list[WarningOut] = []
    if not isinstance(data, list):
        return result
    for item in data:
        if not isinstance(item, dict) or not item.get("code"):
            continue
        code = str(item["code"])
        result.append(
            WarningOut(
                code=code,
                level=str(item.get("level") or WARNING_LEVELS.get(code, "warn")),
                message=str(item.get("message") or WARNING_MESSAGES.get(code, code)),
            )
        )
    return result


def _draft_out(draft: DraftItem) -> DraftItemOut:
    return DraftItemOut(
        id=draft.id,
        batch_id=draft.batch_id,
        page_id=draft.page_id,
        source_row_index=draft.source_row_index,
        order=draft.order,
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
        warnings=_warnings_out(draft.warnings),
        extra=_json_dict(draft.extra),
        edited=bool(draft.edited),
        updated_at=draft.updated_at,
    )


def _summary_out(rows: list[Any]) -> SummaryOut:
    errors = warnings = low = 0
    for warnings_raw, confidence in rows:
        parsed = _warnings_out(warnings_raw)
        if any(item.level == "error" for item in parsed):
            errors += 1
        if any(item.level == "warn" for item in parsed):
            warnings += 1
        if confidence is not None and confidence < 0.6:
            low += 1
    return SummaryOut(rows=len(rows), errors=errors, warnings=warnings, low_confidence=low)


def _job_out(batch_id: int) -> JobOut | None:
    data = pipeline.registry.get(batch_id)
    return JobOut.model_validate(data) if data else None


def _public_ocr_config(settings: Settings) -> dict[str, Any]:
    effective = ocr_settings.get_effective_ocr(settings)
    return {
        "mode": settings.ocr_mode,
        "provider": effective.provider,
        "label": effective.label,
        "model": effective.model,
        "models": [dict(option) for option in ocr.OCR_MODEL_OPTIONS],
        "available": ocr.ocr_available(settings),
    }


def _public_config(settings: Settings) -> dict[str, Any]:
    # vlm 是 current 的别名，兼容旧前端；任何响应都不包含 API Key。
    current = llm.public_current(settings)
    return {
        "llm": {
            "current": current,
            "presets": llm.public_presets(settings),
        },
        "vlm": current,
        "ocr": _public_ocr_config(settings),
        "extraction": {
            "default": pipeline.DEFAULT_EXTRACT_MODE,
            "modes": [dict(mode) for mode in pipeline.EXTRACT_MODES],
        },
        "limits": {
            "max_upload_mb": settings.max_upload_mb,
            "max_pdf_pages": settings.max_pdf_pages,
        },
    }


def _get_batch_or_404(session: Session, batch_id: int) -> Batch:
    batch = session.get(Batch, batch_id)
    if batch is None:
        raise ApiError(404, "batch_not_found", "批次不存在")
    return batch


def _get_draft_or_404(session: Session, draft_id: int) -> DraftItem:
    draft = session.get(DraftItem, draft_id)
    if draft is None:
        raise ApiError(404, "draft_item_not_found", "草稿行不存在")
    return draft


# ---------------------------------------------------------------------------
# 页面与基础端点
# ---------------------------------------------------------------------------


@router.get("/", response_class=HTMLResponse, include_in_schema=False)
def upload_page(request: Request) -> Response:
    templates: Jinja2Templates = request.app.state.templates
    return templates.TemplateResponse(
        request=request,
        name="upload.html",
        context={"page": "upload", "config": _public_config(request.app.state.settings)},
    )


@router.get("/batches/{batch_id}", response_class=HTMLResponse, include_in_schema=False)
def review_page(request: Request, batch_id: int, session: DbSession) -> Response:
    batch = _get_batch_or_404(session, batch_id)
    templates: Jinja2Templates = request.app.state.templates
    return templates.TemplateResponse(
        request=request,
        name="review.html",
        context={
            "page": "review",
            "batch_id": batch.id,
            "batch": BatchOut.model_validate(batch).model_dump(mode="json"),
        },
    )


@router.get("/api/health")
def health(session: DbSession) -> dict[str, str]:
    try:
        session.execute(text("SELECT 1"))
        db_status = "ok"
    except Exception:
        logger.exception("健康检查数据库失败")
        db_status = "error"
    return {"status": "ok" if db_status == "ok" else "degraded", "db": db_status}


@router.get("/api/config")
def app_config(settings: AppSettings) -> dict[str, Any]:
    return _public_config(settings)


@router.put("/api/settings/llm")
def update_llm_settings(payload: LLMSettingsUpdate, settings: AppSettings) -> dict[str, Any]:
    current_ocr_model = llm.get_ocr_model(settings)
    try:
        next_ocr_model = (
            ocr.normalize_ocr_model(payload.ocr_model)
            if payload.ocr_model is not None
            else current_ocr_model
        )
    except ValueError as exc:
        raise ApiError(400, "invalid_ocr_model", str(exc)) from exc
    ocr_model_changed = next_ocr_model != current_ocr_model

    def save_llm() -> None:
        llm.save_llm_settings(
            provider=payload.provider,
            model=payload.model,
            base_url=payload.base_url,
            api_key=payload.api_key,
            ocr_model=payload.ocr_model,
            settings=settings,
        )

    try:
        if ocr_model_changed:
            with pipeline.registry.idle_guard() as idle:
                if not idle:
                    raise ApiError(
                        409,
                        "ocr_switch_running",
                        "识别/结构化任务仍在运行，请等待完成后再切换 OCR 模型",
                    )
                save_llm()
                pipeline.reset_ocr_provider()
        else:
            save_llm()
    except ValueError as exc:
        raise ApiError(400, "invalid_llm_settings", str(exc)) from exc
    return {
        "llm": {
            "current": llm.public_current(settings),
            "presets": llm.public_presets(settings),
        },
        "ocr": _public_ocr_config(settings),
    }


@router.post("/api/settings/llm/models")
def list_llm_models(
    settings: AppSettings,
    payload: LLMTestRequest | None = None,
) -> dict[str, object]:
    if payload is None:
        return llm.discover_models(settings)
    return llm.discover_models(
        settings,
        provider=payload.provider,
        model=payload.model,
        base_url=payload.base_url,
        api_key=payload.api_key,
    )


@router.post("/api/settings/llm/test")
def test_llm_settings(
    settings: AppSettings,
    payload: LLMTestRequest | None = None,
) -> dict[str, object]:
    if payload is None:
        return llm.test_llm(settings)
    return llm.test_llm(
        settings,
        provider=payload.provider,
        model=payload.model,
        base_url=payload.base_url,
        api_key=payload.api_key,
    )


@router.get("/api/settings/ocr")
def read_ocr_settings(settings: AppSettings) -> dict[str, Any]:
    result = ocr_settings.public_ocr_settings(settings)
    result["ocr_runtime"] = ocr_runtime.runtime_status(settings)
    return result


@router.put("/api/settings/ocr")
def update_ocr_settings(payload: OcrSettingsUpdate, settings: AppSettings) -> dict[str, Any]:
    with pipeline.registry.idle_guard() as idle:
        if not idle:
            raise ApiError(
                409,
                "ocr_settings_busy",
                "识别/结构化任务仍在运行，请等待完成后再切换 OCR 引擎",
            )
        clean_cache: str | None = None
        if payload.cache_home is not None and payload.cache_home.strip():
            try:
                clean_cache = str(ocr_download.validate_cache_home(payload.cache_home, settings))
            except ValueError as exc:
                raise ApiError(400, "invalid_cache_home", str(exc)) from exc
        provider = payload.provider or ocr_settings.get_effective_ocr(settings).provider
        try:
            ocr_settings.save_ocr_settings(
                provider=provider,
                base_url=payload.base_url,
                model=payload.model,
                api_key=payload.api_key,
                device=payload.device,
                settings=settings,
            )
        except ValueError as exc:
            raise ApiError(400, "invalid_ocr_settings", str(exc)) from exc
        if clean_cache is not None:
            ocr_settings.save_cache_home(clean_cache, settings=settings)
        # 保存后立即释放常驻 provider，下次识别按新配置惰性创建，无需重启。
        pipeline.reset_ocr_provider()
    result = ocr_settings.public_ocr_settings(settings)
    runtime = (settings.menu2db_runtime or "").strip().lower()
    restart_required = result.get("device") == "gpu" and runtime != "gpu"
    result["restart_required"] = restart_required
    if restart_required:
        result["restart_message"] = (
            "已保存。切换到 GPU 需要重启 Menu2DB（启动器会加载 GPU 运行时）。"
        )
    return result


@router.post("/api/settings/ocr/test")
def test_ocr_settings(
    settings: AppSettings,
    payload: OcrTestRequest | None = None,
) -> dict[str, object]:
    if payload is None:
        return ocr_settings.test_ocr(settings)
    return ocr_settings.test_ocr(
        settings,
        provider=payload.provider,
        base_url=payload.base_url,
        model=payload.model,
        api_key=payload.api_key,
    )


@router.post("/api/settings/ocr/download", status_code=202)
def start_ocr_download(
    payload: OcrDownloadRequest,
    settings: AppSettings,
) -> dict[str, Any]:
    try:
        state = ocr_download.start_download(payload.model, payload.cache_home, settings)
    except ValueError as exc:
        raise ApiError(400, "invalid_ocr_download", str(exc)) from exc
    except RuntimeError as exc:
        raise ApiError(409, "ocr_download_running", str(exc)) from exc
    return {"download": state}


@router.get("/api/settings/ocr/download")
def read_ocr_download() -> dict[str, Any]:
    return {"download": ocr_download.download_status()}


@router.get("/api/settings/ocr/runtime")
def read_ocr_runtime(settings: AppSettings) -> dict[str, Any]:
    return {"ocr_runtime": ocr_runtime.runtime_status(settings)}


@router.post("/api/settings/ocr/runtime/download", status_code=202)
def start_ocr_runtime_download(
    payload: OcrRuntimeDownloadRequest | None = None,
) -> dict[str, Any]:
    target = payload.target if payload is not None else "ocr_cpu"
    try:
        ocr_runtime.start_download(target)
    except ValueError as exc:
        raise ApiError(400, "runtime_manifest_missing", str(exc)) from exc
    except RuntimeError as exc:
        raise ApiError(409, "runtime_download_running", str(exc)) from exc
    except ocr_runtime.RuntimeDownloadError as exc:
        raise ApiError(500, "runtime_download_failed", str(exc)) from exc
    return {"ocr_runtime": ocr_runtime.runtime_status()}


@router.get("/api/settings/ocr/runtime/download")
def read_ocr_runtime_download(settings: AppSettings) -> dict[str, Any]:
    return {"ocr_runtime": ocr_runtime.runtime_status(settings)}


@router.post("/api/settings/ocr/models/open")
def open_ocr_model_folder(
    payload: OcrModelOpenRequest,
    settings: AppSettings,
) -> dict[str, Any]:
    try:
        path = ocr_storage.open_model_folder(payload.model_id, settings)
    except ocr_storage.ModelNotFound as exc:
        raise ApiError(400, "model_not_found", str(exc)) from exc
    except ocr_storage.ModelPathMissing as exc:
        raise ApiError(400, "model_path_missing", str(exc)) from exc
    except ocr_storage.OpenModelFailed as exc:
        raise ApiError(500, "open_model_failed", str(exc)) from exc
    return {"ok": True, "path": path}


@router.post("/api/settings/ocr/cache/move")
def move_ocr_cache(
    payload: OcrCacheMoveRequest,
    settings: AppSettings,
) -> dict[str, Any]:
    try:
        result = ocr_storage.move_cache_home(payload.cache_home, payload.migrate, settings)
    except ocr_storage.CacheDownloadRunning as exc:
        raise ApiError(409, "ocr_download_running", str(exc)) from exc
    except ocr_storage.CacheJobRunning as exc:
        raise ApiError(409, "ocr_job_running", str(exc)) from exc
    except ocr_storage.CacheTargetNotEmpty as exc:
        raise ApiError(409, "cache_target_not_empty", str(exc)) from exc
    except ocr_storage.CacheMoveFailed as exc:
        raise ApiError(500, "cache_move_failed", str(exc)) from exc
    except ValueError as exc:
        raise ApiError(400, "invalid_cache_home", str(exc)) from exc
    pipeline.reset_ocr_provider()
    return result


# ---------------------------------------------------------------------------
# 批次
# ---------------------------------------------------------------------------


@router.post("/api/batches", response_model=BatchCreatedOut, status_code=201)
def create_batch(
    session: DbSession,
    settings: AppSettings,
    files: Annotated[list[UploadFile] | None, File()] = None,
    files_bracket: Annotated[list[UploadFile] | None, File(alias="files[]")] = None,
    title: Annotated[str | None, Form()] = None,
    extract_mode: Annotated[str | None, Form()] = None,
) -> BatchCreatedOut:
    mode = (
        pipeline.normalize_extract_mode(extract_mode)
        if extract_mode
        else pipeline.DEFAULT_EXTRACT_MODE
    )
    if mode is None:
        raise ApiError(400, "invalid_extract_mode", f"不支持的识别模式：{extract_mode}")
    uploads = [*(files or []), *(files_bracket or [])]
    if not uploads:
        raise ApiError(400, "no_files", "请至少上传一个文件")
    max_bytes = settings.max_upload_mb * 1024 * 1024

    prepared: list[imaging.PreparedPage] = []
    for upload in uploads:
        name = upload.filename or "未命名"
        data = upload.file.read(max_bytes + 1)
        if not data:
            raise ApiError(400, "empty_file", f"文件 {name} 内容为空")
        if len(data) > max_bytes:
            raise ApiError(
                413,
                "file_too_large",
                f"文件 {name} 超过 {settings.max_upload_mb} MB 上限",
            )
        try:
            prepared.extend(
                imaging.prepare_upload(data, name, max_pdf_pages=settings.max_pdf_pages)
            )
        except imaging.UploadError as exc:
            raise ApiError(400, exc.code, exc.message) from exc

    if not prepared:
        raise ApiError(400, "no_pages", "没有可处理的页面")

    kinds = {page.kind for page in prepared}
    source_kind = "pdf" if kinds == {"pdf"} else "images" if kinds == {"image"} else "mixed"
    default_title = Path(prepared[0].original_name).stem or "价目表"
    batch_title = (normalize.normalize_text(title or "") or default_title)[:200]

    effective = llm.get_effective_llm(settings)
    batch = Batch(
        title=batch_title,
        status="draft",
        source_kind=source_kind,
        page_count=len(prepared),
        extract_mode=mode,
        provider=effective.provider,
        model=effective.model,
    )
    session.add(batch)
    session.flush()
    directory = imaging.batch_dir(settings.data_dir, batch.id)
    try:
        for index, page in enumerate(prepared, start=1):
            original_path, processed_path = imaging.save_prepared_page(
                page, directory, max_edge=settings.llm_image_max_edge
            )
            session.add(
                Page(
                    batch_id=batch.id,
                    idx=index,
                    original_name=page.original_name,
                    original_path=str(original_path),
                    processed_path=str(processed_path),
                    mime=page.mime,
                    width=page.width,
                    height=page.height,
                    sha256=page.sha256,
                    status="pending",
                    extract_mode=mode,
                )
            )
        session.commit()
    except Exception:
        session.rollback()
        imaging.remove_batch_dir(settings.data_dir, batch.id)
        raise

    pages = list(
        session.scalars(select(Page).where(Page.batch_id == batch.id).order_by(Page.idx))
    )
    return BatchCreatedOut(
        batch=BatchOut.model_validate(batch),
        pages=[PageOut.model_validate(page) for page in pages],
    )


@router.get("/api/batches", response_model=BatchListResponse)
def list_batches(
    session: DbSession,
    limit: int = Query(default=20, ge=1, le=100),
    offset: int = Query(default=0, ge=0),
    status: str | None = Query(default=None),
) -> BatchListResponse:
    conditions = []
    if status:
        if status not in ("draft", "recognizing", "ready", "confirmed"):
            raise ApiError(400, "invalid_status", f"未知批次状态：{status}")
        conditions.append(Batch.status == status)
    total = session.scalar(select(func.count()).select_from(Batch).where(*conditions)) or 0
    batches = list(
        session.scalars(
            select(Batch)
            .where(*conditions)
            .order_by(Batch.created_at.desc(), Batch.id.desc())
            .limit(limit)
            .offset(offset)
        )
    )
    ids = [batch.id for batch in batches]
    row_counts: dict[int, int] = {}
    warning_counts: dict[int, int] = {}
    if ids:
        row_counts = dict(
            session.execute(
                select(DraftItem.batch_id, func.count())
                .where(DraftItem.batch_id.in_(ids))
                .group_by(DraftItem.batch_id)
            ).all()
        )
        warning_counts = dict(
            session.execute(
                select(DraftItem.batch_id, func.count())
                .where(
                    DraftItem.batch_id.in_(ids),
                    DraftItem.warnings.is_not(None),
                    DraftItem.warnings != "[]",
                )
                .group_by(DraftItem.batch_id)
            ).all()
        )
    items = [
        BatchListItem(
            **BatchOut.model_validate(batch).model_dump(),
            row_count=row_counts.get(batch.id, 0),
            warning_count=warning_counts.get(batch.id, 0),
        )
        for batch in batches
    ]
    return BatchListResponse(batches=items, total=int(total))


@router.get("/api/batches/{batch_id}", response_model=BatchDetailOut)
def batch_detail(batch_id: int, session: DbSession) -> BatchDetailOut:
    batch = _get_batch_or_404(session, batch_id)
    pages = list(
        session.scalars(select(Page).where(Page.batch_id == batch_id).order_by(Page.idx))
    )
    categories = list(
        session.scalars(
            select(Category)
            .where(Category.batch_id == batch_id)
            .order_by(Category.sort_order, Category.id)
        )
    )
    summary_rows = list(
        session.execute(
            select(DraftItem.warnings, DraftItem.confidence).where(
                DraftItem.batch_id == batch_id
            )
        )
    )
    return BatchDetailOut(
        batch=BatchOut.model_validate(batch),
        pages=[PageOut.model_validate(page) for page in pages],
        categories=[CategoryOut.model_validate(category) for category in categories],
        summary=_summary_out(summary_rows),
        job=_job_out(batch_id),
    )


@router.delete("/api/batches/{batch_id}", status_code=204)
def delete_batch(batch_id: int, session: DbSession, settings: AppSettings) -> Response:
    _get_batch_or_404(session, batch_id)
    if pipeline.registry.active(batch_id):
        raise ApiError(409, "batch_running", "识别/结构化任务仍在运行，请等待完成后再删除")
    with pipeline.write_lock():
        session.execute(delete(Batch).where(Batch.id == batch_id))
        session.commit()
        imaging.remove_batch_dir(settings.data_dir, batch_id)
    return Response(status_code=204)


@router.post("/api/batches/{batch_id}/recognize", response_model=RecognizeResponse, status_code=202)
def recognize_batch(
    batch_id: int,
    session: DbSession,
    settings: AppSettings,
    payload: RecognizeRequest | None = None,
) -> RecognizeResponse:
    _get_batch_or_404(session, batch_id)
    request_data = payload or RecognizeRequest()
    job = pipeline.start_recognition(
        batch_id,
        page_ids=request_data.page_ids,
        force=request_data.force,
        settings=settings,
        mode=request_data.mode,
    )
    return RecognizeResponse(job=JobOut.model_validate(job.to_dict()))


@router.post("/api/pages/{page_id}/recognize", response_model=RecognizeResponse, status_code=202)
def recognize_single_page(
    page_id: int,
    session: DbSession,
    settings: AppSettings,
    payload: RecognizeRequest | None = None,
) -> RecognizeResponse:
    page = session.get(Page, page_id)
    if page is None:
        raise ApiError(404, "page_not_found", "页不存在")
    request_data = payload or RecognizeRequest()
    job = pipeline.start_recognition(
        page.batch_id,
        page_ids=[page_id],
        force=request_data.force,
        settings=settings,
        mode=request_data.mode,
    )
    return RecognizeResponse(job=JobOut.model_validate(job.to_dict()))


@router.post(
    "/api/batches/{batch_id}/restructure",
    response_model=RecognizeResponse,
    status_code=202,
)
def restructure_batch(
    batch_id: int,
    session: DbSession,
    settings: AppSettings,
    payload: RestructureRequest | None = None,
) -> RecognizeResponse:
    _get_batch_or_404(session, batch_id)
    request_data = payload or RestructureRequest()
    job = pipeline.start_restructure(
        batch_id,
        page_ids=request_data.page_ids,
        force=request_data.force,
        settings=settings,
    )
    return RecognizeResponse(job=JobOut.model_validate(job.to_dict()))


@router.post(
    "/api/pages/{page_id}/restructure",
    response_model=RecognizeResponse,
    status_code=202,
)
def restructure_single_page(
    page_id: int,
    session: DbSession,
    settings: AppSettings,
    payload: RestructureRequest | None = None,
) -> RecognizeResponse:
    page = session.get(Page, page_id)
    if page is None:
        raise ApiError(404, "page_not_found", "页不存在")
    request_data = payload or RestructureRequest()
    job = pipeline.start_restructure(
        page.batch_id,
        page_ids=[page_id],
        force=request_data.force,
        settings=settings,
    )
    return RecognizeResponse(job=JobOut.model_validate(job.to_dict()))


@router.get("/api/pages/{page_id}", response_model=PageDetailOut)
def page_detail(page_id: int, session: DbSession) -> PageDetailOut:
    page = session.get(Page, page_id)
    if page is None:
        raise ApiError(404, "page_not_found", "页不存在")
    drafts = list(
        session.scalars(
            select(DraftItem)
            .where(DraftItem.page_id == page_id)
            .order_by(DraftItem.order, DraftItem.id)
        )
    )
    raw_json: dict[str, Any] | None = None
    if page.raw_json:
        try:
            parsed = json.loads(page.raw_json)
            raw_json = parsed if isinstance(parsed, dict) else None
        except json.JSONDecodeError:
            raw_json = None
    return PageDetailOut(
        page=PageOut.model_validate(page),
        items=[_draft_out(draft) for draft in drafts],
        raw_json=raw_json,
    )


@router.get("/api/pages/{page_id}/image")
def page_image(
    request: Request,
    page_id: int,
    session: DbSession,
    variant: Literal["processed", "original"] = Query(default="processed"),
    max_w: int | None = Query(default=None, ge=64, le=4096),
) -> Response:
    page = session.get(Page, page_id)
    if page is None:
        raise ApiError(404, "page_not_found", "页不存在")
    try:
        payload, mime, etag = imaging.read_page_image(page, variant=variant, max_w=max_w)
    except imaging.UploadError as exc:
        status = 404 if exc.code == "image_not_found" else 400
        raise ApiError(status, exc.code, exc.message) from exc
    if request.headers.get("if-none-match") == etag:
        return Response(status_code=304, headers={"ETag": etag})
    return Response(
        content=payload,
        media_type=mime,
        headers={"ETag": etag, "Cache-Control": "private, max-age=86400"},
    )


# ---------------------------------------------------------------------------
# 草稿行编辑
# ---------------------------------------------------------------------------


def _drop_warning(draft: DraftItem, code: str) -> None:
    try:
        warnings = json.loads(draft.warnings or "[]")
    except json.JSONDecodeError:
        warnings = []
    if isinstance(warnings, list):
        warnings = [
            item
            for item in warnings
            if not (isinstance(item, dict) and item.get("code") == code)
        ]
    draft.warnings = json.dumps(warnings, ensure_ascii=False)


def _apply_text_change(draft: DraftItem, changes: dict[str, Any]) -> None:
    if "name" in changes:
        draft.name = normalize.normalize_text(changes["name"])[:200]
    if "spec" in changes:
        draft.spec = normalize.normalize_text(changes["spec"])[:100]
    if "description" in changes:
        draft.description = normalize.normalize_text(changes["description"])
    if "unit" in changes:
        draft.unit = normalize.normalize_text(changes["unit"])[:20]
    if "price_text" in changes:
        draft.price_text = normalize.normalize_text(changes["price_text"])[:100]
    if "extra" in changes:
        draft.extra = json.dumps(changes["extra"] or {}, ensure_ascii=False)


@router.patch("/api/draft-items/{draft_id}", response_model=DraftItemResponse)
def patch_draft_item(
    draft_id: int,
    payload: DraftItemPatch,
    session: DbSession,
    settings: AppSettings,
) -> DraftItemResponse:
    draft = _get_draft_or_404(session, draft_id)
    batch = session.get(Batch, draft.batch_id)
    if batch is None:
        raise ApiError(404, "batch_not_found", "批次不存在")
    if batch.status == "confirmed":
        raise ApiError(409, "batch_confirmed", "批次已确认入库，草稿只读")
    changes = payload.model_dump(exclude_unset=True)

    with pipeline.write_lock():
        _apply_text_change(draft, changes)

        if "category_name" in changes:
            category_name = normalize.normalize_text(changes["category_name"])
            draft.category_name = normalize.normalize_category(category_name)
            category = pipeline.ensure_category(
                session,
                draft.batch_id,
                draft.category_name,
                page_id=draft.page_id,
                sort_order=draft.order,
            )
            draft.category_id = category.id if category else None

        min_given = "price_min_cents" in changes
        max_given = "price_max_cents" in changes
        kind_given = "price_kind" in changes and changes["price_kind"] is not None
        if min_given or max_given:
            if kind_given:
                draft.price_kind = str(changes["price_kind"])
            if min_given:
                draft.price_min_cents = changes["price_min_cents"]
            if max_given:
                draft.price_max_cents = changes["price_max_cents"]
        elif "price_text" in changes:
            row = pipeline.draft_to_row(draft)
            normalize.refresh_price_from_text(row)
            draft.price_text = row.price_text
            draft.price_kind = row.price_kind
            draft.price_min_cents = row.price_min_cents
            draft.price_max_cents = row.price_max_cents
            if "unit" not in changes and row.unit:
                draft.unit = row.unit
            draft.warnings = json.dumps(row.warning_dicts(), ensure_ascii=False)
        elif kind_given:
            # 仅改 price_kind：按语义清算金额，避免 free 却残留 38.00 之类矛盾
            kind = str(changes["price_kind"])
            draft.price_kind = kind
            if kind == "free":
                draft.price_min_cents = 0
                draft.price_max_cents = 0
            elif kind in ("market", "unknown"):
                draft.price_min_cents = None
                draft.price_max_cents = None
            elif kind in ("fixed", "from"):
                draft.price_max_cents = None
            # range 保留两端，缺失端由 revalidate 给出 price_missing

        price_keys = {"price_kind", "price_text", "price_min_cents", "price_max_cents"}
        if price_keys & changes.keys():
            _drop_warning(draft, "model_price_mismatch")

        if draft.spec and draft.unit and normalize.is_unit_word(draft.spec) == draft.unit:
            draft.spec = ""
        draft.edited = True
        session.flush()
        summary = pipeline.revalidate_batch(
            session,
            draft.batch_id,
            price_max_yuan=settings.price_max_yuan,
            commit=False,
        )
        session.commit()
        session.refresh(draft)

    return DraftItemResponse(item=_draft_out(draft), summary=SummaryOut(**summary))


@router.post(
    "/api/batches/{batch_id}/draft-items",
    response_model=DraftItemResponse,
    status_code=201,
)
def create_draft_item(
    batch_id: int,
    payload: DraftItemCreate,
    session: DbSession,
    settings: AppSettings,
) -> DraftItemResponse:
    _get_batch_or_404(session, batch_id)
    with pipeline.write_lock():
        draft = pipeline.add_manual_draft(
            session,
            batch_id,
            page_id=payload.page_id,
            category_name=payload.category_name,
            name=payload.name,
            spec=payload.spec,
            description=payload.description,
            price_text=payload.price_text,
            unit=payload.unit,
            extra=payload.extra,
        )
        summary = pipeline.revalidate_batch(
            session,
            batch_id,
            price_max_yuan=settings.price_max_yuan,
            commit=False,
        )
        session.commit()
        session.refresh(draft)
    return DraftItemResponse(item=_draft_out(draft), summary=SummaryOut(**summary))


@router.delete("/api/draft-items/{draft_id}", status_code=204)
def delete_draft_item(
    draft_id: int,
    session: DbSession,
    settings: AppSettings,
) -> Response:
    draft = _get_draft_or_404(session, draft_id)
    batch = session.get(Batch, draft.batch_id)
    if batch is None:
        raise ApiError(404, "batch_not_found", "批次不存在")
    if batch.status == "confirmed":
        raise ApiError(409, "batch_confirmed", "批次已确认入库，草稿只读")
    batch_id = draft.batch_id
    with pipeline.write_lock():
        session.delete(draft)
        session.flush()
        pipeline.revalidate_batch(
            session,
            batch_id,
            price_max_yuan=settings.price_max_yuan,
            commit=False,
        )
        session.commit()
    return Response(status_code=204)


# ---------------------------------------------------------------------------
# 确认入库与导出
# ---------------------------------------------------------------------------


@router.post("/api/batches/{batch_id}/confirm", response_model=ConfirmResponse, status_code=201)
def confirm_batch(
    batch_id: int,
    payload: ConfirmRequest,
    session: DbSession,
    settings: AppSettings,
) -> ConfirmResponse:
    _get_batch_or_404(session, batch_id)
    count, batch = pipeline.confirm_batch(
        batch_id,
        reviewed_all=payload.reviewed_all,
        settings=settings,
    )
    return ConfirmResponse(items_created=count, batch=BatchOut.model_validate(batch))


def _safe_filename(title: str) -> str:
    import re

    cleaned = re.sub(r'[\/:*?"<>|\r\n]+', "-", title or "").strip(" .-")
    return (cleaned or "menu2db")[:60]


def _content_disposition(filename: str, batch_id: int, ext: str) -> str:
    fallback = f"menu2db-{batch_id}.{ext}"
    return f"attachment; filename=\"{fallback}\"; filename*=UTF-8''{quote(filename)}"


@router.get("/api/batches/{batch_id}/export")
def export_batch(
    batch_id: int,
    session: DbSession,
    fmt: Literal["csv", "json", "xlsx"] = Query(default="csv", alias="format"),
) -> Response:
    batch = _get_batch_or_404(session, batch_id)
    if batch.status != "confirmed":
        raise ApiError(409, "batch_not_confirmed", "仅已确认入库的批次可导出")
    items = list(
        session.scalars(
            select(Item)
            .where(Item.batch_id == batch_id)
            .order_by(Item.source_page_index, Item.order, Item.id)
        )
    )
    payload = exporters.export_batch(batch, items, fmt)
    ext = exporters.FILE_EXTENSIONS[fmt]
    filename = f"{_safe_filename(batch.title)}-{batch.id}.{ext}"
    return Response(
        content=payload,
        media_type=exporters.MEDIA_TYPES[fmt],
        headers={"Content-Disposition": _content_disposition(filename, batch.id, ext)},
    )


@router.get("/api/batches/{batch_id}/delivery.zip")
def delivery_package(batch_id: int, session: DbSession) -> Response:
    filename, payload = delivery.build_delivery_package(session, batch_id)
    return Response(
        content=payload,
        media_type="application/zip",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


# ---------------------------------------------------------------------------
# 应用工厂
# ---------------------------------------------------------------------------


def create_app(settings: Settings | None = None) -> FastAPI:
    app_settings = settings or get_settings()

    @asynccontextmanager
    async def lifespan(_: FastAPI) -> Iterator[None]:
        init_db()
        pipeline.recover_interrupted_batches()
        effective = llm.get_effective_llm(app_settings)
        effective_ocr = ocr_settings.get_effective_ocr(app_settings)
        logger.info(
            "Menu2DB 启动：ocr=%s ocr_provider=%s ocr_model=%s llm=%s model=%s configured=%s data_dir=%s",
            app_settings.ocr_mode,
            effective_ocr.provider,
            effective_ocr.model,
            effective.provider,
            effective.model,
            effective.configured,
            app_settings.data_dir,
        )
        try:
            yield
        finally:
            pipeline.shutdown()

    app = FastAPI(title="Menu2DB", version="0.1.0", lifespan=lifespan)
    app.state.settings = app_settings

    @app.middleware("http")
    async def _origin_guard(request: Request, call_next):
        if request.method in ("POST", "PUT", "PATCH", "DELETE"):
            origin = request.headers.get("origin")
            if origin:
                hostname = urlparse(origin).hostname
                if hostname not in ("127.0.0.1", "localhost"):
                    return JSONResponse(
                        status_code=403,
                        content=error_payload("origin_forbidden", "跨源请求被拒绝"),
                    )
        return await call_next(request)

    app.state.templates = Jinja2Templates(directory=str(TEMPLATES_DIR))
    app.mount("/static", StaticFiles(directory=str(STATIC_DIR), check_dir=False), name="static")
    app.include_router(router)

    @app.exception_handler(ApiError)
    async def _handle_api_error(request: Request, exc: ApiError) -> JSONResponse:
        return JSONResponse(
            status_code=exc.status_code,
            content=error_payload(exc.code, exc.message, exc.details),
        )

    @app.exception_handler(pipeline.PipelineError)
    async def _handle_pipeline_error(
        request: Request, exc: pipeline.PipelineError
    ) -> JSONResponse:
        return JSONResponse(
            status_code=exc.status_code,
            content=error_payload(exc.code, exc.message, exc.details),
        )

    @app.exception_handler(RequestValidationError)
    async def _handle_validation_error(
        request: Request, exc: RequestValidationError
    ) -> JSONResponse:
        details = [
            {
                "loc": [str(part) for part in error.get("loc", ())],
                "msg": str(error.get("msg", "")),
                "type": str(error.get("type", "")),
            }
            for error in exc.errors()[:20]
        ]
        return JSONResponse(
            status_code=422,
            content=error_payload("validation_error", "请求参数不合法", {"errors": details}),
        )

    @app.exception_handler(StarletteHTTPException)
    async def _handle_http_error(
        request: Request, exc: StarletteHTTPException
    ) -> JSONResponse:
        default_messages = {
            400: "请求错误",
            401: "未授权",
            403: "禁止访问",
            404: "请求的资源不存在",
            405: "请求方法不允许",
            422: "请求参数不合法",
        }
        detail = str(exc.detail) if exc.detail else ""
        if not detail or detail == "Not Found":
            message = default_messages.get(exc.status_code, "请求失败")
        else:
            message = detail
        return JSONResponse(status_code=exc.status_code, content=error_payload("http_error", message))

    @app.exception_handler(Exception)
    async def _handle_unexpected(request: Request, exc: Exception) -> JSONResponse:
        logger.exception("未处理异常：%s %s", request.method, request.url.path)
        return JSONResponse(
            status_code=500,
            content=error_payload("internal_error", "服务内部错误，请查看服务日志"),
        )

    return app


app = create_app()
