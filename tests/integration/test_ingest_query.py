"""Integration tests for ingest and query using SQLite backend."""

from __future__ import annotations

from datetime import UTC, datetime

from dai.client import SQLiteDAIClient
from dai.models import AgentType, ContextCompleteness, DecisionRecordCreate, QueryFilter


def _make_create(**kwargs) -> DecisionRecordCreate:
    now = datetime.now(UTC)
    defaults = dict(
        agent_id="agent-a",
        agent_type=AgentType.autonomous,
        model_version="test-model",
        authorized_scope="test",
        delegation_source="test",
        decision_type="claims_triage",
        subject_ref="claim:001",
        policy_id="test-policy",
        policy_version="1.0.0",
        policy_snapshot_at=now,
        outcome="approved",
        confidence=0.9,
        evidence_refs=["doc:001"],
        data_sources_accessed=["test-db"],
        context_completeness=ContextCompleteness.full,
    )
    defaults.update(kwargs)
    return DecisionRecordCreate(**defaults)


class TestIngestQuery:
    async def test_full_round_trip(self, tmp_path):
        client = SQLiteDAIClient(str(tmp_path / "test.db"))
        create = _make_create()
        result = await client.commit(create)
        assert result.success

        fetched = await client.query(QueryFilter(decision_id=result.decision_id))
        assert len(fetched) == 1
        assert fetched[0].decision_id == result.decision_id
        assert fetched[0].outcome == "approved"
        assert fetched[0].record_hash == result.record_hash

    async def test_query_by_agent_id(self, tmp_path):
        client = SQLiteDAIClient(str(tmp_path / "test.db"))
        for i in range(5):
            r = _make_create(agent_id="agent-a", subject_ref=f"claim:{i}")
            await client.commit(r)
        for i in range(5):
            r = _make_create(agent_id="agent-b", subject_ref=f"claim:{i + 5}")
            await client.commit(r)

        results_a = await client.query(QueryFilter(agent_id="agent-a", limit=100))
        results_b = await client.query(QueryFilter(agent_id="agent-b", limit=100))
        assert len(results_a) == 5
        assert len(results_b) == 5

    async def test_query_by_outcome(self, tmp_path):
        client = SQLiteDAIClient(str(tmp_path / "test.db"))
        outcomes = ["approved", "denied", "escalated"]
        for outcome in outcomes:
            r = _make_create(outcome=outcome, subject_ref=f"claim:{outcome}")
            await client.commit(r)

        denied = await client.query(QueryFilter(outcome="denied", limit=100))
        assert len(denied) == 1
        assert denied[0].outcome == "denied"

    async def test_exception_decision_round_trip(self, tmp_path):
        client = SQLiteDAIClient(str(tmp_path / "test.db"))
        from dai.models import ExceptionType

        create = _make_create(
            exception_applied=True,
            exception_type=ExceptionType.conservative_fallback,
        )
        await client.commit(create)

        results = await client.query(QueryFilter(exception_applied=True, limit=100))
        assert len(results) == 1
        assert results[0].exception_applied is True

    async def test_cursor_pagination(self, tmp_path):
        client = SQLiteDAIClient(str(tmp_path / "test.db"))
        all_ids = []
        for i in range(25):
            r = _make_create(subject_ref=f"claim:{i:03d}")
            all_ids.append((await client.commit(r)).decision_id)

        # Page 1
        page1 = await client.query(QueryFilter(limit=10))
        assert len(page1) == 10

        # Page 2
        page2 = await client.query(QueryFilter(limit=10, cursor=page1[-1].decision_id))
        # Page 3
        page3 = await client.query(QueryFilter(limit=10, cursor=page2[-1].decision_id))

        all_fetched = {r.decision_id for r in page1 + page2 + page3}
        assert len(all_fetched) == 25  # No duplicates, all covered

    async def test_idempotent_commit(self, tmp_path):
        client = SQLiteDAIClient(str(tmp_path / "test.db"))
        create = _make_create(decision_id="retry-1")

        r1 = await client.commit(create)
        r2 = await client.commit(create)  # Same record again

        assert r1.success
        assert r2.success

        all_records = await client.query(QueryFilter(limit=100))
        assert len(all_records) == 1  # Only stored once
