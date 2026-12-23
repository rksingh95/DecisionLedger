"""
DAI Server — POST /ingest route
================================

Accepts a decision and appends it to the ledger. The server assigns the
sequence number, commit time and hashes; callers cannot supply them.

``decision_id`` is an idempotency key. Repeating a request returns the original
record. Reusing an ID for different content is rejected with 409 and logged,
since it means either a client bug or an attempt to replace a record.
"""

import logging

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy.ext.asyncio import AsyncSession

from dai.models import DecisionRecordCreate
from dai_server.auth import Caller, RequireWrite
from dai_server.client_models import CommitResponse
from dai_server.db.session import get_db
from dai_server.ledger import DecisionConflictError, append_decision

router = APIRouter()
logger = logging.getLogger("dai_server.ingest")


@router.post("/ingest", response_model=CommitResponse, tags=["Ingest"])
async def ingest_record(
    create: DecisionRecordCreate,
    db: AsyncSession = Depends(get_db),
    caller: Caller = RequireWrite,
) -> CommitResponse:
    """Record a decision. Requires the ``write`` role and the caller's own agent_id."""
    if create.agent_id != caller.agent_id and not caller.has_role("admin"):
        raise HTTPException(
            status_code=403,
            detail=f"This API key can only record decisions for agent {caller.agent_id!r}.",
        )

    try:
        record = await append_decision(db, create)
    except DecisionConflictError as exc:
        logger.warning(
            "Rejected conflicting decision_id=%s from caller=%s",
            create.decision_id,
            caller.agent_id,
        )
        raise HTTPException(
            status_code=409,
            detail=f"Decision {create.decision_id!r} is already recorded with different content.",
        ) from exc

    logger.info(
        "Recorded decision_id=%s sequence=%d agent=%s type=%s",
        record.decision_id,
        record.sequence,
        record.agent_id,
        record.decision_type,
    )
    return CommitResponse(
        decision_id=record.decision_id,
        sequence=record.sequence,
        record_hash=record.record_hash,
        record=record,
    )
