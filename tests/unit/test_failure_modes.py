import asyncio

import pytest

from dai.authority.failure_modes import FailureMode, FailureSeverity
from dai.builder import Decision
from dai.client import CommitResult, get_client
from dai.models import ExceptionType, QueryFilter


@pytest.mark.asyncio
async def test_exception_produces_failure_record():
    d = Decision.begin("agent", "test", "subj")
    d.with_failure_mode(
        FailureMode(code="ERR_1", severity=FailureSeverity.error, description="Test error")
    )
    assert d._failure_mode.code == "ERR_1"


def test_fallback_recorded():
    # Context manager should record fallback on exception
    with pytest.raises(ValueError), Decision.begin_sync("agent", "test", "subj") as d:
        d.with_policy("policy", "1.0.0")
        d.with_authority("scope", "source")
        d.with_context(["evidence"], ["data"])
        raise ValueError("Something went wrong")

    assert d._outcome == "escalated"
    assert d._exception_applied is True
    assert d._exception_type == ExceptionType.conservative_fallback


def test_retries_preserved():
    fm = FailureMode(
        code="TIMEOUT", severity="warning", description="Timeout", traceback="Traceback details..."
    )
    assert fm.traceback == "Traceback details..."


@pytest.mark.parametrize("steps", range(5))
def test_crash_at_any_point_is_recorded(dai_config_sqlite, steps):
    """However little the agent supplied before crashing, a record is committed."""
    setup = [
        lambda d: d.with_policy("policy", "1.0.0"),
        lambda d: d.with_authority("scope", "source"),
        lambda d: d.with_context(["evidence"], ["data"]),
        lambda d: d.with_outcome("approved", 0.9),
    ]
    with pytest.raises(ValueError), Decision.begin_sync("agent", "test", "subj") as d:
        for step in setup[:steps]:
            step(d)
        raise ValueError("customer jane@example.com not found")

    records = asyncio.run(get_client().query(QueryFilter()))
    assert len(records) == 1
    record = records[0]
    assert record.outcome == "escalated"
    assert record.failure_mode.description == "Decision interrupted by ValueError"
    assert "jane" not in record.model_dump_json()
    assert record.policy_id == ("policy" if steps >= 1 else "unspecified")
    assert record.context_completeness == ("full" if steps >= 3 else "degraded")
    assert record.metadata == ({"outcome_before_failure": "approved"} if steps == 4 else {})


async def test_failed_commit_can_be_retried(mocker):
    client = mocker.AsyncMock()
    client.commit.side_effect = [CommitResult(success=False), CommitResult(success=True)]
    mocker.patch("dai.builder.get_client", return_value=client)
    d = (
        Decision.begin("agent", "test", "subj")
        .with_policy("p", "1.0.0")
        .with_authority("scope", "source")
        .with_context(["e"], ["d"])
        .with_outcome("approved", 0.9)
    )

    assert not (await d.commit()).success
    assert (await d.commit()).success
    first, second = (call.args[0] for call in client.commit.call_args_list)
    assert first.decision_id == second.decision_id
