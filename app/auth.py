"""REST API authentication and read authorization (FR-24, NFR-3, AC-19, AC-22).

Every API route except ``/webhook`` and ``/health`` needs ``Authorization:
Bearer <GitLab token>`` (OAuth or personal). The token is checked against the
user's own ``GET /api/v4/user``; an invalid or missing one is 401. The token is
only forwarded to GitLab: it is never logged, stored or written to
``agent_events`` (the ``gitlab.call`` event records path and status only).

Project access is read with the bot client (:meth:`GitLab.access_level`,
inherited membership included). Reading a review needs Reporter (20) or higher.
"""

from __future__ import annotations

import time
from dataclasses import dataclass, field

import httpx
from fastapi import HTTPException, Request

from app.events import record_event
from app.gitlab import GitLab

REPORTER = 20


@dataclass
class User:
    """The caller; ``levels`` memoises access levels for this one request."""

    username: str
    gitlab: GitLab
    levels: dict[int, int] = field(default_factory=dict)

    async def level(self, project_id: int) -> int:
        if project_id not in self.levels:
            self.levels[project_id] = await self.gitlab.access_level(project_id, self.username)
        return self.levels[project_id]

    async def can_read(self, project_id: int) -> bool:
        return await self.level(project_id) >= REPORTER


async def current_user(request: Request) -> User:
    """FastAPI dependency: the GitLab user behind the Bearer token, or 401."""
    scheme, _, token = request.headers.get("authorization", "").partition(" ")
    if scheme.lower() != "bearer" or not token.strip():
        raise HTTPException(401, "missing Bearer token", {"WWW-Authenticate": "Bearer"})
    state = request.app.state
    started = time.monotonic()
    try:
        response = await state.auth_http.get("/user", headers={"Authorization": f"Bearer {token.strip()}"})
        status = response.status_code
    except httpx.TransportError as exc:
        response, status = None, None
        outcome = f"error: {type(exc).__name__}"
    else:
        outcome = "ok" if response.is_success else f"error: HTTP {status}"
    await record_event(state.pool, project="gitlab", type="gitlab.call", agent="api",
                       latency_ms=round((time.monotonic() - started) * 1000),
                       outcome=f"GET /user {outcome}")
    if response is None or status >= 500:
        raise HTTPException(503, "GitLab unavailable")
    if not response.is_success:
        raise HTTPException(401, "invalid token", {"WWW-Authenticate": "Bearer"})
    return User(response.json()["username"], state.gitlab)
