"""FastAPI app: ``GET /health``, the GitLab ``POST /webhook`` (FR-1..FR-5, NFR-1)
and the read API (FR-15, FR-21, FR-24, FR-31).

The webhook verifies the signature before anything else, routes the event,
records the ``webhook-id`` with ``SET NX`` (7 days) and enqueues one ARQ job.
If enqueuing fails the id is deleted again and the response is 503, so GitLab's
retry is processed. Nothing slow happens here: the review runs in the worker.

Manual check::

    docker compose up -d db redis
    uv run fastapi dev app/api.py
    uv run python -m app.webhook send tests/fixtures/mr_open.json   # HTTP 200
    docker compose exec redis redis-cli ZRANGE arq:queue 0 -1       # the job

Read API (every route needs ``Authorization: Bearer <GitLab token>``, app.auth)::

    open http://localhost:8000/docs                                  # Swagger UI
    curl -H "Authorization: Bearer $MY_TOKEN" 'localhost:8000/reviews?state=pending_approval'
    curl -H "Authorization: Bearer $MY_TOKEN" localhost:8000/reviews/1          # findings, cost
    curl -H "Authorization: Bearer $MY_TOKEN" localhost:8000/reviews/1/events   # in time order
    curl -H "Authorization: Bearer $MY_TOKEN" localhost:8000/costs
    curl -i localhost:8000/reviews                                   # 401
"""

from __future__ import annotations

import json
import logging
from collections.abc import AsyncGenerator
from contextlib import AsyncExitStack, asynccontextmanager
from typing import Annotated, Any, Protocol

import asyncpg
import httpx
from arq import create_pool
from arq.connections import RedisSettings
from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse

from app.auth import User, current_user
from app.config import Settings, load_settings
from app.db import prepare_database
from app.events import events_for_review, today_spend
from app.gitlab import GitLab
from app.webhook import InvalidSignature, route, signing_key, verify_signature

log = logging.getLogger(__name__)
WEBHOOK_ID_TTL_SECONDS = 7 * 24 * 3600
RETENTION_DAYS = 7
Auth = Annotated[User, Depends(current_user)]


class Queue(Protocol):
    """The slice of ``arq.ArqRedis`` the webhook uses; tests pass an in-memory fake."""

    async def set(self, name: str, value: Any, *, ex: int | None = None, nx: bool = False) -> Any: ...
    async def delete(self, *names: str) -> Any: ...
    async def enqueue_job(self, function: str, *args: Any, **kwargs: Any) -> Any: ...


def create_app(settings: Settings | None = None, queue: Queue | None = None,
               pool: asyncpg.Pool | None = None,
               transport: httpx.AsyncBaseTransport | None = None) -> FastAPI:
    """The app. Tests inject ``queue`` (and ``pool``/``transport`` for the read API);
    otherwise startup makes the worker's checks (FR-25, FR-29) and opens Redis and
    the database itself."""

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncGenerator[None]:
        app.state.settings = s = settings or load_settings()  # unpriced model: ConfigError
        # Fail at startup, not on the first delivery, if the signing token is malformed.
        app.state.signing_key = signing_key(s.gitlab_webhook_secret.get_secret_value())
        async with AsyncExitStack() as stack:
            app.state.queue, app.state.pool = queue, pool
            if queue is None:
                await prepare_database(s)  # schema + vector size, as the worker does
                app.state.pool = await stack.enter_async_context(
                    asyncpg.create_pool(s.database_url.get_secret_value(), min_size=1, max_size=10))
                app.state.queue = await create_pool(RedisSettings.from_dsn(s.redis_url))
                stack.push_async_callback(app.state.queue.aclose)
            app.state.gitlab = await stack.enter_async_context(
                GitLab(s, app.state.pool, transport=transport))
            app.state.auth_http = await stack.enter_async_context(
                httpx.AsyncClient(base_url=f"{s.gitlab_url}/api/v4", timeout=10, transport=transport))
            yield

    app = FastAPI(title="ai-pr-review-agent", lifespan=lifespan)

    @app.get("/health")
    async def health() -> dict[str, str]:
        return {"status": "ok"}

    @app.post("/webhook")
    async def webhook(request: Request) -> JSONResponse:
        """One GitLab delivery -> at most one ARQ job. Steps 1-5 below, in order.

        What GitLab sends (Merge Request Hook, abbreviated)::

            POST /webhook
            webhook-id: msg_2KWPBgLlAfxdpx2AI54pPJ85f4W     # same on every GitLab retry
            webhook-timestamp: 1765530000                   # unix seconds
            webhook-signature: v1,K5oZfzN95Z9UVu1EsfQmfVNQhnkZ2pj9o9NDN/H/pI4=
            X-Gitlab-Event: Merge Request Hook              # NOT signed, so never trusted

            {"object_kind": "merge_request",
             "project": {"id": 123, "path_with_namespace": "group/project",
                         "default_branch": "main"},
             "object_attributes": {"iid": 17, "action": "open", "draft": false,
                                   "last_commit": {"id": "a1b2c3d4..."}}}

        Responses, one per outcome::

            401 {"detail": "invalid signature"}           # step 1
            400 {"detail": "body is not JSON"}            # step 2
            200 {"status": "ignored", "reason": "..."}    # step 3
            200 {"status": "duplicate"}                   # step 4
            503 {"detail": "queue unavailable"}           # step 4 or 5, GitLab retries
            200 {"status": "enqueued", "job": "review"}   # step 5
        """
        state = request.app.state
        # The raw bytes: the signature covers the body exactly as sent, so it is
        # verified before any JSON parsing.
        body = await request.body()

        # 1. Trust gate (FR-2). Recomputes HMAC-SHA256 over
        #    "msg_2KWP...85f4W.1765530000.{raw body}" with the decoded whsec_ key
        #    and compares it with every "v1,..." in webhook-signature.
        #    Rejected: missing header, wrong signature, body changed after signing,
        #    timestamp more than WEBHOOK_TOLERANCE_SECONDS (300) from now, or only
        #    the legacy "X-Gitlab-Token: ..." header.
        #    -> webhook_id = "msg_2KWPBgLlAfxdpx2AI54pPJ85f4W"
        try:
            webhook_id = verify_signature(
                request.headers, body, state.signing_key, state.settings.webhook_tolerance_seconds
            )
        except InvalidSignature as exc:
            log.info("webhook rejected: %s", exc)
            return JSONResponse({"detail": "invalid signature"}, status_code=401)

        # 2. Parse. Only after the signature passed, so junk from strangers is
        #    never parsed.
        try:
            payload = json.loads(body)
        except ValueError:
            return JSONResponse({"detail": "body is not JSON"}, status_code=400)
        if not isinstance(payload, dict):
            return JSONResponse({"detail": "body is not a JSON object"}, status_code=400)

        # 3. Route (FR-1, FR-3): which job, if any. Examples:
        #    MR action "open"/"reopen"                -> review
        #    MR "update" with "oldrev" (new commits)  -> review
        #    MR "update", changes.draft true -> false -> review (marked ready)
        #    MR "update" without oldrev (title edit)  -> ignored
        #    draft MR, any action                     -> ignored
        #    push to any branch                       -> ignored (no RAG phase yet)
        #    project not on GITLAB_PROJECT_ALLOWLIST  -> ignored
        #    For the MR above:
        #    decision.job = "review"
        #    decision.kwargs = {"project_id": 123, "project_path": "group/project",
        #                       "mr_iid": 17, "head_sha": "a1b2c3d4..."}
        #    Ignored events still get 200, otherwise GitLab would keep retrying them.
        decision = route(payload, state.settings.gitlab_project_allowlist)
        if decision.job is None:
            return JSONResponse({"status": "ignored", "reason": decision.reason})

        # 4. Delivery idempotency (FR-5). Atomic in Redis:
        #    SET webhook:msg_2KWPBgLlAfxdpx2AI54pPJ85f4W 1 EX 604800 NX
        #    First delivery: OK -> continue. GitLab retry with the same webhook-id:
        #    nil -> 200 "duplicate", nothing enqueued.
        key = f"webhook:{webhook_id}"
        try:
            if not await state.queue.set(key, 1, ex=WEBHOOK_ID_TTL_SECONDS, nx=True):
                return JSONResponse({"status": "duplicate"})
        except Exception:
            log.exception("webhook-id could not be recorded")
            return JSONResponse({"detail": "queue unavailable"}, status_code=503)

        # 5. Enqueue (FR-4) and answer at once; the worker does the slow part.
        #    Equivalent call: enqueue_job("review", project_id=123,
        #        project_path="group/project", mr_iid=17, head_sha="a1b2c3d4...")
        #    The job lands in the Redis sorted set arq:queue
        #    (docker compose exec redis redis-cli ZRANGE arq:queue 0 -1).
        #    If enqueuing fails, the webhook-id is deleted again and the answer is
        #    503: GitLab retries with the same id, and step 4 lets it through.
        try:
            await state.queue.enqueue_job(decision.job, **decision.kwargs)
        except Exception:
            log.exception("enqueue failed; releasing webhook-id for GitLab's retry")
            try:
                await state.queue.delete(key)
            except Exception:
                # Rare: Redis failed between steps 4 and 5. The id stays recorded,
                # so GitLab's retry is treated as a duplicate; the log is the trace.
                log.exception("webhook-id could not be released")
            return JSONResponse({"detail": "queue unavailable"}, status_code=503)
        return JSONResponse({"status": "enqueued", "job": decision.job})

    @app.get("/reviews")
    async def list_reviews(request: Request, user: Auth, state: str | None = None,
                           project: str | None = None) -> list[dict[str, Any]]:
        """Reviews of the retention window, newest first, filtered by ``state`` and
        ``project`` (path or numeric ID); only projects the caller can read (FR-15, FR-24)."""
        # ponytail: no pagination; 7 days of reviews is small. Add limit/offset when it is not.
        rows = await request.app.state.pool.fetch(
            "SELECT r.id, r.project_id, r.project_path, r.mr_iid, r.head_sha, r.state, r.partial,"
            " r.failed_agents, r.overall_confidence, r.error, r.created_at, r.updated_at,"
            " (SELECT count(*) FROM findings f WHERE f.review_id = r.id) AS findings"
            " FROM reviews r WHERE r.created_at >= now() - make_interval(days => $1)"
            " AND ($2::text IS NULL OR r.state = $2)"
            " AND ($3::text IS NULL OR r.project_path = $3 OR r.project_id::text = $3)"
            " ORDER BY r.id DESC", RETENTION_DAYS, state, project)
        return [dict(r) for r in rows if await user.can_read(r["project_id"])]

    async def readable_review(request: Request, user: User, review_id: int) -> asyncpg.Record:
        row = await request.app.state.pool.fetchrow(
            "SELECT * FROM reviews WHERE id = $1", review_id)
        if row is None:
            raise HTTPException(404, "review not found")
        if not await user.can_read(row["project_id"]):
            raise HTTPException(403, "Reporter access to the project is required")
        return row

    @app.get("/reviews/{review_id}")
    async def get_review(request: Request, user: Auth, review_id: int) -> dict[str, Any]:
        """One review with its findings (rationale included) and total cost (FR-15, FR-21)."""
        row = await readable_review(request, user, review_id)
        pool = request.app.state.pool
        findings = await pool.fetch("SELECT * FROM findings WHERE review_id = $1 ORDER BY id", review_id)
        cost = await pool.fetchval(
            "SELECT COALESCE(SUM(cost_usd), 0) FROM agent_events WHERE review_id = $1", review_id)
        # The stored review context holds code slices; it is not part of the API.
        review = {k: v for k, v in dict(row).items() if k != "context"}
        return review | {"total_cost_usd": float(cost), "findings": [dict(f) for f in findings]}

    @app.get("/reviews/{review_id}/events")
    async def get_events(request: Request, user: Auth, review_id: int) -> list[dict[str, Any]]:
        """The review's spans, LLM calls, GitLab calls and decisions in time order (FR-21)."""
        await readable_review(request, user, review_id)
        return [dict(e) for e in await events_for_review(request.app.state.pool, review_id)]

    @app.get("/costs")
    async def costs(request: Request, user: Auth) -> dict[str, Any]:
        """Today's spend, the daily budget, and spend per day and per agent over the
        last 7 UTC days (FR-31). Any authenticated user; no code."""
        pool = request.app.state.pool
        since = "ts >= date_trunc('day', now(), 'UTC') - make_interval(days => $1)"
        by_day = await pool.fetch(
            "SELECT (date_trunc('day', ts, 'UTC'))::date AS day, SUM(cost_usd)::float AS cost_usd"
            f" FROM agent_events WHERE {since} GROUP BY 1 ORDER BY 1", RETENTION_DAYS - 1)
        by_agent = await pool.fetch(
            "SELECT agent, SUM(cost_usd)::float AS cost_usd"
            f" FROM agent_events WHERE {since} GROUP BY 1 ORDER BY 2 DESC, 1", RETENTION_DAYS - 1)
        return {"today_usd": await today_spend(pool),
                "daily_budget_usd": request.app.state.settings.daily_budget_usd,
                "by_day": [dict(r) for r in by_day], "by_agent": [dict(r) for r in by_agent]}

    return app


app = create_app()
