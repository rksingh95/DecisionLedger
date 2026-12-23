"""
DAI Server — Chain verification routes
"""

from datetime import datetime

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy.ext.asyncio import AsyncSession

from dai.models import ChainVerifyResult
from dai_server.auth import RequireRead
from dai_server.db.models import DecisionORM
from dai_server.db.session import get_db
from dai_server.ledger import verify_matching

router = APIRouter(tags=["Verify"], dependencies=[RequireRead])


@router.get("/verify", response_model=ChainVerifyResult)
async def verify_chain_range(
    from_timestamp: datetime | None = Query(None),
    to_timestamp: datetime | None = Query(None),
    agent_id: str | None = Query(None),
    decision_type: str | None = Query(None),
    db: AsyncSession = Depends(get_db),
) -> ChainVerifyResult:
    """
    Verify the ledger, or the part of it containing the matching records.

    With no parameters, verifies everything. ``total_records`` counts the records
    checked, ``matched_records`` those that matched the filters.
    """
    conditions = []
    if from_timestamp:
        conditions.append(DecisionORM.decision_timestamp >= from_timestamp)
    if to_timestamp:
        conditions.append(DecisionORM.decision_timestamp <= to_timestamp)
    if agent_id:
        conditions.append(DecisionORM.agent_id == agent_id)
    if decision_type:
        conditions.append(DecisionORM.decision_type == decision_type)
    return await verify_matching(db, conditions)


@router.get("/decisions/{decision_id}/verify", response_model=ChainVerifyResult)
async def verify_single_record(
    decision_id: str,
    db: AsyncSession = Depends(get_db),
) -> ChainVerifyResult:
    """Verify one record and its link to the record before it."""
    result = await verify_matching(db, [DecisionORM.decision_id == decision_id])
    if not result.matched_records:
        raise HTTPException(status_code=404, detail=f"Decision {decision_id!r} not found")
    return result
