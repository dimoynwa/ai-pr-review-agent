"""Webhook contract (FR-1..FR-5, NFR-1, AC-2, AC-3, AC-17). Offline: Redis/ARQ is faked."""

from __future__ import annotations

import base64
import copy
import json
import time
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from app.api import WEBHOOK_ID_TTL_SECONDS, create_app
from app.config import ConfigError, Settings
from app.webhook import build_request, main, route, sign, signing_key, verify_signature
from tests.conftest import REQUIRED_SETTINGS

FIXTURES = Path(__file__).with_name("fixtures")
SECRET = "whsec_" + base64.b64encode(b"0123456789abcdef0123456789abcdef").decode()
KEY = signing_key(SECRET)
ALLOWLIST = ["group/project"]


class FakeQueue:
    """In-memory stand-in for ``arq.ArqRedis``: SET NX keys and enqueued jobs."""

    def __init__(self, fail_enqueue: bool = False, fail_set: bool = False) -> None:
        self.keys: dict[str, tuple[Any, int | None]] = {}
        self.jobs: list[tuple[str, dict[str, Any]]] = []
        self.fail_enqueue = fail_enqueue
        self.fail_set = fail_set

    async def set(self, name: str, value: Any, *, ex: int | None = None, nx: bool = False) -> Any:
        if self.fail_set:
            raise ConnectionError("redis down")
        if nx and name in self.keys:
            return None
        self.keys[name] = (value, ex)
        return True

    async def delete(self, *names: str) -> int:
        return sum(self.keys.pop(name, None) is not None for name in names)

    async def enqueue_job(self, function: str, *args: Any, **kwargs: Any) -> object:
        if self.fail_enqueue:
            raise ConnectionError("redis down")
        self.jobs.append((function, kwargs))
        return object()


def fixture(name: str) -> dict[str, Any]:
    return json.loads((FIXTURES / name).read_text(encoding="utf-8"))


def make_settings(**overrides: Any) -> Settings:
    values = {**REQUIRED_SETTINGS, "gitlab_webhook_secret": SECRET,
              "gitlab_project_allowlist": ALLOWLIST, **overrides}
    return Settings(_env_file=None, **values)


@pytest.fixture
def queue() -> FakeQueue:
    return FakeQueue()


@pytest.fixture
def client(queue: FakeQueue):
    with TestClient(create_app(make_settings(), queue)) as test_client:
        yield test_client


def signed(payload: dict[str, Any] | bytes, webhook_id: str = "msg_1", timestamp: int | None = None,
           key: bytes = KEY) -> tuple[bytes, dict[str, str]]:
    body = payload if isinstance(payload, bytes) else json.dumps(payload).encode()
    timestamp = int(time.time()) if timestamp is None else timestamp
    return body, {
        "Content-Type": "application/json",
        "webhook-id": webhook_id,
        "webhook-timestamp": str(timestamp),
        "webhook-signature": sign(key, webhook_id, timestamp, body),
    }


def post(client: TestClient, payload: dict[str, Any] | bytes, **kwargs: Any):
    body, headers = signed(payload, **kwargs)
    return client.post("/webhook", content=body, headers=headers)


def test_health(client: TestClient) -> None:
    assert client.get("/health").json() == {"status": "ok"}


# --- AC-2: trust gate ---------------------------------------------------------


def test_valid_mr_open_enqueues_one_review_within_one_second(
    client: TestClient, queue: FakeQueue
) -> None:
    started = time.monotonic()
    response = post(client, fixture("mr_open.json"))
    assert time.monotonic() - started < 1
    assert response.status_code == 200
    assert response.json() == {"status": "enqueued", "job": "review"}
    assert queue.jobs == [("review", {
        "project_id": 123, "project_path": "group/project", "mr_iid": 17,
        "head_sha": "a1b2c3d4e5f60718293a4b5c6d7e8f9012345678",
    })]
    assert queue.keys == {"webhook:msg_1": (1, WEBHOOK_ID_TTL_SECONDS)}


def _missing(name: str):
    def mutate(body: bytes, headers: dict[str, str]) -> tuple[bytes, dict[str, str]]:
        return body, {k: v for k, v in headers.items() if k != name}
    return mutate


@pytest.mark.parametrize(
    "mutate",
    [
        _missing("webhook-signature"),
        _missing("webhook-id"),
        _missing("webhook-timestamp"),
        lambda b, h: (b, h | {"webhook-signature": "v1," + base64.b64encode(b"x" * 32).decode()}),
        lambda b, h: (b.replace(b'"iid": 17', b'"iid": 18'), h),  # body changed after signing
        lambda b, h: (b, h | {"webhook-id": "msg_other"}),  # id is part of the signed content
        lambda b, h: (b, h | {"webhook-timestamp": "not-a-number"}),
        lambda b, h: (b, {"Content-Type": "application/json", "X-Gitlab-Token": SECRET}),
    ],
    ids=["no-signature", "no-id", "no-timestamp", "wrong-signature", "tampered-body",
         "other-id", "bad-timestamp", "token-only"],
)
def test_untrusted_requests_get_401_and_enqueue_nothing(
    client: TestClient, queue: FakeQueue, mutate: Any
) -> None:
    body, headers = mutate(*signed(fixture("mr_open.json")))
    response = client.post("/webhook", content=body, headers=headers)
    assert response.status_code == 401
    assert queue.jobs == [] and queue.keys == {}


@pytest.mark.parametrize("skew", [-301, 301])
def test_timestamp_outside_tolerance_is_rejected(
    client: TestClient, queue: FakeQueue, skew: int
) -> None:
    response = post(client, fixture("mr_open.json"), timestamp=int(time.time()) + skew)
    assert response.status_code == 401
    assert queue.jobs == []


def test_any_matching_signature_in_the_header_is_accepted(client: TestClient) -> None:
    body, headers = signed(fixture("mr_open.json"))
    old = sign(b"rotated-out-key", "msg_1", int(headers["webhook-timestamp"]), body)
    headers["webhook-signature"] = f"{old} {headers['webhook-signature']}"
    assert client.post("/webhook", content=body, headers=headers).status_code == 200


def test_signed_non_json_body_is_400(client: TestClient, queue: FakeQueue) -> None:
    assert post(client, b"not json").status_code == 400
    assert queue.jobs == []


def test_verify_signature_unit() -> None:
    body, headers = signed(b"{}", timestamp=1_000)
    assert verify_signature(headers, body, KEY, 300, now=1_200) == "msg_1"


def test_malformed_signing_token_fails_at_startup(queue: FakeQueue) -> None:
    with pytest.raises(ConfigError, match="GITLAB_WEBHOOK_SECRET"):
        with TestClient(create_app(make_settings(gitlab_webhook_secret="whsec_not base64!"), queue)):
            pass


# --- AC-3: delivery idempotency -----------------------------------------------


def test_same_webhook_id_twice_enqueues_once(client: TestClient, queue: FakeQueue) -> None:
    assert post(client, fixture("mr_open.json")).json()["status"] == "enqueued"
    second = post(client, fixture("mr_open.json"))
    assert (second.status_code, second.json()) == (200, {"status": "duplicate"})
    assert len(queue.jobs) == 1


def test_enqueue_failure_is_503_and_redelivery_enqueues_once(queue: FakeQueue) -> None:
    with TestClient(create_app(make_settings(), queue)) as client:
        queue.fail_enqueue = True
        assert post(client, fixture("mr_open.json")).status_code == 503
        assert queue.keys == {} and queue.jobs == []

        queue.fail_enqueue = False
        assert post(client, fixture("mr_open.json")).json()["status"] == "enqueued"
        assert post(client, fixture("mr_open.json")).json()["status"] == "duplicate"
    assert len(queue.jobs) == 1


def test_redis_down_before_recording_is_503(queue: FakeQueue) -> None:
    queue.fail_set = True
    with TestClient(create_app(make_settings(), queue)) as client:
        assert post(client, fixture("mr_open.json")).status_code == 503
    assert queue.jobs == []


# --- AC-17 / FR-1 / FR-3: routing ---------------------------------------------


def mr(action: str = "open", **attributes: Any) -> dict[str, Any]:
    payload = copy.deepcopy(fixture("mr_open.json"))
    payload["object_attributes"] |= {"action": action, **attributes}
    return payload


def push(ref: str = "refs/heads/main", **fields: Any) -> dict[str, Any]:
    return copy.deepcopy(fixture("push.json")) | {"ref": ref, **fields}


@pytest.mark.parametrize(
    ("payload", "job"),
    [
        (mr("open"), "review"),
        (mr("reopen"), "review"),
        (mr("update", oldrev="0f0f0f0f0f0f0f0f0f0f0f0f0f0f0f0f0f0f0f0f"), "review"),
        (mr("update") | {"changes": {"draft": {"previous": True, "current": False}}}, "review"),
        (mr("update"), None),  # title/label edit, no new commits
        (mr("update") | {"changes": {"draft": {"previous": False, "current": True}}}, None),
        (mr("open", draft=True), None),
        (mr("update", draft=True, oldrev="0f" * 20), None),
        (mr("open", work_in_progress=True), None),
        (mr("close"), None),
        (mr("merge"), None),
        (mr("approved"), None),
        (push(), "index"),
        (push("refs/heads/feature/x"), None),
        (push("refs/tags/v1.0"), None),
        (push(after="0" * 40), None),
        ({"object_kind": "note", "project": fixture("mr_open.json")["project"]}, None),
    ],
    ids=["open", "reopen", "update-new-commits", "draft-to-ready", "update-no-commits",
         "ready-to-draft", "draft-open", "draft-update", "wip-open", "close", "merge",
         "approved", "push-default", "push-feature", "push-tag", "push-delete-branch", "note"],
)
def test_routing(payload: dict[str, Any], job: str | None) -> None:
    assert route(payload, ALLOWLIST).job == job


def test_push_job_carries_the_commit_range() -> None:
    decision = route(push(), ALLOWLIST)
    assert decision.kwargs == {
        "project_id": 123, "project_path": "group/project",
        "before": "1" * 40, "after": "2" * 40,
    }


@pytest.mark.parametrize(
    ("allowlist", "allowed"),
    [(["group/project"], True), (["123"], True), (["other/project", "456"], False), ([], False)],
)
def test_allowlist_matches_id_or_path_and_empty_processes_nothing(
    allowlist: list[str], allowed: bool
) -> None:
    for payload in (mr(), push()):
        decision = route(payload, allowlist)
        assert (decision.job is not None) is allowed
        if not allowed:
            assert "ALLOWLIST" in decision.reason


def test_ignored_events_return_200_and_enqueue_nothing(client: TestClient, queue: FakeQueue) -> None:
    for i, payload in enumerate((mr("open", draft=True), push("refs/heads/dev"))):
        response = post(client, payload, webhook_id=f"msg_{i}")
        assert response.status_code == 200 and response.json()["status"] == "ignored"
    assert queue.jobs == []


# --- dev helper -----------------------------------------------------------------


@pytest.mark.parametrize(
    ("flags", "status"),
    [({}, 200), ({"bad_signature": True}, 401), ({"stale": True}, 401), ({"token_only": True}, 401)],
)
def test_build_request_variants(client: TestClient, flags: dict[str, bool], status: int) -> None:
    body = (FIXTURES / "mr_open.json").read_bytes()
    headers = build_request(body, SECRET, **flags)
    assert client.post("/webhook", content=body, headers=headers).status_code == status


def test_send_cli_posts_a_signed_fixture(
    client: TestClient, queue: FakeQueue, monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    for name, value in REQUIRED_SETTINGS.items():
        monkeypatch.setenv(name.upper(), value)
    monkeypatch.setenv("GITLAB_WEBHOOK_SECRET", SECRET)
    monkeypatch.chdir(FIXTURES)  # no .env here
    monkeypatch.setattr(
        "app.webhook.httpx.post",
        lambda url, content, headers, timeout: client.post("/webhook", content=content, headers=headers),
    )
    fixture_path = str(FIXTURES / "mr_open.json")
    assert main(["send", fixture_path, "--webhook-id", "same"]) == 0
    assert main(["send", fixture_path, "--webhook-id", "same"]) == 0
    assert main(["send", fixture_path, "--token-only"]) == 1
    out = capsys.readouterr().out
    assert "HTTP 200" in out and '"duplicate"' in out and "HTTP 401" in out
    assert len(queue.jobs) == 1
