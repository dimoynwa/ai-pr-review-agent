"""The Docker stack (FR-25, FR-36, AC-1, AC-36).

Runs against a running stack and is skipped without one::

    docker compose up -d --build --wait db redis api worker && uv run pytest tests/test_compose.py -q
"""

from __future__ import annotations

import json
import re
import subprocess
from pathlib import Path

import httpx
import pytest

ROOT = Path(__file__).resolve().parent.parent
IMAGE = "ai-pr-review-agent"
SERVICES = ("db", "redis", "api", "worker")


def sh(*args: str, check: bool = True) -> str:
    result = subprocess.run(args, cwd=ROOT, capture_output=True, text=True, timeout=300)
    if check and result.returncode:
        raise AssertionError(f"{' '.join(args)} -> {result.returncode}\n{result.stdout}\n{result.stderr}")
    return result.stdout


def running() -> set[str]:
    try:
        out = sh("docker", "compose", "ps", "--format", "json", check=False)
    except (FileNotFoundError, subprocess.TimeoutExpired):
        return set()
    rows = [json.loads(line) for line in out.splitlines() if line.strip()]
    return {r["Service"] for r in rows if r.get("State") == "running"}


pytestmark = pytest.mark.skipif(not {"api", "worker"} <= running(), reason="docker compose stack not running")


def health() -> dict[str, str]:
    rows = [json.loads(line) for line in sh("docker", "compose", "ps", "--format", "json").splitlines() if line]
    return {r["Service"]: r.get("Health", "") for r in rows}


def api_url() -> str:
    host_port = sh("docker", "compose", "port", "api", "8000").strip().rsplit(":", 1)[1]
    return f"http://127.0.0.1:{host_port}"


def psql(query: str) -> list[str]:
    out = sh("docker", "compose", "exec", "-T", "db", "psql", "-U", "postgres", "-d", "ai_pr_review", "-tAc", query)
    return [line for line in out.splitlines() if line]


def locked_grode_commit() -> str:
    return re.search(r"Grode\?branch=\w+#([0-9a-f]{40})", (ROOT / "uv.lock").read_text())[1]


def test_every_service_is_healthy_and_the_api_answers() -> None:
    assert all(health()[s] == "healthy" for s in SERVICES), health()
    assert httpx.get(f"{api_url()}/health", timeout=5).json() == {"status": "ok"}


def test_database_has_the_extensions_and_tables() -> None:
    """AC-1."""
    assert {"timescaledb", "vector", "vectorscale"} <= set(psql("SELECT extname FROM pg_extension"))
    tables = set(psql("SELECT tablename FROM pg_tables WHERE schemaname = 'public'"))
    assert {"code_chunks", "agent_events", "reviews", "findings", "hitl_decisions", "code_graphs"} <= tables
    assert psql("SELECT hypertable_name FROM timescaledb_information.hypertables") == ["agent_events"]


def test_worker_image_has_the_locked_grode_and_no_secrets() -> None:
    """AC-36: Grode reports the commit in uv.lock; no token or .env in any layer."""
    version = sh("docker", "compose", "exec", "-T", "worker", "uv", "run", "python", "-m", "app.codegraph", "version")
    assert version.strip().startswith(locked_grode_commit()[:12])
    history = sh("docker", "history", "--no-trunc", "--format", "{{.CreatedBy}}", IMAGE)
    assert not re.search(r"(?i)secret|token|glpat-|\.env\b", history), history
    found = sh("docker", "run", "--rm", "--entrypoint", "sh", IMAGE, "-c",
               "ls -a /app; grep -rlsI 'glpat-' /app --exclude-dir=.venv; true")
    assert ".env" not in found.split() and "glpat-" not in found


def test_stack_is_healthy_again_after_restarting_api_and_worker() -> None:
    """The schema is re-applied on start (AC-1); restarts leave nothing broken."""
    sh("docker", "compose", "restart", "api", "worker")
    sh("docker", "compose", "up", "-d", "--wait", "api", "worker")
    assert health()["api"] == health()["worker"] == "healthy"
    assert httpx.get(f"{api_url()}/health", timeout=5).status_code == 200
