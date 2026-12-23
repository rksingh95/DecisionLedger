"""
DAI Server — Authentication and roles
======================================

Every request carries an API key, as ``Authorization: Bearer <key>`` or
``X-API-Key: <key>``. A key belongs to one agent and holds comma-separated roles:

- ``write`` — record decisions as that agent
- ``read``  — query, verify and export the ledger
- ``admin`` — everything, on behalf of any agent
"""

import hashlib
import hmac
import os
from collections.abc import Callable
from dataclasses import dataclass

from fastapi import Depends, HTTPException, Request

from dai_server.db.models import ApiKeyORM
from dai_server.db.session import get_session_factory


@dataclass(frozen=True)
class Caller:
    agent_id: str
    roles: frozenset[str]

    def has_role(self, role: str) -> bool:
        return role in self.roles or "admin" in self.roles


def _api_key_from(request: Request) -> str | None:
    scheme, _, token = request.headers.get("Authorization", "").partition(" ")
    if scheme.lower() == "bearer" and token:
        return token
    return request.headers.get("X-API-Key")


async def authenticate(request: Request) -> Caller | None:
    """Return who is calling, or None if the key is missing or unknown."""
    key = _api_key_from(request)
    if not key:
        return None

    # The bootstrap key from the environment has full access.
    env_key = os.environ.get("DAI_API_KEY")
    if env_key and hmac.compare_digest(key.encode(), env_key.encode()):
        return Caller("bootstrap_admin", frozenset({"admin"}))

    async with get_session_factory()() as session:
        row = await session.get(ApiKeyORM, hashlib.sha256(key.encode()).hexdigest())
    if row is None:
        return None
    return Caller(row.agent_id, frozenset(r.strip() for r in row.roles.split(",")))


def require_role(role: str) -> Callable[[Request], Caller]:
    """Dependency that rejects callers without ``role``. Returns the caller."""

    def check(request: Request) -> Caller:
        caller: Caller = request.state.caller
        if not caller.has_role(role):
            raise HTTPException(status_code=403, detail=f"This API key lacks the {role!r} role.")
        return caller

    return check


RequireRead = Depends(require_role("read"))
RequireWrite = Depends(require_role("write"))
