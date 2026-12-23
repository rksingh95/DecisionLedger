"""
DAI Server — Ledger
====================

The only code that appends to the ledger or verifies it.

Every append locks the single ``ledger_head`` row, so writers take turns: each
record gets the next sequence number and chains onto the record before it,
regardless of how many agents or server processes are writing.
"""

from collections.abc import Sequence
from datetime import UTC, datetime
from typing import Any

from pydantic import ValidationError
from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from dai.hash_chain import prepare_record_for_commit, verify_chain
from dai.models import GENESIS_HASH, ChainVerifyResult, DecisionRecord, DecisionRecordCreate
from dai_server.db.models import HEAD_ID, DecisionORM, LedgerHeadORM

# Columns copied out of the record so they can be filtered on.
_PROJECTED = (
    "decision_id",
    "sequence",
    "record_hash",
    "previous_hash",
    "agent_id",
    "decision_type",
    "outcome",
    "exception_applied",
    "override_applied",
)


class DecisionConflictError(Exception):
    """The decision_id is already recorded with different content."""


def load_record(row: DecisionORM) -> DecisionRecord:
    """Rebuild the full record from its stored JSON."""
    return DecisionRecord.model_validate_json(row.full_record_json)


# ─── Append ───────────────────────────────────────────────────────────────────


async def append_decision(db: AsyncSession, create: DecisionRecordCreate) -> DecisionRecord:
    """
    Append a decision and commit it. Retrying the same request is safe.

    Commits here rather than in the request's session cleanup, which runs after
    the response is sent: a caller must never be told a decision was recorded
    before it is durable.

    Raises:
        DecisionConflictError: If decision_id exists with different content.
    """
    # Must be the first statement: it locks the head row until we commit.
    head = (
        await db.execute(
            update(LedgerHeadORM)
            .where(LedgerHeadORM.id == HEAD_ID)
            .values(sequence=LedgerHeadORM.sequence + 1)
            .returning(LedgerHeadORM.sequence, LedgerHeadORM.record_hash)
        )
    ).one()

    if create.decision_id:
        row = await db.get(DecisionORM, create.decision_id)
        if row is not None:
            existing = load_record(row)
            await db.rollback()  # Give the sequence number back.
            if not existing.matches_request(create):
                raise DecisionConflictError(create.decision_id)
            return existing

    record = prepare_record_for_commit(create, head.record_hash, sequence=head.sequence)
    db.add(
        DecisionORM(
            decision_id=record.decision_id,
            sequence=record.sequence,
            record_hash=record.record_hash,
            previous_hash=record.previous_hash,
            ledger_version=record.ledger_version,
            decision_timestamp=record.decision_timestamp,
            commit_timestamp=record.commit_timestamp,
            agent_id=record.agent_id,
            agent_type=record.agent_type.value,
            model_version=record.model_version,
            deployment_id=record.deployment_id,
            decision_type=record.decision_type,
            subject_ref=record.subject_ref,
            policy_id=record.policy_id,
            policy_version=record.policy_version,
            outcome=record.outcome,
            confidence=record.confidence,
            exception_applied=record.exception_applied,
            override_applied=record.override_applied,
            full_record_json=record.model_dump_json(),
        )
    )
    await db.execute(
        update(LedgerHeadORM)
        .where(LedgerHeadORM.id == HEAD_ID)
        .values(record_hash=record.record_hash)
    )
    await db.commit()
    return record


# ─── Verify ───────────────────────────────────────────────────────────────────


def _broken(message: str, total: int, decision_id: str | None = None) -> ChainVerifyResult:
    return ChainVerifyResult(
        valid=False,
        total_records=total,
        broken_at=decision_id,
        first_broken_decision_id=decision_id,
        verified_at=datetime.now(UTC),
        message=message,
    )


async def verify_matching(db: AsyncSession, conditions: Sequence[Any] = ()) -> ChainVerifyResult:
    """
    Verify the part of the ledger that contains every record matching ``conditions``.

    The chain links all records, not just the matching ones, so this checks each
    record from the first match to the last, anchored to the record before them.
    It also checks that no record has been removed from anywhere in the ledger.
    """
    first, last, matched = (
        await db.execute(
            select(
                func.min(DecisionORM.sequence), func.max(DecisionORM.sequence), func.count()
            ).where(*conditions)
        )
    ).one()

    result = await _verify_span(db, first, last) if matched else verify_chain([])
    result = result.model_copy(update={"matched_records": matched})
    if not result.valid:
        return result

    # One statement, so that an append in progress cannot skew the comparison.
    stored = select(func.count()).select_from(DecisionORM).scalar_subquery()
    newest = (
        select(DecisionORM.record_hash)
        .order_by(DecisionORM.sequence.desc())
        .limit(1)
        .scalar_subquery()
    )
    head = (
        await db.execute(
            select(
                LedgerHeadORM.sequence,
                LedgerHeadORM.record_hash,
                stored.label("stored"),
                func.coalesce(newest, GENESIS_HASH).label("newest"),
            ).where(LedgerHeadORM.id == HEAD_ID)
        )
    ).one()
    if head.stored != head.sequence:
        problem = f"{head.sequence} record(s) were committed but {head.stored} are stored."
    elif head.newest != head.record_hash:
        problem = "the newest record is not the last one committed."
    else:
        return result
    return _broken(f"Ledger is incomplete: {problem}", result.total_records).model_copy(
        update={"matched_records": matched}
    )


async def _verify_span(db: AsyncSession, first: int, last: int) -> ChainVerifyResult:
    anchor: str | None = GENESIS_HASH
    if first > 1:
        anchor = await db.scalar(
            select(DecisionORM.record_hash).where(DecisionORM.sequence == first - 1)
        )

    rows = (
        await db.scalars(
            select(DecisionORM)
            .where(DecisionORM.sequence.between(first, last))
            .order_by(DecisionORM.sequence)
        )
    ).all()
    if anchor is None:
        return _broken(
            f"Ledger is incomplete: record {first - 1} is missing.", len(rows), rows[0].decision_id
        )

    records = []
    for row in rows:
        try:
            record = load_record(row)
        except ValidationError:
            return _broken(
                f"Record {row.decision_id} is unreadable: its stored content was altered.",
                len(rows),
                row.decision_id,
            )
        if any(getattr(row, name) != getattr(record, name) for name in _PROJECTED):
            return _broken(
                f"Record {row.decision_id} was altered: its columns do not match its content.",
                len(rows),
                row.decision_id,
            )
        records.append(record)
    return verify_chain(records, anchor_hash=anchor, first_sequence=first)
