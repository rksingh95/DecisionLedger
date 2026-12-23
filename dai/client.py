"""
DAI Client Layer
================

Three transport backends behind a unified async interface.

    from dai.client import get_client
    client = get_client()
    result = await client.commit(create_request)

The ledger behind the client assigns sequence, previous_hash and record_hash.
Clients never compute them: only the ledger knows what the latest record is.
"""

import asyncio
import logging
import time
from abc import ABC, abstractmethod
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

import httpx

from dai.config import BackendType, ErrorPolicy, get_config
from dai.exceptions import ClientError
from dai.hash_chain import prepare_record_for_commit
from dai.hash_chain import verify_chain as verify_records
from dai.models import (
    GENESIS_HASH,
    ChainVerifyResult,
    DecisionRecord,
    DecisionRecordCreate,
    QueryFilter,
)

logger = logging.getLogger("dai.client")


@dataclass
class CommitResult:
    """Result of committing a decision record."""

    success: bool
    decision_id: str | None = None
    record_hash: str | None = None
    error: str | None = None
    latency_ms: float = 0.0


class BaseDAIClient(ABC):
    @abstractmethod
    async def commit(self, create: DecisionRecordCreate) -> CommitResult: ...
    @abstractmethod
    async def query(self, filters: QueryFilter) -> list[DecisionRecord]: ...
    @abstractmethod
    async def verify_chain(self, from_ts: datetime, to_ts: datetime) -> ChainVerifyResult: ...


class HTTPDAIClient(BaseDAIClient):
    """Sends records to the DAI server via HTTP with retry."""

    def __init__(self) -> None:
        self._config = get_config()

    def _get_api_key(self) -> str:
        return self._config.api_key

    def _headers(self) -> dict[str, str]:
        return {
            "Authorization": f"Bearer {self._get_api_key()}",
            "Content-Type": "application/json",
        }

    async def _request(
        self,
        method: str,
        url: str,
        *,
        content: str | None = None,
        params: dict[str, Any] | None = None,
    ) -> httpx.Response:
        last_err: Exception | None = None
        async with httpx.AsyncClient(timeout=self._config.timeout_seconds) as client:
            for attempt in range(self._config.max_retries):
                try:
                    resp = await client.request(
                        method, url, headers=self._headers(), content=content, params=params
                    )
                    resp.raise_for_status()
                    return resp
                except Exception as exc:
                    last_err = exc
                    if isinstance(exc, httpx.HTTPStatusError):
                        status = exc.response.status_code
                        if 400 <= status < 500 and status not in (408, 429):
                            # The server rejected the request; repeating it cannot help.
                            raise ClientError(
                                f"{method} {url} rejected with HTTP {status}: "
                                f"{str(exc.response.text)[:500]}",
                                status_code=status,
                            ) from exc
                    if attempt < self._config.max_retries - 1:
                        await asyncio.sleep(self._config.retry_backoff_seconds * (2**attempt))
        raise ClientError(
            f"Request to {url} failed after {self._config.max_retries} attempts: {last_err}"
        )

    async def commit(self, create: DecisionRecordCreate) -> CommitResult:
        t0 = time.monotonic()
        url = f"{self._config.endpoint}/ingest"
        try:
            resp = await self._request("POST", url, content=create.model_dump_json())
            data = resp.json()
            if self._config.emit_opentelemetry_spans:
                try:
                    from dai.integrations.opentelemetry import emit_decision_span

                    emit_decision_span(DecisionRecord(**data["record"]))
                except Exception:
                    pass
            return CommitResult(
                success=True,
                decision_id=data.get("decision_id"),
                record_hash=data.get("record_hash"),
                latency_ms=(time.monotonic() - t0) * 1000,
            )
        except Exception as exc:
            latency_ms = (time.monotonic() - t0) * 1000
            logger.error("DAI commit failed: %s", exc)
            if self._config.on_error == ErrorPolicy.raise_exception:
                raise
            return CommitResult(success=False, error=str(exc), latency_ms=latency_ms)

    async def query(self, filters: QueryFilter) -> list[DecisionRecord]:
        url = f"{self._config.endpoint}/decisions"
        params: dict[str, Any] = {"limit": filters.limit}
        if filters.decision_id:
            params["decision_id"] = filters.decision_id
        if filters.agent_id:
            params["agent_id"] = filters.agent_id
        if filters.decision_type:
            params["decision_type"] = filters.decision_type
        if filters.from_timestamp:
            params["from_timestamp"] = filters.from_timestamp.isoformat()
        if filters.to_timestamp:
            params["to_timestamp"] = filters.to_timestamp.isoformat()
        if filters.outcome:
            params["outcome"] = filters.outcome
        if filters.exception_applied is not None:
            params["exception_applied"] = str(filters.exception_applied).lower()
        if filters.override_applied is not None:
            params["override_applied"] = str(filters.override_applied).lower()
        if filters.cursor:
            params["cursor"] = filters.cursor
        try:
            resp = await self._request("GET", url, params=params)
            return [DecisionRecord(**r) for r in resp.json().get("records", [])]
        except Exception as exc:
            logger.error("DAI query failed: %s", exc)
            if self._config.on_error == ErrorPolicy.raise_exception:
                raise
            return []

    async def verify_chain(self, from_ts: datetime, to_ts: datetime) -> ChainVerifyResult:
        url = f"{self._config.endpoint}/verify"
        params = {"from_timestamp": from_ts.isoformat(), "to_timestamp": to_ts.isoformat()}
        try:
            resp = await self._request("GET", url, params=params)
            return ChainVerifyResult(**resp.json())
        except Exception as exc:
            logger.error("DAI verify failed: %s", exc)
            if self._config.on_error == ErrorPolicy.raise_exception:
                raise
            return ChainVerifyResult(
                valid=False, total_records=0, verified_at=datetime.now(UTC), message=str(exc)
            )


class SQLiteDAIClient(BaseDAIClient):
    """Stores records in a local SQLite database. Good for dev/testing."""

    _CREATE_TABLE = """
        CREATE TABLE IF NOT EXISTS decisions (
            sequence INTEGER PRIMARY KEY,
            decision_id TEXT NOT NULL UNIQUE,
            record_hash TEXT NOT NULL UNIQUE,
            decision_timestamp TEXT NOT NULL,
            decision_type TEXT NOT NULL,
            agent_id TEXT NOT NULL,
            full_record TEXT NOT NULL
        )
    """

    def __init__(self, db_path: str) -> None:
        self._db_path = db_path

    def _connect(self) -> Any:
        import aiosqlite

        # isolation_level=None: we issue BEGIN/COMMIT ourselves.
        return aiosqlite.connect(self._db_path, timeout=30, isolation_level=None)

    async def commit(self, create: DecisionRecordCreate) -> CommitResult:
        t0 = time.monotonic()
        try:
            async with self._connect() as db:
                await db.execute(self._CREATE_TABLE)
                # Take the write lock before reading the latest record, so that no
                # other writer can chain onto the same one.
                await db.execute("BEGIN IMMEDIATE")
                record = await self._append(db, create)
                await db.execute("COMMIT")
            return CommitResult(
                success=True,
                decision_id=record.decision_id,
                record_hash=record.record_hash,
                latency_ms=(time.monotonic() - t0) * 1000,
            )
        except Exception as exc:
            latency_ms = (time.monotonic() - t0) * 1000
            logger.error("SQLite commit failed: %s", exc)
            if get_config().on_error == ErrorPolicy.raise_exception:
                raise
            return CommitResult(success=False, error=str(exc), latency_ms=latency_ms)

    @staticmethod
    async def _append(db: Any, create: DecisionRecordCreate) -> DecisionRecord:
        if create.decision_id:
            async with db.execute(
                "SELECT full_record FROM decisions WHERE decision_id = ?", (create.decision_id,)
            ) as cursor:
                row = await cursor.fetchone()
            if row:
                existing = DecisionRecord.model_validate_json(row[0])
                if not existing.matches_request(create):
                    raise ClientError(
                        f"Decision {create.decision_id!r} already exists with different content"
                    )
                return existing

        async with db.execute(
            "SELECT sequence, record_hash FROM decisions ORDER BY sequence DESC LIMIT 1"
        ) as cursor:
            latest = await cursor.fetchone()
        sequence, previous_hash = latest or (0, GENESIS_HASH)
        record = prepare_record_for_commit(create, previous_hash, sequence=sequence + 1)
        await db.execute(
            "INSERT INTO decisions (sequence, decision_id, record_hash, decision_timestamp, "
            "decision_type, agent_id, full_record) VALUES (?, ?, ?, ?, ?, ?, ?)",
            (
                record.sequence,
                record.decision_id,
                record.record_hash,
                record.decision_timestamp.isoformat(timespec="microseconds"),
                record.decision_type,
                record.agent_id,
                record.model_dump_json(),
            ),
        )
        return record

    async def query(self, filters: QueryFilter) -> list[DecisionRecord]:
        clauses: list[str] = []
        params: list[Any] = []

        def where(clause: str, value: Any) -> None:
            if value is not None:
                clauses.append(clause)
                params.append(value)

        where("decision_id = ?", filters.decision_id)
        where("agent_id = ?", filters.agent_id)
        where("decision_type = ?", filters.decision_type)
        where("decision_timestamp >= ?", _sqlite_ts(filters.from_timestamp))
        where("decision_timestamp <= ?", _sqlite_ts(filters.to_timestamp))
        where("json_extract(full_record, '$.outcome') = ?", filters.outcome)
        where("json_extract(full_record, '$.exception_applied') = ?", filters.exception_applied)
        where("json_extract(full_record, '$.override_applied') = ?", filters.override_applied)
        where("sequence > (SELECT sequence FROM decisions WHERE decision_id = ?)", filters.cursor)
        condition = " AND ".join(clauses) or "1"
        params.append(filters.limit)

        try:
            async with self._connect() as db:
                await db.execute(self._CREATE_TABLE)
                return await self._fetch(db, f"{condition} ORDER BY sequence LIMIT ?", params)
        except Exception as exc:
            logger.error("SQLite query failed: %s", exc)
            if get_config().on_error == ErrorPolicy.raise_exception:
                raise
            return []

    @staticmethod
    async def _fetch(db: Any, condition: str, params: list[Any]) -> list[DecisionRecord]:
        sql = f"SELECT full_record FROM decisions WHERE {condition}"
        async with db.execute(sql, params) as cursor:
            return [DecisionRecord.model_validate_json(row[0]) for row in await cursor.fetchall()]

    async def verify_chain(self, from_ts: datetime, to_ts: datetime) -> ChainVerifyResult:
        """Verify every record from the first to the last one inside the time window."""
        async with self._connect() as db:
            await db.execute(self._CREATE_TABLE)
            async with db.execute(
                "SELECT MIN(sequence), MAX(sequence), COUNT(*) FROM decisions "
                "WHERE decision_timestamp BETWEEN ? AND ?",
                (_sqlite_ts(from_ts), _sqlite_ts(to_ts)),
            ) as cursor:
                first, last, matched = await cursor.fetchone()
            if not matched:
                return verify_records([])
            # Include the record before the window: its hash anchors the first one.
            records = await self._fetch(
                db, "sequence BETWEEN ? AND ? ORDER BY sequence", [first - 1, last]
            )
        anchor = GENESIS_HASH
        if records[0].sequence == first - 1:
            anchor = records.pop(0).record_hash
        result = verify_records(records, anchor_hash=anchor, first_sequence=first)
        return result.model_copy(update={"matched_records": matched})


def _sqlite_ts(value: datetime | None) -> str | None:
    """Format a timestamp so that string comparison matches time order."""
    if value is None:
        return None
    return value.astimezone(UTC).isoformat(timespec="microseconds")


class NoopDAIClient(BaseDAIClient):
    """Discards all records silently. Used for testing."""

    async def commit(self, create: DecisionRecordCreate) -> CommitResult:
        return CommitResult(success=True, decision_id=create.decision_id)

    async def query(self, filters: QueryFilter) -> list[DecisionRecord]:
        return []

    async def verify_chain(self, from_ts: datetime, to_ts: datetime) -> ChainVerifyResult:
        return ChainVerifyResult(
            valid=True, total_records=0, verified_at=datetime.now(UTC), message="Noop client."
        )


_client_cache: dict[BackendType, BaseDAIClient] = {}


def get_client(config: Any = None) -> BaseDAIClient:
    """Return the appropriate DAI client for the current configuration."""
    from dai.config import get_config as _gc

    cfg = config or _gc()
    if cfg.backend not in _client_cache:
        if cfg.backend == BackendType.http:
            _client_cache[cfg.backend] = HTTPDAIClient()
        elif cfg.backend == BackendType.sqlite:
            _client_cache[cfg.backend] = SQLiteDAIClient(cfg.sqlite_path)
        else:
            _client_cache[cfg.backend] = NoopDAIClient()
    return _client_cache[cfg.backend]


def reset_client_cache() -> None:
    """Clear the client cache. Used in tests."""
    global _client_cache
    _client_cache = {}
