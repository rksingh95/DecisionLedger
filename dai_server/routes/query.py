"""
DAI Server — GET /decisions and related query routes
"""

from datetime import datetime

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from dai.models import DecisionRecord
from dai_server.auth import RequireRead
from dai_server.db.models import HEAD_ID, DecisionORM, LedgerHeadORM
from dai_server.db.session import get_db
from dai_server.ledger import load_record

router = APIRouter(dependencies=[RequireRead])


@router.get("/decisions/latest-hash", tags=["Query"])
async def get_latest_hash(db: AsyncSession = Depends(get_db)) -> dict:
    """Return the record_hash of the most recent decision record."""
    head = await db.get_one(LedgerHeadORM, HEAD_ID)
    return {"hash": head.record_hash, "sequence": head.sequence}


@router.get("/decisions/{decision_id}", response_model=DecisionRecord, tags=["Query"])
async def get_decision(
    decision_id: str,
    db: AsyncSession = Depends(get_db),
) -> DecisionRecord:
    """Fetch a single decision record by its decision_id."""
    orm = await db.get(DecisionORM, decision_id)
    if orm is None:
        raise HTTPException(status_code=404, detail=f"Decision {decision_id!r} not found")
    return load_record(orm)


@router.get("/decisions", tags=["Query"])
async def query_decisions(
    decision_id: str | None = Query(None),
    agent_id: str | None = Query(None),
    decision_type: str | None = Query(None),
    from_timestamp: datetime | None = Query(None),
    to_timestamp: datetime | None = Query(None),
    outcome: str | None = Query(None),
    exception_applied: bool | None = Query(None),
    override_applied: bool | None = Query(None),
    limit: int = Query(default=100, ge=1, le=1000),
    cursor: str | None = Query(None),
    db: AsyncSession = Depends(get_db),
) -> dict:
    """
    Query decision records in ledger order, with optional filters and cursor pagination.

    Returns: {"records": [...], "cursor": str | None, "total": int}
    """
    stmt = select(DecisionORM)

    if decision_id:
        stmt = stmt.where(DecisionORM.decision_id == decision_id)
    if agent_id:
        stmt = stmt.where(DecisionORM.agent_id == agent_id)
    if decision_type:
        stmt = stmt.where(DecisionORM.decision_type == decision_type)
    if from_timestamp:
        stmt = stmt.where(DecisionORM.decision_timestamp >= from_timestamp)
    if to_timestamp:
        stmt = stmt.where(DecisionORM.decision_timestamp <= to_timestamp)
    if outcome:
        stmt = stmt.where(DecisionORM.outcome == outcome)
    if exception_applied is not None:
        stmt = stmt.where(DecisionORM.exception_applied == exception_applied)
    if override_applied is not None:
        stmt = stmt.where(DecisionORM.override_applied == override_applied)
    if cursor:
        after = select(DecisionORM.sequence).where(DecisionORM.decision_id == cursor)
        stmt = stmt.where(DecisionORM.sequence > after.scalar_subquery())

    stmt = stmt.order_by(DecisionORM.sequence)
    stmt = stmt.limit(limit)

    result = await db.execute(stmt)
    rows = result.scalars().all()

    records = [load_record(r) for r in rows]
    next_cursor = records[-1].decision_id if len(records) == limit else None

    return {
        "records": [r.model_dump(mode="json") for r in records],
        "cursor": next_cursor,
        "total": len(records),
    }
