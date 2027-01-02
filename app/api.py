"""FastAPI app: ``GET /health``, the GitLab ``POST /webhook`` (FR-1..FR-5, NFR-1)
the read API (FR-15, FR-21, FR-24, FR-31) and the Maintainer decisions
approve, reject, close and retry (FR-5, FR-15, FR-20); refresh supersedes a review
whose MR was merged or closed meanwhile (FR-13).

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
    curl -H "Authorization: Bearer $MY_TOKEN" localhost:8000/reviews/1/diff     # reviewed diff, per file
    curl -H "Authorization: Bearer $MY_TOKEN" localhost:8000/costs
    curl -i localhost:8000/reviews                                   # 401

Decisions (Maintainer or higher on the review's project, else 403; 409 when the
review is in the wrong state)::

    curl -X POST -H "Authorization: Bearer $MY_TOKEN" -H 'Content-Type: application/json' \
         -d '{"finding_ids": [1, 2]}' localhost:8000/reviews/1/approve  # omit the body: all findings
    docker compose exec redis redis-cli ZRANGE arq:queue 0 -1       # the publish job
    curl -X POST -H "Authorization: Bearer $MY_TOKEN" -H 'Content-Type: application/json' \
         -d '{"reason": "false positives"}' localhost:8000/reviews/2/reject
    curl -X POST -H "Authorization: Bearer $MY_TOKEN" localhost:8000/reviews/3/retry  # failed/budget_exceeded
    curl -X POST -H "Authorization: Bearer $MY_TOKEN" localhost:8000/reviews/4/close  # posts nothing
    curl -X POST -H "Authorization: Bearer $MY_TOKEN" localhost:8000/reviews/6/publish  # publish_failed only
    curl -X POST -H "Authorization: Bearer $MY_TOKEN" localhost:8000/reviews/5/refresh  # Reporter is enough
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
from pydantic import BaseModel, Field, StringConstraints

from app.auth import User, current_user
from app.checkpoint import checkpointer, delete_checkpoints
from app.config import Settings, load_settings
from app.db import prepare_database
from app.events import events_for_review, record_event, today_spend
from app.gitlab import GitLab, GitLabError
from app.reviews import SUPERSEDABLE
from app.webhook import InvalidSignature, route, signing_key, verify_signature

log = logging.getLogger(__name__)
WEBHOOK_ID_TTL_SECONDS = 7 * 24 * 3600
RETENTION_DAYS = 7
Auth = Annotated[User, Depends(current_user)]
MAINTAINER = 40
RETRYABLE = ("failed", "budget_exceeded")  # FR-5: the only states a review is run again from
CLOSABLE = ("pending_approval", "publish_failed", "failed", "budget_exceeded")


class Approval(BaseModel):
    finding_ids: list[int] | None = Field(None, min_length=1)  # None: every finding


class Rejection(BaseModel):
    reason: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]


class Closing(BaseModel):
    reason: Annotated[str, StringConstraints(strip_whitespace=True)] | None = None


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

    @app.get("/reviews/{review_id}/diff")
    async def get_diff(request: Request, user: Auth, review_id: int) -> list[dict[str, Any]]:
        """The diff the review was made on (its ``diff_refs``), per file, from GitLab;
        for the dashboard's review page (FR-30)."""
        row = await readable_review(request, user, review_id)
        refs = json.loads(row["diff_refs"]) if isinstance(row["diff_refs"], str) else row["diff_refs"]
        if not refs or not refs.get("base_sha"):
            raise HTTPException(409, "review has no diff_refs")
        try:
            diffs = await request.app.state.gitlab.compare(row["project_id"], refs["base_sha"], refs["head_sha"])
        except GitLabError as exc:
            raise HTTPException(503, "GitLab unavailable") from exc
        keys = ("old_path", "new_path", "diff", "new_file", "deleted_file", "renamed_file")
        return [{k: d.get(k) for k in keys} for d in diffs]

    async def maintained_review(request: Request, user: User, review_id: int) -> asyncpg.Record:
        row = await request.app.state.pool.fetchrow(
            "SELECT * FROM reviews WHERE id = $1", review_id)
        if row is None:
            raise HTTPException(404, "review not found")
        if await user.level(row["project_id"]) < MAINTAINER:
            raise HTTPException(403, "Maintainer access to the project is required")
        return row

    def wrong_state(row: asyncpg.Record, *expected: str) -> HTTPException:
        return HTTPException(409, f"review is {row['state']}, not {' or '.join(expected)}")

    async def decide(request: Request, user: User, row: asyncpg.Record, decision: str,
                     new_state: str, reason: str | None = None, finding_ids: list[int] | None = None,
                     from_states: tuple[str, ...] = ("pending_approval",)) -> None:
        """Move the review from one of ``from_states`` to ``new_state`` and store the
        decision, in one transaction; a concurrent decision gets 409 (FR-15, FR-20)."""
        async with request.app.state.pool.acquire() as conn, conn.transaction():
            moved = await conn.fetchval(
                "UPDATE reviews SET state = $2, updated_at = now()"
                " WHERE id = $1 AND state = ANY($3::text[]) RETURNING id",
                row["id"], new_state, list(from_states))
            if moved is None:
                raise wrong_state(await conn.fetchrow(
                    "SELECT state FROM reviews WHERE id = $1", row["id"]), *from_states)
            await conn.execute(
                "INSERT INTO hitl_decisions (review_id, username, decision, reason, finding_ids)"
                " VALUES ($1, $2, $3, $4, $5)", row["id"], user.username, decision, reason, finding_ids)
            await record_event(conn, project=row["project_path"], type="hitl.decision",
                               review_id=row["id"], agent="api", outcome=f"{decision} by {user.username}",
                               detail={"reason": reason, "finding_ids": finding_ids})

    def require_publishing(request: Request) -> None:
        if not request.app.state.settings.publish_enabled:
            raise HTTPException(409, "publishing is disabled (PUBLISH_ENABLED=false); close the review instead")

    async def supersede_if_stale(request: Request, row: asyncpg.Record) -> str | None:
        """Why the review's MR no longer needs it (merged, closed, deleted or a newer
        head), after marking the review ``superseded``; ``None`` if it still does (FR-13)."""
        state = request.app.state
        try:
            mr = await state.gitlab.merge_request(row["project_id"], row["mr_iid"], row["id"])
        except GitLabError as exc:
            if exc.status != 404:
                raise HTTPException(503, "GitLab unavailable") from exc
            mr = {"state": "deleted"}
        if mr["state"] != "opened":
            why = f"merge request is {mr['state']}"
        elif mr.get("sha") not in (None, row["head_sha"]):
            why = "merge request has a newer head"
        else:
            return None
        await state.pool.execute("UPDATE reviews SET state = 'superseded', updated_at = now()"
                                 " WHERE id = $1 AND state = ANY($2::text[])", row["id"], list(SUPERSEDABLE))
        return why

    @app.post("/reviews/{review_id}/approve")
    async def approve(request: Request, user: Auth, review_id: int,
                      body: Approval | None = None) -> dict[str, Any]:
        """Approve a pending review, all findings or ``finding_ids`` only, and enqueue
        its publish job without waiting for GitLab (FR-15, FR-32, AC-8)."""
        state = request.app.state
        row = await maintained_review(request, user, review_id)
        require_publishing(request)
        if row["state"] != "pending_approval":
            raise wrong_state(row, "pending_approval")
        ids = sorted(set(body.finding_ids)) if body and body.finding_ids else None
        if ids:
            known = {r["id"] for r in await state.pool.fetch(
                "SELECT id FROM findings WHERE review_id = $1", review_id)}
            if unknown := [i for i in ids if i not in known]:
                raise HTTPException(422, f"not findings of review {review_id}: {unknown}")
        if why := await supersede_if_stale(request, row):
            raise HTTPException(409, {"message": why, "state": "superseded"})
        await decide(request, user, row, "approve", "approved", finding_ids=ids)
        try:
            await state.queue.enqueue_job("publish", review_id=review_id)
        except Exception as exc:
            # The decision stands; POST /reviews/{id}/publish (FR-32) enqueues it again.
            log.exception("publish job of review %s could not be enqueued", review_id)
            await state.pool.execute("UPDATE reviews SET state = 'publish_failed', error = $2,"
                                     " updated_at = now() WHERE id = $1 AND state = 'approved'",
                                     review_id, f"enqueue failed: {type(exc).__name__}")
            await record_event(state.pool, project=row["project_path"], type="error", review_id=review_id,
                               agent="api", outcome=f"enqueue publish failed: {type(exc).__name__}")
            raise HTTPException(503, "queue unavailable; the review is publish_failed") from exc
        return {"id": review_id, "state": "approved", "finding_ids": ids}

    @app.post("/reviews/{review_id}/reject")
    async def reject(request: Request, user: Auth, review_id: int, body: Rejection) -> dict[str, Any]:
        """Reject a pending review with a reason; nothing is published (FR-15, AC-8)."""
        row = await maintained_review(request, user, review_id)
        if row["state"] != "pending_approval":
            raise wrong_state(row, "pending_approval")
        await decide(request, user, row, "reject", "rejected", reason=body.reason)
        return {"id": review_id, "state": "rejected"}

    @app.post("/reviews/{review_id}/publish")
    async def publish_again(request: Request, user: Auth, review_id: int) -> dict[str, Any]:
        """Enqueue the publish job again for a ``publish_failed`` review; findings
        already on the MR are not posted twice (FR-32, AC-32)."""
        state = request.app.state
        row = await maintained_review(request, user, review_id)
        require_publishing(request)
        if await state.pool.fetchval(
                "UPDATE reviews SET state = 'approved', updated_at = now()"
                " WHERE id = $1 AND state = 'publish_failed' RETURNING id", review_id) is None:
            raise wrong_state(row, "publish_failed")
        try:
            await state.queue.enqueue_job("publish", review_id=review_id)
        except Exception as exc:
            log.exception("publish job of review %s could not be enqueued", review_id)
            await state.pool.execute("UPDATE reviews SET state = 'publish_failed', updated_at = now()"
                                     " WHERE id = $1 AND state = 'approved'", review_id)
            raise HTTPException(503, "queue unavailable") from exc
        await record_event(state.pool, project=row["project_path"], type="hitl.decision", review_id=review_id,
                           agent="api", outcome=f"publish again by {user.username}")
        return {"id": review_id, "state": "approved"}

    @app.post("/reviews/{review_id}/close")
    async def close(request: Request, user: Auth, review_id: int,
                    body: Closing | None = None) -> dict[str, Any]:
        """Close a review without publishing anything, the reason optional; for
        handling reviews while the bot does not write on MRs (FR-15)."""
        row = await maintained_review(request, user, review_id)
        if row["state"] not in CLOSABLE:
            raise wrong_state(row, *CLOSABLE)
        await decide(request, user, row, "close", "closed", reason=(body and body.reason) or None,
                     from_states=CLOSABLE)
        return {"id": review_id, "state": "closed"}

    @app.post("/reviews/{review_id}/refresh")
    async def refresh(request: Request, user: Auth, review_id: int) -> dict[str, Any]:
        """Supersede an unpublished review whose MR was merged, closed or got a newer
        head meanwhile; otherwise nothing changes. Reporter access is enough (FR-13)."""
        row = await readable_review(request, user, review_id)
        why = await supersede_if_stale(request, row) if row["state"] in SUPERSEDABLE else None
        current = await request.app.state.pool.fetchval("SELECT state FROM reviews WHERE id = $1", review_id)
        return {"id": review_id, "state": current, "reason": why}

    @app.post("/reviews/{review_id}/retry")
    async def retry(request: Request, user: Auth, review_id: int) -> dict[str, Any]:
        """Run a ``failed`` or ``budget_exceeded`` review again from the start (FR-5, AC-21).

        Its checkpoint is deleted, otherwise the finished graph would not run again;
        ``started_at`` is cleared, otherwise the stuck sweep would fail it at once.
        """
        state = request.app.state
        row = await maintained_review(request, user, review_id)
        if row["state"] not in RETRYABLE:
            raise wrong_state(row, *RETRYABLE)
        if await state.pool.fetchval(
                "UPDATE reviews SET state = 'queued', error = NULL, started_at = NULL, updated_at = now()"
                " WHERE id = $1 AND state = $2 RETURNING id", review_id, row["state"]) is None:
            raise HTTPException(409, "review changed meanwhile")
        try:
            async with checkpointer(state.settings.database_url.get_secret_value()) as saver:
                await delete_checkpoints(saver, [review_id])
            await state.queue.enqueue_job("review", project_id=row["project_id"],
                                          project_path=row["project_path"], mr_iid=row["mr_iid"],
                                          head_sha=row["head_sha"])
        except Exception as exc:
            log.exception("retry of review %s could not be enqueued", review_id)
            await state.pool.execute("UPDATE reviews SET state = $2, error = $3, updated_at = now()"
                                     " WHERE id = $1 AND state = 'queued'", review_id, row["state"], row["error"])
            raise HTTPException(503, "queue unavailable") from exc
        await record_event(state.pool, project=row["project_path"], type="hitl.decision", review_id=review_id,
                           agent="api", outcome=f"retry by {user.username}", detail={"from": row["state"]})
        return {"id": review_id, "state": "queued"}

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
