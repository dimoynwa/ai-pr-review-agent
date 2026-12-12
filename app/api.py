"""FastAPI app: ``GET /health`` and the GitLab ``POST /webhook`` (FR-1..FR-5, NFR-1).

The webhook verifies the signature before anything else, routes the event,
records the ``webhook-id`` with ``SET NX`` (7 days) and enqueues one ARQ job.
If enqueuing fails the id is deleted again and the response is 503, so GitLab's
retry is processed. Nothing slow happens here: the review runs in the worker.

Manual check::

    docker compose up -d db redis
    uv run fastapi dev app/api.py
    uv run python -m app.webhook send tests/fixtures/mr_open.json   # HTTP 200
    docker compose exec redis redis-cli ZRANGE arq:queue 0 -1       # the job
"""

from __future__ import annotations

import json
import logging
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from typing import Any, Protocol

from arq import create_pool
from arq.connections import RedisSettings
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

from app.config import Settings, load_settings
from app.webhook import InvalidSignature, route, signing_key, verify_signature

log = logging.getLogger(__name__)
WEBHOOK_ID_TTL_SECONDS = 7 * 24 * 3600


class Queue(Protocol):
    """The slice of ``arq.ArqRedis`` the webhook uses; tests pass an in-memory fake."""

    async def set(self, name: str, value: Any, *, ex: int | None = None, nx: bool = False) -> Any: ...
    async def delete(self, *names: str) -> Any: ...
    async def enqueue_job(self, function: str, *args: Any, **kwargs: Any) -> Any: ...


def create_app(settings: Settings | None = None, queue: Queue | None = None) -> FastAPI:
    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncGenerator[None]:
        app.state.settings = settings or load_settings()
        # Fail at startup, not on the first delivery, if the signing token is malformed.
        app.state.signing_key = signing_key(app.state.settings.gitlab_webhook_secret.get_secret_value())
        if queue is not None:
            app.state.queue = queue
            yield
            return
        app.state.queue = await create_pool(RedisSettings.from_dsn(app.state.settings.redis_url))
        try:
            yield
        finally:
            await app.state.queue.aclose()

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
        #    push to refs/heads/main (default branch) -> index
        #    push to refs/heads/feature/x             -> ignored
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

    return app


app = create_app()
