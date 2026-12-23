"""DAI server shared response models."""

from pydantic import BaseModel

from dai.models import DecisionRecord


class CommitResponse(BaseModel):
    """Receipt for a recorded decision, including the record exactly as stored."""

    success: bool = True
    decision_id: str
    sequence: int
    record_hash: str
    record: DecisionRecord
