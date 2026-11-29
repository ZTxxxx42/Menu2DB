"""ORM 模型：batches / pages / categories / draft_items / items（5 表）。"""

from __future__ import annotations

from datetime import UTC, datetime

from sqlalchemy import Boolean, DateTime, Float, ForeignKey, Index, Integer, String, Text, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column, relationship

from .db import Base

BATCH_STATUSES = ("draft", "recognizing", "ready", "confirmed")
PAGE_STATUSES = ("pending", "running", "ok", "failed")


def now() -> datetime:
    """统一使用朴素 UTC 时间（SQLite 不保留时区）。"""
    return datetime.now(UTC).replace(tzinfo=None)


class Batch(Base):
    __tablename__ = "batches"
    __table_args__ = (Index("ix_batches_created_at", "created_at"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    title: Mapped[str] = mapped_column(String(200), default="", nullable=False)
    status: Mapped[str] = mapped_column(String(20), default="draft", nullable=False, index=True)
    source_kind: Mapped[str] = mapped_column(String(10), default="images", nullable=False)
    page_count: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    extract_mode: Mapped[str] = mapped_column(String(20), default="ocr_llm", nullable=False)
    provider: Mapped[str | None] = mapped_column(String(50))
    model: Mapped[str | None] = mapped_column(String(100))
    note: Mapped[str] = mapped_column(Text, default="", nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=now, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=now, onupdate=now, nullable=False)
    confirmed_at: Mapped[datetime | None] = mapped_column(DateTime)

    pages: Mapped[list[Page]] = relationship(
        back_populates="batch",
        cascade="all, delete-orphan",
        passive_deletes=True,
        order_by="Page.idx",
    )
    categories: Mapped[list[Category]] = relationship(
        back_populates="batch",
        cascade="all, delete-orphan",
        passive_deletes=True,
        order_by="Category.sort_order",
    )
    draft_items: Mapped[list[DraftItem]] = relationship(
        back_populates="batch",
        cascade="all, delete-orphan",
        passive_deletes=True,
        order_by="DraftItem.order",
    )
    items: Mapped[list[Item]] = relationship(
        back_populates="batch",
        cascade="all, delete-orphan",
        passive_deletes=True,
    )


class Page(Base):
    __tablename__ = "pages"
    __table_args__ = (UniqueConstraint("batch_id", "idx", name="uq_pages_batch_idx"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    batch_id: Mapped[int] = mapped_column(
        ForeignKey("batches.id", ondelete="CASCADE"), nullable=False, index=True
    )
    idx: Mapped[int] = mapped_column(Integer, nullable=False)
    original_name: Mapped[str] = mapped_column(String(255), default="", nullable=False)
    original_path: Mapped[str] = mapped_column(String(500), default="", nullable=False)
    processed_path: Mapped[str] = mapped_column(String(500), default="", nullable=False)
    mime: Mapped[str] = mapped_column(String(50), default="", nullable=False)
    width: Mapped[int | None] = mapped_column(Integer)
    height: Mapped[int | None] = mapped_column(Integer)
    sha256: Mapped[str] = mapped_column(String(64), default="", nullable=False)
    status: Mapped[str] = mapped_column(String(20), default="pending", nullable=False)
    attempts: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    extract_mode: Mapped[str] = mapped_column(String(20), default="ocr_llm", nullable=False)
    error: Mapped[str | None] = mapped_column(Text)
    raw_ocr: Mapped[str | None] = mapped_column(Text)
    raw_response: Mapped[str | None] = mapped_column(Text)
    raw_secondary: Mapped[str | None] = mapped_column(Text)
    raw_json: Mapped[str | None] = mapped_column(Text)
    prompt_version: Mapped[str | None] = mapped_column(String(30))
    provider: Mapped[str | None] = mapped_column(String(50))
    model: Mapped[str | None] = mapped_column(String(100))
    latency_ms: Mapped[int | None] = mapped_column(Integer)
    tokens_in: Mapped[int | None] = mapped_column(Integer)
    tokens_out: Mapped[int | None] = mapped_column(Integer)
    recognized_at: Mapped[datetime | None] = mapped_column(DateTime)

    batch: Mapped[Batch] = relationship(back_populates="pages")
    draft_items: Mapped[list[DraftItem]] = relationship(
        back_populates="page",
        cascade="all, delete-orphan",
        passive_deletes=True,
    )


class Category(Base):
    __tablename__ = "categories"
    __table_args__ = (
        UniqueConstraint("batch_id", "normalized_name", name="uq_categories_batch_normalized"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    batch_id: Mapped[int] = mapped_column(
        ForeignKey("batches.id", ondelete="CASCADE"), nullable=False, index=True
    )
    page_id: Mapped[int | None] = mapped_column(ForeignKey("pages.id", ondelete="CASCADE"))
    name: Mapped[str] = mapped_column(String(100), default="", nullable=False)
    normalized_name: Mapped[str] = mapped_column(String(100), default="", nullable=False)
    sort_order: Mapped[int] = mapped_column(Integer, default=0, nullable=False)

    batch: Mapped[Batch] = relationship(back_populates="categories")


class DraftItem(Base):
    __tablename__ = "draft_items"
    __table_args__ = (
        Index("ix_draft_items_batch_order", "batch_id", "order"),
        Index("ix_draft_items_page_id", "page_id"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    batch_id: Mapped[int] = mapped_column(
        ForeignKey("batches.id", ondelete="CASCADE"), nullable=False, index=True
    )
    page_id: Mapped[int | None] = mapped_column(ForeignKey("pages.id", ondelete="CASCADE"))
    source_row_index: Mapped[int | None] = mapped_column(Integer)
    order: Mapped[int] = mapped_column("order", Integer, default=0, nullable=False)
    category_id: Mapped[int | None] = mapped_column(ForeignKey("categories.id", ondelete="CASCADE"))
    category_name: Mapped[str] = mapped_column(String(100), default="", nullable=False)
    name: Mapped[str] = mapped_column(String(200), default="", nullable=False)
    spec: Mapped[str] = mapped_column(String(100), default="", nullable=False)
    description: Mapped[str] = mapped_column(Text, default="", nullable=False)
    price_text: Mapped[str] = mapped_column(String(100), default="", nullable=False)
    price_kind: Mapped[str] = mapped_column(String(20), default="unknown", nullable=False)
    price_min_cents: Mapped[int | None] = mapped_column(Integer)
    price_max_cents: Mapped[int | None] = mapped_column(Integer)
    currency: Mapped[str] = mapped_column(String(8), default="CNY", nullable=False)
    unit: Mapped[str] = mapped_column(String(20), default="", nullable=False)
    confidence: Mapped[float | None] = mapped_column(Float)
    warnings: Mapped[str] = mapped_column(Text, default="[]", nullable=False)
    extra: Mapped[str] = mapped_column(Text, default="{}", nullable=False)
    edited: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=now, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=now, onupdate=now, nullable=False)

    batch: Mapped[Batch] = relationship(back_populates="draft_items")
    page: Mapped[Page | None] = relationship(back_populates="draft_items")


class Item(Base):
    __tablename__ = "items"
    __table_args__ = (
        Index("ix_items_batch_id", "batch_id"),
        Index("ix_items_name", "name"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    batch_id: Mapped[int] = mapped_column(
        ForeignKey("batches.id", ondelete="CASCADE"), nullable=False
    )
    draft_item_id: Mapped[int | None] = mapped_column(
        ForeignKey("draft_items.id", ondelete="CASCADE")
    )
    source_page_index: Mapped[int | None] = mapped_column(Integer)
    order: Mapped[int] = mapped_column("order", Integer, default=0, nullable=False)
    category_id: Mapped[int | None] = mapped_column(ForeignKey("categories.id", ondelete="CASCADE"))
    category_name: Mapped[str] = mapped_column(String(100), default="", nullable=False)
    name: Mapped[str] = mapped_column(String(200), default="", nullable=False)
    spec: Mapped[str] = mapped_column(String(100), default="", nullable=False)
    description: Mapped[str] = mapped_column(Text, default="", nullable=False)
    price_text: Mapped[str] = mapped_column(String(100), default="", nullable=False)
    price_kind: Mapped[str] = mapped_column(String(20), default="unknown", nullable=False)
    price_min_cents: Mapped[int | None] = mapped_column(Integer)
    price_max_cents: Mapped[int | None] = mapped_column(Integer)
    currency: Mapped[str] = mapped_column(String(8), default="CNY", nullable=False)
    unit: Mapped[str] = mapped_column(String(20), default="", nullable=False)
    confidence: Mapped[float | None] = mapped_column(Float)
    warnings: Mapped[str] = mapped_column(Text, default="[]", nullable=False)
    extra: Mapped[str] = mapped_column(Text, default="{}", nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=now, nullable=False)

    batch: Mapped[Batch] = relationship(back_populates="items")
