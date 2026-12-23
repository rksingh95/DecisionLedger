"""End-to-end tests: SDK → HTTP → server → database."""

from __future__ import annotations

import asyncio
import hashlib
from datetime import timedelta

import pytest
from sqlalchemy import delete, text, update
from sqlalchemy.exc import DBAPIError

from dai.exceptions import ClientError
from dai.models import DecisionRecord
from dai_server.db.models import ApiKeyORM, DecisionORM
from dai_server.db.session import get_engine, get_session_factory


def decision(sdk, agent: str = "agent-a", subject: str = "claim:1"):
    return (
        sdk.Decision.begin(agent_id=agent, decision_type="triage", subject_ref=subject)
        .with_policy("motor", "1.0.0")
        .with_authority("triage", "underwriting")
        .with_context(["doc:1"], ["claims-db"])
        .with_outcome("approved", 0.9)
    )


async def verify(http, **params) -> dict:
    response = await http.get("/verify", params=params)
    assert response.status_code == 200
    return response.json()


async def add_key(key: str, agent: str, roles: str) -> dict[str, str]:
    async with get_session_factory()() as session:
        session.add(
            ApiKeyORM(
                key_hash=hashlib.sha256(key.encode()).hexdigest(), agent_id=agent, roles=roles
            )
        )
        await session.commit()
    return {"Authorization": f"Bearer {key}"}


async def tamper(statement) -> None:
    """Change stored records the way a database administrator could."""
    async with get_engine().begin() as conn:
        if conn.dialect.name == "postgresql":
            await conn.execute(text("ALTER TABLE decisions DISABLE TRIGGER ALL"))
        await conn.execute(statement)


class TestAppend:
    async def test_concurrent_commits_are_all_recorded(self, sdk, http):
        results = await asyncio.gather(
            *(decision(sdk, subject=f"claim:{i}").commit() for i in range(40))
        )
        assert all(r.success for r in results)

        records = (await http.get("/decisions")).json()["records"]
        assert [r["sequence"] for r in records] == list(range(1, 41))
        assert (await verify(http))["valid"]

    async def test_overlapping_decisions_keep_the_chain_valid(self, sdk, http):
        first, second = decision(sdk), decision(sdk)
        await second.commit()
        await first.commit()
        await decision(sdk).commit()
        result = await verify(http)
        assert result["valid"] and result["total_records"] == 3

    async def test_retry_returns_the_original_record(self, sdk, http):
        create = decision(sdk)._build_create_request().model_dump(mode="json")
        responses = await asyncio.gather(*(http.post("/ingest", json=create) for _ in range(5)))
        assert {r.status_code for r in responses} == {200}
        assert len({r.json()["record_hash"] for r in responses}) == 1
        assert (await http.get("/decisions/latest-hash")).json()["sequence"] == 1

    async def test_reusing_an_id_for_other_content_is_rejected(self, sdk, http):
        create = decision(sdk)._build_create_request().model_dump(mode="json")
        await http.post("/ingest", json=create)
        response = await http.post("/ingest", json=create | {"outcome": "denied"})
        assert response.status_code == 409
        await decision(sdk).commit()
        assert (await verify(http))["total_records"] == 2

    async def test_decision_is_durable_before_the_response(self, sdk, http, monkeypatch):
        """If the database cannot commit, the caller must not be told it was recorded."""

        async def fail(self):
            raise RuntimeError("disk full")

        monkeypatch.setattr("sqlalchemy.ext.asyncio.AsyncSession.commit", fail)
        with pytest.raises(RuntimeError, match="disk full"):
            await http.post(
                "/ingest", json=decision(sdk)._build_create_request().model_dump(mode="json")
            )

    @pytest.mark.parametrize(
        "change",
        [
            {"record_hash": "0" * 64},
            {"evidence_refs": []},
            {"decision_timestamp": "2026-01-01T00:00:00"},
            {"agent_id": "x" * 256},
        ],
    )
    async def test_invalid_requests_are_rejected(self, sdk, http, change):
        create = decision(sdk)._build_create_request().model_dump(mode="json")
        assert (await http.post("/ingest", json=create | change)).status_code == 422


class TestQuery:
    async def test_pagination_covers_every_record_once(self, sdk, http):
        pending = [decision(sdk, subject=f"claim:{i}") for i in range(7)]
        for d in reversed(pending):  # commit order differs from ID and timestamp order
            await d.commit()

        seen, cursor = [], None
        while True:
            params = {"limit": 3} | ({"cursor": cursor} if cursor else {})
            page = (await http.get("/decisions", params=params)).json()
            seen += [r["sequence"] for r in page["records"]]
            cursor = page["cursor"]
            if not cursor:
                break
        assert seen == list(range(1, 8))


class TestVerify:
    @pytest.fixture
    async def records(self, sdk, http) -> list[DecisionRecord]:
        for i in range(6):
            await decision(sdk, agent=f"agent-{'ab'[i % 2]}", subject=f"claim:{i}").commit()
        page = (await http.get("/decisions")).json()
        return [DecisionRecord(**r) for r in page["records"]]

    async def test_time_window(self, http, records):
        result = await verify(
            http,
            from_timestamp=records[2].decision_timestamp.isoformat(),
            to_timestamp=records[4].decision_timestamp.isoformat(),
        )
        assert result["valid"]
        assert (result["total_records"], result["matched_records"]) == (3, 3)

    async def test_agent_filter_verifies_the_records_in_between(self, http, records):
        result = await verify(http, agent_id="agent-b")
        assert result["valid"]
        assert (result["total_records"], result["matched_records"]) == (5, 3)

    async def test_single_record(self, http, records):
        response = await http.get(f"/decisions/{records[3].decision_id}/verify")
        assert response.json()["valid"]
        assert (await http.get("/decisions/nope/verify")).status_code == 404

    async def test_empty_window(self, http, records):
        after = records[-1].decision_timestamp + timedelta(days=1)
        result = await verify(http, from_timestamp=after.isoformat())
        assert result["valid"] and result["total_records"] == 0

    async def test_altered_content_is_located(self, http, records):
        altered = records[2].model_copy(update={"outcome": "denied"})
        await tamper(
            update(DecisionORM)
            .where(DecisionORM.sequence == 3)
            .values(full_record_json=altered.model_dump_json(), outcome="denied")
        )
        result = await verify(http)
        assert not result["valid"]
        assert result["broken_at"] == records[2].decision_id

    @pytest.mark.parametrize("change", [{"agent_id": "someone-else"}, {"full_record_json": "{}"}])
    async def test_altered_columns_are_located(self, http, records, change):
        await tamper(update(DecisionORM).where(DecisionORM.sequence == 3).values(**change))
        result = await verify(http)
        assert not result["valid"]
        assert result["broken_at"] == records[2].decision_id

    @pytest.mark.parametrize("sequence", [1, 3, 6])
    async def test_deleted_record_is_detected(self, http, records, sequence):
        await tamper(delete(DecisionORM).where(DecisionORM.sequence == sequence))
        assert not (await verify(http))["valid"]
        # Even when the window asked about does not touch the gap.
        window = records[4].decision_timestamp.isoformat()
        assert not (await verify(http, from_timestamp=window, to_timestamp=window))["valid"]


class TestAuth:
    async def test_either_header_works(self, http):
        for headers in (
            {"X-API-Key": "test-admin-key"},
            {"Authorization": "Bearer test-admin-key"},
        ):
            http.headers.pop("Authorization", None)
            assert (await http.get("/decisions", headers=headers)).status_code == 200
        for headers in ({}, {"X-API-Key": "wrong"}):
            assert (await http.get("/decisions", headers=headers)).status_code == 401

    async def test_read_key_cannot_write(self, sdk, http):
        headers = await add_key("reader", "agent-a", "read")
        create = decision(sdk)._build_create_request().model_dump(mode="json")
        assert (await http.post("/ingest", json=create, headers=headers)).status_code == 403
        assert (await http.get("/decisions", headers=headers)).status_code == 200

    async def test_write_key_records_only_as_its_own_agent(self, sdk, http):
        headers = await add_key("writer", "agent-a", "write")
        own = decision(sdk, agent="agent-a")._build_create_request().model_dump(mode="json")
        other = decision(sdk, agent="agent-b")._build_create_request().model_dump(mode="json")
        assert (await http.post("/ingest", json=own, headers=headers)).status_code == 200
        assert (await http.post("/ingest", json=other, headers=headers)).status_code == 403
        for method, path in (
            ("GET", "/decisions"),
            ("GET", "/verify"),
            ("POST", "/export/article19"),
        ):
            response = await http.request(method, path, headers=headers)
            assert response.status_code == 403

    async def test_sdk_reports_the_rejection(self, sdk):
        await add_key("reader", "agent-a", "read")
        sdk.configure(api_key="reader")
        with pytest.raises(ClientError, match="write"):
            await decision(sdk).commit()


class TestExport:
    PERIOD = {"from_timestamp": "2020-01-01T00:00:00Z", "to_timestamp": "2100-01-01T00:00:00Z"}

    async def test_filtered_export_is_verified(self, sdk, http):
        for agent in ("agent-a", "agent-b", "agent-a"):
            await decision(sdk, agent=agent).commit()
        body = self.PERIOD | {"agent_ids": ["agent-a"]}
        report = (await http.post("/export/article19", json=body)).json()
        assert report["total_decisions"] == 2
        assert report["chain_integrity_valid"] is True
        assert report["chain_records_verified"] == 3

    async def test_skipped_verification_is_not_reported_as_verified(self, sdk, http):
        await decision(sdk).commit()
        body = self.PERIOD | {"include_chain_proof": False}
        report = (await http.post("/export/article19", json=body)).json()
        assert report["chain_integrity_valid"] is None
        text_report = await http.post("/export/article19?format=text", json=body)
        assert "NOT VERIFIED" in text_report.text

    @pytest.mark.parametrize("proof", [True, False])
    async def test_pdf(self, sdk, http, proof):
        await decision(sdk).commit()
        body = self.PERIOD | {"include_chain_proof": proof}
        response = await http.post("/export/article19?format=pdf", json=body)
        assert response.content.startswith(b"%PDF")


class TestPostgresAppendOnly:
    @pytest.mark.parametrize(
        "sql", ["UPDATE decisions SET outcome = 'x'", "DELETE FROM decisions", "TRUNCATE decisions"]
    )
    async def test_changes_are_refused(self, sdk, http, sql):
        if get_engine().dialect.name != "postgresql":
            pytest.skip("enforced by a PostgreSQL trigger")
        await decision(sdk).commit()
        with pytest.raises(DBAPIError, match="append-only"):
            async with get_engine().begin() as conn:
                await conn.execute(text(sql))
        assert (await verify(http))["valid"]


async def test_metrics_count_requests(sdk, http):
    await decision(sdk).commit()
    assert 'handler="/ingest"' in (await http.get("/metrics")).text
