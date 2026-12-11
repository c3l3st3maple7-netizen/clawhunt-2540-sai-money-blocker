"""Model-call pipeline: one correction retry, then fail closed without a review entry.

The rule「金额一律由程序按价格规则表计算，AI 不算钱」is enforced at the model-call layer:

1. call the model, run :meth:`MoneyGuard.check` on the parsed output;
2. clean → write one review-queue entry and return ``ok``;
3. money hit → feed the hits back to the model **once** (``on_hit``) and call again;
4. still money → ``status="failed"``, ``error_code=MONEY_IN_OUTPUT``, no review entry, and the
   output is never returned to the caller (so it cannot be shown to the user).
"""

from __future__ import annotations

import uuid
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from sqlalchemy import DateTime, Index, String, func
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.orm import DeclarativeBase, Mapped, Session, mapped_column

from .money_guard import ERROR_CODE, Hit, MoneyGuard


class Base(DeclarativeBase):
    pass


class ReviewQueueEntry(Base):
    """Clean AI output waiting for a human reviewer (business-table conventions applied)."""

    __tablename__ = "review_queue"
    __table_args__ = (Index("ix_review_queue_scope", "org_id", "site_id", "status"),)

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    org_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False, index=True)
    site_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False, index=True)
    task_type: Mapped[str] = mapped_column(String(40), nullable=False)
    status: Mapped[str] = mapped_column(String(16), nullable=False, server_default="pending")
    payload: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False)
    created_by: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False
    )
    deleted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


@dataclass
class TaskResult:
    status: str
    attempts: int
    error_code: str | None = None
    hits: list[Hit] = field(default_factory=list)
    review_id: str | None = None


def run_task(
    session: Session,
    org_id: uuid.UUID,
    site_id: uuid.UUID,
    task_type: str,
    call: Callable[[int], dict[str, Any]],
    guard: MoneyGuard | None = None,
    max_attempts: int = 2,
    created_by: uuid.UUID | None = None,
    on_hit: Callable[[int, list[Hit]], None] | None = None,
) -> TaskResult:
    """Call the model, guard the output, retry once, and fail closed when money survives."""
    guard = guard or MoneyGuard()
    last_hits: list[Hit] = []
    for attempt in range(max_attempts):
        output = call(attempt)
        hits = guard.check(output, task_type)
        if not hits:
            entry = ReviewQueueEntry(
                org_id=org_id,
                site_id=site_id,
                task_type=task_type,
                payload=output,
                created_by=created_by,
            )
            session.add(entry)
            session.flush()
            return TaskResult(status="ok", attempts=attempt + 1, review_id=str(entry.id))
        last_hits = hits
        if on_hit is not None and attempt + 1 < max_attempts:
            on_hit(attempt, hits)
    return TaskResult(status="failed", attempts=max_attempts, error_code=ERROR_CODE, hits=last_hits)
