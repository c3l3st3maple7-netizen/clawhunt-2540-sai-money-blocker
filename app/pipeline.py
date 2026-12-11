"""Model-call pipeline: one correction retry, then fail closed without a review entry.

The rule「金额一律由程序按价格规则表计算，AI 不算钱」is enforced at the model-call layer:

1. call the model, run :meth:`MoneyGuard.check` on the parsed output;
2. clean → write one review-queue entry and return ``ok``;
3. money hit → feed the hits back to the model **once** (``on_hit``) and call again;
4. still money → ``status="failed"``, ``error_code=MONEY_IN_OUTPUT``, no review entry, and the
   output is never returned to the caller (so it cannot be shown to the user).

``guard_output`` holds that logic and touches no database, so the fail-closed behaviour (AC3) can
be verified offline; ``run_task`` adds the review-queue write on top of it.
"""

from __future__ import annotations

import uuid
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Protocol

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


class ReviewSink(Protocol):
    """Where a clean output goes; a database session, an in-memory list, a queue."""

    def add_review(
        self,
        *,
        org_id: uuid.UUID,
        site_id: uuid.UUID,
        task_type: str,
        payload: dict[str, Any],
        created_by: uuid.UUID | None = None,
    ) -> str: ...


@dataclass
class GuardedOutput:
    """Result of the guard loop; ``output`` stays ``None`` unless the model produced clean JSON."""

    status: str
    attempts: int
    error_code: str | None = None
    hits: list[Hit] = field(default_factory=list)
    output: dict[str, Any] | None = None


@dataclass
class TaskResult:
    status: str
    attempts: int
    error_code: str | None = None
    hits: list[Hit] = field(default_factory=list)
    review_id: str | None = None


def guard_output(
    call: Callable[[int], dict[str, Any]],
    task_type: str,
    guard: MoneyGuard | None = None,
    max_attempts: int = 2,
    on_hit: Callable[[int, list[Hit]], None] | None = None,
) -> GuardedOutput:
    """Call the model, guard the output, retry exactly once, fail closed when money survives."""
    guard = guard or MoneyGuard()
    last_hits: list[Hit] = []
    for attempt in range(max_attempts):
        output = call(attempt)
        hits = guard.check(output, task_type)
        if not hits:
            return GuardedOutput(status="ok", attempts=attempt + 1, output=output)
        last_hits = hits
        if on_hit is not None and attempt + 1 < max_attempts:
            on_hit(attempt, hits)
    return GuardedOutput(
        status="failed", attempts=max_attempts, error_code=ERROR_CODE, hits=last_hits
    )


class _SessionSink:
    def __init__(self, session: Session) -> None:
        self.session = session

    def add_review(
        self,
        *,
        org_id: uuid.UUID,
        site_id: uuid.UUID,
        task_type: str,
        payload: dict[str, Any],
        created_by: uuid.UUID | None = None,
    ) -> str:
        entry = ReviewQueueEntry(
            org_id=org_id,
            site_id=site_id,
            task_type=task_type,
            payload=payload,
            created_by=created_by,
        )
        self.session.add(entry)
        self.session.flush()
        return str(entry.id)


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
    sink: ReviewSink | None = None,
) -> TaskResult:
    """``guard_output`` plus the review-queue write; a failed task writes nothing."""
    outcome = guard_output(call, task_type, guard=guard, max_attempts=max_attempts, on_hit=on_hit)
    if outcome.status != "ok" or outcome.output is None:
        return TaskResult(
            status=outcome.status,
            attempts=outcome.attempts,
            error_code=outcome.error_code,
            hits=outcome.hits,
        )
    target = sink or _SessionSink(session)
    review_id = target.add_review(
        org_id=org_id,
        site_id=site_id,
        task_type=task_type,
        payload=outcome.output,
        created_by=created_by,
    )
    return TaskResult(status="ok", attempts=outcome.attempts, review_id=review_id)
