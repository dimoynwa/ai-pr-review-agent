"""GitLab webhook trust gate and event routing (FR-1, FR-2, FR-3).

:func:`verify_signature` implements Standard Webhooks as GitLab sends them:
HMAC-SHA256 over ``{webhook-id}.{webhook-timestamp}.{raw body}`` with the
base64-decoded ``whsec_`` signing token, compared in constant time with each
``v1,<signature>`` in ``webhook-signature``. ``X-Gitlab-Token`` is never
accepted. :func:`route` turns a verified payload into the ARQ job to enqueue,
or the reason it is ignored. Routing reads only the signed body: headers such
as ``X-Gitlab-Event`` are not covered by the signature.

Dev helper (signs and posts a fixture to a running API)::

    uv run fastapi dev app/api.py
    uv run python -m app.webhook send tests/fixtures/mr_open.json
    uv run python -m app.webhook send tests/fixtures/mr_open.json --bad-signature   # 401
    uv run python -m app.webhook send tests/fixtures/mr_open.json --stale           # 401
    uv run python -m app.webhook send tests/fixtures/mr_open.json --token-only      # 401
    uv run python -m app.webhook send tests/fixtures/mr_open.json --webhook-id same # twice: one job
"""

from __future__ import annotations

import argparse
import base64
import binascii
import hashlib
import hmac
import json
import sys
import time
import uuid
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import httpx

from app.config import ConfigError, load_settings

_NULL_SHA = "0" * 40


class InvalidSignature(Exception):
    """The request is not a verifiably signed, fresh GitLab delivery (HTTP 401)."""


def signing_key(secret: str) -> bytes:
    """Decode a Standard Webhooks ``whsec_<base64>`` signing token."""
    try:
        return base64.b64decode(secret.removeprefix("whsec_"), validate=True)
    except binascii.Error:
        raise ConfigError(
            "GITLAB_WEBHOOK_SECRET must be the GitLab signing token: whsec_ followed by base64"
        ) from None


def sign(key: bytes, webhook_id: str, timestamp: int, body: bytes) -> str:
    """The ``webhook-signature`` header value for one delivery."""
    digest = hmac.new(key, f"{webhook_id}.{timestamp}.".encode() + body, hashlib.sha256)
    return "v1," + base64.b64encode(digest.digest()).decode()


def verify_signature(
    headers: Mapping[str, str],
    body: bytes,
    key: bytes,
    tolerance_seconds: int,
    now: float | None = None,
) -> str:
    """Return the ``webhook-id`` of a valid delivery; raise :class:`InvalidSignature` otherwise."""
    webhook_id = headers.get("webhook-id")
    raw_timestamp = headers.get("webhook-timestamp")
    signatures = headers.get("webhook-signature")
    if not webhook_id or not raw_timestamp or not signatures:
        raise InvalidSignature("missing webhook-id, webhook-timestamp or webhook-signature")
    try:
        timestamp = int(raw_timestamp)
    except ValueError:
        raise InvalidSignature("webhook-timestamp is not an integer") from None
    if abs((time.time() if now is None else now) - timestamp) > tolerance_seconds:
        raise InvalidSignature("webhook-timestamp is outside the tolerance")
    expected = sign(key, webhook_id, timestamp, body)
    # Check every candidate (no early exit) so timing does not depend on position.
    matches = [hmac.compare_digest(expected, candidate) for candidate in signatures.split()]
    if not any(matches):
        raise InvalidSignature("no matching v1 signature")
    return webhook_id


@dataclass(frozen=True)
class Route:
    """An ARQ job to enqueue (``job`` set) or why the event is ignored (``reason``)."""

    job: str | None = None
    kwargs: dict[str, Any] = field(default_factory=dict)
    reason: str | None = None


def _ignore(reason: str) -> Route:
    return Route(reason=reason)


def _allowed(project: Mapping[str, Any], allowlist: Sequence[str]) -> bool:
    return str(project.get("id")) in allowlist or project.get("path_with_namespace") in allowlist


def route(payload: Mapping[str, Any], allowlist: Sequence[str]) -> Route:
    """Map a verified GitLab payload to a ``review`` or ``index`` job (FR-1, FR-3, FR-4)."""
    kind = payload.get("object_kind")
    project = payload.get("project") or {}
    if kind not in ("merge_request", "push"):
        return _ignore(f"event {kind!r} is not handled")
    if not _allowed(project, allowlist):
        return _ignore("project is not on GITLAB_PROJECT_ALLOWLIST")
    target = {"project_id": project.get("id"), "project_path": project.get("path_with_namespace")}

    if kind == "push":
        if payload.get("ref") != f"refs/heads/{project.get('default_branch')}":
            return _ignore("push is not to the default branch")
        if payload.get("after") == _NULL_SHA:
            return _ignore("default branch was deleted")
        return Route(job="index", kwargs={
            **target, "before": payload.get("before"), "after": payload.get("after"),
        })

    mr = payload.get("object_attributes") or {}
    action = mr.get("action")
    if mr.get("draft") or mr.get("work_in_progress"):
        return _ignore("merge request is a draft")
    draft_change = (payload.get("changes") or {}).get("draft") or {}
    marked_ready = draft_change.get("previous") is True and draft_change.get("current") is False
    if not (
        action in ("open", "reopen")
        or (action == "update" and (mr.get("oldrev") or marked_ready))
    ):
        return _ignore(f"merge request action {action!r} without new commits")
    return Route(job="review", kwargs={
        **target, "mr_iid": mr.get("iid"), "head_sha": (mr.get("last_commit") or {}).get("id"),
    })


# --- dev helper -------------------------------------------------------------


def build_request(
    body: bytes,
    secret: str,
    *,
    webhook_id: str | None = None,
    bad_signature: bool = False,
    stale: bool = False,
    token_only: bool = False,
) -> dict[str, str]:
    """Headers for a delivery of ``body``, optionally broken in one of the AC-2 ways."""
    payload = json.loads(body)
    event = "Push Hook" if payload.get("object_kind") == "push" else "Merge Request Hook"
    headers = {"Content-Type": "application/json", "X-Gitlab-Event": event}
    if token_only:
        return headers | {"X-Gitlab-Token": secret}
    webhook_id = webhook_id or f"msg_{uuid.uuid4().hex}"
    timestamp = int(time.time()) - (3600 if stale else 0)
    key = b"wrong-key" if bad_signature else signing_key(secret)
    return headers | {
        "webhook-id": webhook_id,
        "webhook-timestamp": str(timestamp),
        "webhook-signature": sign(key, webhook_id, timestamp, body),
    }


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m app.webhook", description=__doc__.splitlines()[0])
    commands = parser.add_subparsers(dest="command", required=True)
    send = commands.add_parser("send", help="sign a fixture payload and POST it to the API")
    send.add_argument("fixture", type=Path)
    send.add_argument("--url", default="http://127.0.0.1:8000/webhook")
    send.add_argument("--webhook-id", help="fixed webhook-id, to test redelivery")
    breakage = send.add_mutually_exclusive_group()
    breakage.add_argument("--bad-signature", action="store_true")
    breakage.add_argument("--stale", action="store_true", help="timestamp one hour old")
    breakage.add_argument("--token-only", action="store_true", help="only X-Gitlab-Token")
    args = parser.parse_args(argv)
    try:
        secret = load_settings().gitlab_webhook_secret.get_secret_value()
        body = args.fixture.read_bytes()
        headers = build_request(
            body, secret, webhook_id=args.webhook_id, bad_signature=args.bad_signature,
            stale=args.stale, token_only=args.token_only,
        )
        response = httpx.post(args.url, content=body, headers=headers, timeout=10)
    except ConfigError as exc:
        print(exc, file=sys.stderr)
        return 2
    except (OSError, httpx.HTTPError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    print(f"HTTP {response.status_code} {response.text}")
    return 0 if response.is_success else 1


if __name__ == "__main__":
    sys.exit(main())
