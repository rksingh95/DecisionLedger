"""
Fixtures that run the real server app, reached through the real SDK HTTP client.

Uses a temporary SQLite database by default. Set DAI_TEST_DATABASE_URL to run
against PostgreSQL, built by the migrations. That database is wiped before every
test, so its name must contain "test".
"""

from __future__ import annotations

import functools
import os
import subprocess
import sys

import httpx
import pytest
from sqlalchemy import make_url, text
from sqlalchemy.ext.asyncio import create_async_engine

import dai
from dai_server.db.session import close_engine, create_tables

ADMIN_KEY = "test-admin-key"


async def _reset_postgres(url: str) -> None:
    if "test" not in (make_url(url).database or ""):
        pytest.exit("DAI_TEST_DATABASE_URL is wiped by tests; its name must contain 'test'")
    engine = create_async_engine(url)
    async with engine.begin() as conn:
        await conn.execute(text("DROP SCHEMA public CASCADE"))
        await conn.execute(text("CREATE SCHEMA public"))
    await engine.dispose()
    subprocess.run(
        [sys.executable, "-m", "alembic", "upgrade", "head"], check=True, capture_output=True
    )


@pytest.fixture
async def server(tmp_path, monkeypatch):
    """The running app, as an httpx transport, on an empty ledger."""
    postgres = os.environ.get("DAI_TEST_DATABASE_URL")
    url = postgres or f"sqlite+aiosqlite:///{tmp_path}/server.db"
    monkeypatch.setenv("DAI_DATABASE_URL", url)
    monkeypatch.setenv("DAI_API_KEY", ADMIN_KEY)
    if postgres:
        await _reset_postgres(postgres)

    from dai_server.main import app

    await close_engine()
    await create_tables()
    yield httpx.ASGITransport(app=app)
    await close_engine()


@pytest.fixture
async def http(server):
    """Raw HTTP access with the admin key."""
    async with httpx.AsyncClient(
        transport=server,
        base_url="http://test",
        headers={"Authorization": f"Bearer {ADMIN_KEY}"},
    ) as client:
        yield client


@pytest.fixture
def sdk(server, monkeypatch):
    """Point the SDK at the server."""
    monkeypatch.setattr(
        "dai.client.httpx.AsyncClient", functools.partial(httpx.AsyncClient, transport=server)
    )
    dai.configure(
        backend="http",
        endpoint="http://test",
        api_key=ADMIN_KEY,
        on_error="raise_exception",
        max_retries=1,
        timeout_seconds=30,
    )
    return dai
