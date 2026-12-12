# Milestones - ai-pr-review-agent

> Generated from the Genesis plan (`.genesis/PLAN.md`) on 2026-12-12, before plan approval. Genesis is the source of truth; this file is updated whenever the tasks change.

## Principle

Every task ends with a **manual check**: a command a person runs and a result they can see. Each task also has a mandatory automated gate (pytest/playwright) that Genesis runs. The manual check does not replace the gate.

Every module a task touches gets a `python -m app.<module>` entry point for its manual check (a `__main__` demo inside the module, no separate scripts).

## Prerequisites for manual checks

- Docker (for `db` and `redis`), `uv`, Python 3.14; Node.js for M9.
- `.env` filled in from `.env.example`.
- From M2: an API key for the chat and embedding models, or a local OpenAI-compatible server (`base_url`). Manual checks spend a small amount of real money, capped by `DAILY_BUDGET_USD`.
- From M3: a test project on GitLab 19.2 in the allowlist, a bot PAT (`api` scope) and a test MR. For a real webhook, GitLab must be able to reach the URL.
- From M6: notes and comments are posted **only on the test MR**.

## Overview

| Milestone | Tasks | Outcome |
|---|---|---|
| **M1** Foundation and data | T-01-T-04 | The local stack runs: configuration, database with the full schema, audit log and daily budget. |
| **M2** Model access and secret safety | T-05-T-06 | The configured chat and embedding models answer; every call is masked, priced and guarded by the budget. |
| **M3** GitLab ingress | T-07-T-08 | A signed webhook enqueues a job; the agent reads a real MR from GitLab. |
| **M4** Code knowledge (RAG) | T-09-T-10 | The project is indexed and retrieval finds the right code. |
| **M5** Specialists and aggregator | T-11-T-17 | Each of the four agents reviews a diff and finds its planted issue; the aggregator merges and filters. |
| **M6** Automatic end-to-end review | T-18-T-21 | Opening an MR in GitLab automatically produces a review in `pending_approval`; a restart loses no work; size and budget limits hold. |
| **M7** Approval and publication (MVP) | T-22-T-24 | An approver approves through the REST API and the comments appear on the GitLab MR. |
| **M8** Operational readiness | T-25-T-27 | The whole stack runs in compose; the offline suite is green; quality is measured on the golden set. |
| **M9** Dashboard | T-28-T-29 | An approver works in the browser: login, queue, approve/reject, history, trace, costs. |

Milestone order: M1 -> M2 -> M3 -> M4 -> M5 -> M6 -> M7 -> M8 -> M9. T-07 (M3) and T-12 (M5) can start right after T-01.

## M1 - Foundation and data

**Outcome:** The local stack runs: configuration, database with the full schema, audit log and daily budget.

**Milestone demo:** `docker compose up -d db redis`, then `uv run python -m app.db`, `app.events tail` and `app.budget`.

### T-01 - Project foundation and configuration

- Risk: **low** | Depends on: - | Requirements: NFR-3, NFR-8, NFR-9
- Outcome: uv project with pinned deps installable on Python 3.14; typed Settings from env/.env; .env.example documents every variable; .env gitignored; offline pytest harness with fake LLM and fake GitLab
- Automated gate `tests`: `uv sync --locked && uv run pytest tests/test_config.py -q`
- Manual check:
  - `uv sync && uv run python -m app.config` -> Python 3.14; all settings in a table with secrets shown as ***; a missing required variable gives a clear error naming it

### T-02 - Compose (db, redis) and schema

- Risk: **high** | Depends on: T-01 | Requirements: FR-25, FR-27, FR-23, FR-5, NFR-7, AC-1
- Outcome: docker-compose db (timescaledb-ha) + redis with named volumes; idempotent schema: code_chunks (vector(EMBEDDING_DIMENSIONS), DiskANN cosine, simple tsvector GIN), agent_events hypertable with 7-day retention, reviews unique (project_id,mr_iid,head_sha), findings, hitl_decisions; apply_schema() and embedding-dimension mismatch check
- Automated gate `schema`: `docker compose up -d --wait db redis && uv run pytest tests/test_schema.py -q`
- Manual check:
  - `docker compose up -d db redis && uv run python -m app.db (run twice)` -> extensions timescaledb, vector and vectorscale, the five tables, hypertable and retention policy; the second run passes without errors
  - `docker compose exec db psql -U postgres -c '\dt'` -> the tables are visible in psql

### T-03 - agent_events (insert-only)

- Risk: **medium** | Depends on: T-02 | Requirements: FR-20, NFR-3, NFR-7
- Outcome: insert-only agent_events writer record_event(review_id|None, project, agent, type, model, tokens_in, tokens_out, cost_usd, latency_ms, outcome); no update/delete path; error text redacted so tokens/keys are never stored; tail/today_spend/events_for_review read helpers
- Automated gate `events`: `docker compose up -d --wait db redis && uv run pytest tests/test_events.py -q`
- Manual check:
  - `uv run python -m app.events demo && uv run python -m app.events tail` -> latest events in a table; the demo event shows every field and the Bearer token in its error text is redacted

### T-04 - BudgetGuard

- Risk: **medium** | Depends on: T-03 | Requirements: FR-22
- Outcome: BudgetGuard: before every LLM or embedding call, blocks with BudgetExceeded when today's UTC spend from agent_events is >= DAILY_BUDGET_USD (default 10); allows otherwise; one call may overshoot by its own cost
- Automated gate `budget`: `docker compose up -d --wait db redis && uv run pytest tests/test_budget.py -q`
- Manual check:
  - `uv run python -m app.budget` -> "today $X / $10.00 - allowed"
  - `DAILY_BUDGET_USD=0 uv run python -m app.budget` -> "blocked"

## M2 - Model access and secret safety

**Outcome:** The configured chat and embedding models answer; every call is masked, priced and guarded by the budget.

**Milestone demo:** `app.models chat`, then `app.events tail` shows the call with its cost; `app.masking` lets no secret through.

### T-05 - Model provider

- Risk: **medium** | Depends on: T-03, T-04 | Requirements: FR-23, FR-29, FR-22, FR-20, AC-23, AC-25
- Outcome: model provider: chat and embedding models built separately from 'provider:model' via LangChain init_chat_model/init_embeddings, each with optional base_url and own API key (any OpenAI-compatible server); EMBEDDING_REQUEST_DIMENSIONS toggles the dimensions param; returned vector size checked; price table with refuse-to-start for unpriced models (0 valid); every call guarded by BudgetGuard and recorded as llm.call/embedding.call with tokens and cost
- Automated gate `models`: `docker compose up -d --wait db redis && uv run pytest tests/test_models.py -q`
- Manual check:
  - `uv run python -m app.models chat "Say hello"` -> the model's reply, tokens and cost in USD
  - `uv run python -m app.models embed "def foo(): pass"` -> vector length 256
  - `uv run python -m app.events tail` -> llm.call and embedding.call events with cost
  - `unpriced model, then uv run python -m app.models chat hi` -> startup error naming the model

### T-06 - Secret masking

- Risk: **high** | Depends on: T-01 | Requirements: FR-9, NFR-4, AC-11
- Outcome: mask_secrets(text) replaces private keys, AWS/API-key/token patterns and high-entropy password/secret/token assignments before any LLM or embedding call
- Automated gate `masking`: `uv run pytest tests/test_masking.py -q`
- Manual check:
  - `uv run python -m app.masking tests/fixtures/secrets.diff` -> the diff with [MASKED:...] in place of the AWS key and the private key; ordinary code unchanged

## M3 - GitLab ingress

**Outcome:** A signed webhook enqueues a job; the agent reads a real MR from GitLab.

**Milestone demo:** `app.webhook send` returns 200 and a job appears in Redis; `app.gitlab mr <p> <iid>` shows the MR.

### T-07 - FastAPI app and webhook

- Risk: **high** | Depends on: T-01 | Requirements: FR-1, FR-2, FR-3, FR-4, FR-5, NFR-1, AC-2, AC-3, AC-17
- Outcome: FastAPI app (app/api.py) with GET /health and POST /webhook: Standard Webhooks HMAC-SHA256 verification (constant time, timestamp tolerance, X-Gitlab-Token rejected) before any work; allowlist; MR open/reopen/update-with-oldrev, draft ignored, draft->ready reviewed; push to default branch only; webhook-id SET NX 7d; enqueue review/index ARQ job; delete id and 503 on enqueue failure; < 1 s. Dev helper 'python -m app.webhook send' signs and posts a fixture payload
- Automated gate `webhook`: `uv run pytest tests/test_webhook.py -q`
- Manual check:
  - `uv run fastapi dev app/api.py, then uv run python -m app.webhook send tests/fixtures/mr_open.json` -> HTTP 200; the job is visible in Redis (docker compose exec redis redis-cli ZRANGE arq:queue 0 -1)
  - `same with --bad-signature, --stale and --token-only` -> HTTP 401, nothing new in the queue
  - `same webhook-id twice` -> one job in the queue
  - `optional: GitLab project webhook pointing at this URL` -> GitLab Recent events shows 200

### T-08 - GitLab client

- Risk: **medium** | Depends on: T-03 | Requirements: FR-7, FR-20, NFR-6
- Outcome: GitLab REST v4 client (httpx, PAT): MR, diff + diff_refs, notes, positioned discussions, existing discussions, current user, member access level; per-call timeout, 3 retries with exponential backoff, gitlab.call event per call; CLI 'python -m app.gitlab mr|access'
- Automated gate `gitlab`: `docker compose up -d --wait db redis && uv run pytest tests/test_gitlab.py -q`
- Manual check:
  - `uv run python -m app.gitlab mr <project> <iid> against a real test MR` -> title, state, draft, diff_refs, changed files and added/removed line counts
  - `uv run python -m app.gitlab access <project> <username>` -> access level, e.g. Maintainer (40)
  - `uv run python -m app.events tail` -> gitlab.call events with latency

## M4 - Code knowledge (RAG)

**Outcome:** The project is indexed and retrieval finds the right code.

**Milestone demo:** `app.ingest <p>` (second run embeds nothing), then `app.retrieval <p> "<identifier>"`.

### T-09 - Ingest

- Risk: **medium** | Depends on: T-05, T-06, T-08 | Requirements: FR-18, FR-19, FR-23, AC-26
- Outcome: CLI 'python -m app.ingest <project>' and '--rebuild': line chunking of text files (skip binary, large, ignore globs), masked embedding via model provider, content-hash skip, upsert; dimension mismatch aborts batch with no chunks written; reindex_paths() for push events incl. deleted files
- Automated gate `ingest`: `docker compose up -d --wait db redis && uv run pytest tests/test_ingest.py -q`
- Manual check:
  - `uv run python -m app.ingest <project>` -> stats: files, chunks, embedded, skipped
  - `run the same command again` -> embedded 0
  - `EMBEDDING_DIMENSIONS=768 uv run python -m app.ingest --rebuild` -> the table is recreated with the new size

### T-10 - Hybrid retrieval

- Risk: **medium** | Depends on: T-09 | Requirements: FR-17, AC-12
- Outcome: retrieve(project, query, k=8): DiskANN cosine ANN + simple tsvector search filtered by project, fused with RRF; CLI 'python -m app.retrieval <project> <query>'
- Automated gate `retrieval`: `docker compose up -d --wait db redis && uv run pytest tests/test_retrieval.py -q`
- Manual check:
  - `uv run python -m app.retrieval <project> "<function name>"` -> top-8 with file:lines and vector/FTS ranks; the chunk defining the function is among them

## M5 - Specialists and aggregator

**Outcome:** Each of the four agents reviews a diff and finds its planted issue; the aggregator merges and filters.

**Milestone demo:** `app.specialists.<agent> eval/golden/<diff>` for each agent; `app.aggregate` on sample findings.

### T-11 - Finding schema and shared runner

- Risk: **medium** | Depends on: T-05, T-06 | Requirements: FR-10, FR-11, NFR-5, AC-27
- Outcome: shared Finding contract and specialist runner: pydantic Finding with closed category enum (model-facing schema excludes agent_type/agreed_agents); run_specialist(agent, prompt, diff, chunks) masks input, wraps diff and chunks as delimited untrusted data, calls structured output with 120 s timeout and 3 retries, invalid output = failure, prompt version on llm.call; CLI demo with a minimal generic prompt
- Automated gate `runner`: `docker compose up -d --wait db redis && uv run pytest tests/test_specialist_runner.py -q`
- Manual check:
  - `uv run python -m app.specialists.runner tests/fixtures/sample.diff` -> validated findings as JSON from the real model
  - `same with --fake-invalid` -> "specialist failure: validation" (the fake model returns a category outside the list)

### T-12 - Graph state

- Risk: **medium** | Depends on: T-01 | Requirements: FR-6, FR-11
- Outcome: graph state: ReviewState TypedDict (review id, project, MR iid, head sha, diff, diff_refs, context chunks, findings with append reducer so parallel branches never overwrite, failed_agents, partial, kept findings, overall_confidence, status); demo runs an in-memory stub graph
- Automated gate `state`: `uv run pytest tests/test_state.py -q`
- Manual check:
  - `uv run python -m app.state` -> stub graph with 4 parallel branches, one failing; merged state holds the findings of the other three, failed_agents=[...] and partial=true

### T-13 - Security specialist and prompt

- Risk: **medium** | Depends on: T-11, T-12 | Requirements: FR-10, FR-11, NFR-5
- Outcome: security specialist + prompt: app/prompts/security.md (versioned; focus on injection, secrets, auth, crypto, unsafe-deserialization, input-validation, data-exposure, vulnerable-dependency; selective, evidenced, rationale+confidence required) and the security node (sets agent_type=security, writes findings into ReviewState, records itself as failed on error); golden diff(s) with one planted issue each: eval/golden/security-sql-injection.diff, eval/golden/security-hardcoded-secret.diff; CLI 'python -m app.specialists.security <diff> [--project P]'
- Automated gate `security`: `docker compose up -d --wait db redis && uv run pytest tests/test_specialist_security.py -q`
- Manual check:
  - `uv run python -m app.specialists.security eval/golden/security-sql-injection.diff --project <p>` -> findings table (severity, category, file:lines, summary, confidence); the planted issue is found

### T-14 - Quality specialist and prompt

- Risk: **medium** | Depends on: T-11, T-12 | Requirements: FR-10, FR-11, NFR-5
- Outcome: quality specialist + prompt: app/prompts/quality.md (versioned; focus on logic-error, error-handling, concurrency, resource-leak, performance, complexity; selective, evidenced, rationale+confidence required) and the quality node (sets agent_type=quality, writes findings into ReviewState, records itself as failed on error); golden diff(s) with one planted issue each: eval/golden/quality-off-by-one.diff; CLI 'python -m app.specialists.quality <diff> [--project P]'
- Automated gate `quality`: `docker compose up -d --wait db redis && uv run pytest tests/test_specialist_quality.py -q`
- Manual check:
  - `uv run python -m app.specialists.quality eval/golden/quality-off-by-one.diff --project <p>` -> findings table (severity, category, file:lines, summary, confidence); the planted issue is found

### T-15 - Tests specialist and prompt

- Risk: **medium** | Depends on: T-11, T-12 | Requirements: FR-10, FR-11, NFR-5
- Outcome: tests specialist + prompt: app/prompts/tests.md (versioned; focus on missing-test, weak-test; selective, evidenced, rationale+confidence required) and the tests node (sets agent_type=tests, writes findings into ReviewState, records itself as failed on error); golden diff(s) with one planted issue each: eval/golden/tests-missing-test.diff; CLI 'python -m app.specialists.tests <diff> [--project P]'
- Automated gate `tests`: `docker compose up -d --wait db redis && uv run pytest tests/test_specialist_tests.py -q`
- Manual check:
  - `uv run python -m app.specialists.tests eval/golden/tests-missing-test.diff --project <p>` -> findings table (severity, category, file:lines, summary, confidence); the planted issue is found

### T-16 - Docs specialist and prompt

- Risk: **medium** | Depends on: T-11, T-12 | Requirements: FR-10, FR-11, NFR-5
- Outcome: docs specialist + prompt: app/prompts/docs.md (versioned; focus on missing-doc, outdated-doc; selective, evidenced, rationale+confidence required) and the docs node (sets agent_type=docs, writes findings into ReviewState, records itself as failed on error); golden diff(s) with one planted issue each: eval/golden/docs-outdated-doc.diff; CLI 'python -m app.specialists.docs <diff> [--project P]'
- Automated gate `docs`: `docker compose up -d --wait db redis && uv run pytest tests/test_specialist_docs.py -q`
- Manual check:
  - `uv run python -m app.specialists.docs eval/golden/docs-outdated-doc.diff --project <p>` -> findings table (severity, category, file:lines, summary, confidence); the planted issue is found

### T-17 - Aggregator

- Risk: **medium** | Depends on: T-11 | Requirements: FR-12, AC-20, AC-27
- Outcome: aggregator: drop findings whose file is not in the diff; dedupe same file + overlapping lines + same category keeping highest confidence and listing other agents in agreed_agents; drop below MIN_FINDING_CONFIDENCE except CRITICAL; overall_confidence = mean of kept or 1.0; CLI prints kept/dropped with reasons
- Automated gate `aggregate`: `uv run pytest tests/test_aggregate.py -q`
- Manual check:
  - `uv run python -m app.aggregate tests/fixtures/findings_sample.json` -> kept and dropped findings with reasons (out-of-diff, duplicate -> agreed_agents, low-confidence), a low-confidence CRITICAL kept, and overall_confidence

## M6 - Automatic end-to-end review

**Outcome:** Opening an MR in GitLab automatically produces a review in `pending_approval`; a restart loses no work; size and budget limits hold.

**Milestone demo:** Worker and API running; open a real MR, then `app.reviews list` shows a review in `pending_approval`.

### T-18 - Checkpointer

- Risk: **medium** | Depends on: T-02, T-12 | Requirements: FR-6, FR-27, AC-5
- Outcome: checkpointer: LangGraph AsyncPostgresSaver on the compose database, tables set up idempotently, thread_id = review id; interrupted thread resumes from last completed node; delete_checkpoints(review_ids); CLI demo with stop/resume and list
- Automated gate `checkpoint`: `docker compose up -d --wait db redis && uv run pytest tests/test_checkpoint.py -q`
- Manual check:
  - `uv run python -m app.checkpoint demo --stop-after specialists` -> stops after the parallel nodes
  - `uv run python -m app.checkpoint demo --resume` -> only aggregate and hitl_gate run
  - `uv run python -m app.checkpoint list` -> threads and the last completed node of each

### T-19 - Review graph wiring

- Risk: **medium** | Depends on: T-08, T-10, T-13, T-14, T-15, T-16, T-17, T-18 | Requirements: FR-6, FR-11, AC-4, AC-5, AC-6
- Outcome: review graph wiring: fetch_mr -> build_context (masked retrieval) -> security|quality|tests|docs in parallel -> aggregate -> hitl_gate on checkpointed ReviewState; reviews and findings persisted; partial review completes; CLI 'python -m app.graph <project> <iid>' and 'python -m app.reviews list|show'
- Automated gate `graph`: `docker compose up -d --wait db redis && uv run pytest tests/test_graph.py -q`
- Manual check:
  - `uv run python -m app.graph <project> <iid> against a real test MR` -> per-node progress, final findings and state pending_approval
  - `uv run python -m app.reviews list / show <id>` -> the review row and its findings
  - `uv run python -m app.events tail` -> spans and the four llm.call events with cost

### T-20 - Review gates (size, budget, HITL, supersede)

- Risk: **high** | Depends on: T-19 | Requirements: FR-8, FR-13, FR-14, FR-22, FR-28, AC-7, AC-9, AC-10, AC-14, AC-20
- Outcome: review gates in the graph: MAX_DIFF_LINES skip (no LLM/embedding calls, skipped_too_large, one note), BudgetGuard block -> budget_exceeded + one note, status notes posted directly, HITL gate (AUTO_PUBLISH only if not partial, no CRITICAL, confidence >= threshold -> approved), new head supersedes older unpublished reviews
- Automated gate `gates`: `docker compose up -d --wait db redis && uv run pytest tests/test_review_gates.py -q`
- Manual check:
  - `MAX_DIFF_LINES=5 uv run python -m app.graph <p> <iid>` -> skipped_too_large; the 'too large' note is visible on the GitLab MR; events tail shows no LLM calls
  - `DAILY_BUDGET_USD=0 uv run python -m app.graph <p> <iid>` -> budget_exceeded and one note on the MR
  - `AUTO_PUBLISH=true on a clean MR` -> state approved; with a CRITICAL finding it stays pending_approval
  - `new commit on the MR, then app.graph again` -> reviews list shows the older review as superseded

### T-21 - ARQ worker

- Risk: **medium** | Depends on: T-07, T-20 | Requirements: FR-4, FR-19, FR-27, FR-29, NFR-6, AC-18, AC-23, AC-24
- Outcome: ARQ worker: review job, index job (push reindex), startup checks (schema apply, price table, embedding dims), 15-minute stuck-review sweep -> failed, daily cleanup of reviews/findings/decisions/checkpoints older than 7 days
- Automated gate `worker`: `docker compose up -d --wait db redis && uv run pytest tests/test_worker.py -q`
- Manual check:
  - `uv run arq app.worker.WorkerSettings and uv run fastapi dev app/api.py; open or update a real MR (or app.webhook send)` -> the worker picks up the job; reviews list shows a new review in pending_approval with no manual step
  - `restart the worker during a review` -> the review completes after the restart
  - `push to the default branch` -> the index job log shows only the changed files reindexed

## M7 - Approval and publication (MVP)

**Outcome:** An approver approves through the REST API and the comments appear on the GitLab MR.

**Milestone demo:** `curl .../approve` posts inline comments and a summary on the MR; on failure `publish_failed`, then `/publish`.

### T-22 - REST API: auth and reads

- Risk: **high** | Depends on: T-21 | Requirements: FR-15, FR-21, FR-24, FR-31, NFR-3, AC-13, AC-19, AC-22
- Outcome: REST read API on app/api.py: Bearer GitLab token validated via /api/v4/user (never logged/stored), Reporter+ read checks, GET /reviews (pending + filtered history, readable projects only), GET /reviews/{id} with findings and total cost, GET /reviews/{id}/events in time order, GET /costs; same startup checks as worker
- Automated gate `api-read`: `docker compose up -d --wait db redis && uv run pytest tests/test_api_read.py -q`
- Manual check:
  - `http://localhost:8000/docs` -> Swagger UI with all read endpoints
  - `curl -H "Authorization: Bearer $MY_TOKEN" localhost:8000/reviews?state=pending_approval` -> JSON list of reviews
  - `/reviews/{id}, /reviews/{id}/events, /costs` -> details with cost, events in time order, spend
  - `no token, or a token without access` -> 401 / 403

### T-23 - REST API: decisions

- Risk: **high** | Depends on: T-22 | Requirements: FR-5, FR-15, FR-24, AC-8, AC-21
- Outcome: decision endpoints (Maintainer+): approve as-is or with finding subset, reject with reason, retry failed/budget_exceeded; 409 on wrong state, 409 + superseded if MR closed, 403 for Developer; insert-only decisions with username/timestamp/reason; approve sets approved and enqueues the 'publish' ARQ job without waiting
- Automated gate `api-decisions`: `docker compose up -d --wait db redis && uv run pytest tests/test_api_decisions.py -q`
- Manual check:
  - `curl -X POST .../reviews/{id}/approve -d '{"finding_ids":[...]}' with a Maintainer token` -> 200, state approved, hitl_decisions row with username, publish job in Redis
  - `same request again` -> 409
  - `reject with a reason` -> rejected, reason stored
  - `Developer token` -> 403
  - `retry a failed review` -> the review runs again and reaches pending_approval

### T-24 - Publish job and publish again

- Risk: **high** | Depends on: T-08, T-23 | Requirements: FR-13, FR-16, FR-32, AC-8, AC-14, AC-32
- Outcome: ARQ publish job without LLM calls + POST /reviews/{id}/publish (Maintainer+, only publish_failed): inline discussions on changed lines via diff_refs, unchanged-line findings in summary, one summary note (note id stored; 'Changes requested' on HIGH/CRITICAL), fingerprint skip of posted findings, retries then publish_failed with error event, superseded if MR closed or newer head; never approves or merges
- Automated gate `publish`: `docker compose up -d --wait db redis && uv run pytest tests/test_publish.py -q`
- Manual check:
  - `worker running; approve a review through the API` -> inline comments on the correct lines and a summary starting 'Changes requested' (HIGH/CRITICAL) on the GitLab MR; state published
  - `approve with an invalid PAT` -> publish_failed; the error is visible in /reviews/{id}/events
  - `fix the PAT, then POST /reviews/{id}/publish` -> published, no duplicate comments, exactly one summary

## M8 - Operational readiness

**Outcome:** The whole stack runs in compose; the offline suite is green; quality is measured on the golden set.

**Milestone demo:** `docker compose up -d --build` is healthy; `pytest` without network is green; `app.evaluate` scores at least 4/5.

### T-25 - api and worker in compose

- Risk: **medium** | Depends on: T-24 | Requirements: FR-25, AC-1
- Outcome: Dockerfile and compose api + worker services; schema re-applied on every start; stack healthy and survives restart
- Automated gate `compose`: `docker compose up -d --build --wait db redis api worker && uv run pytest tests/test_compose.py -q`
- Manual check:
  - `docker compose up -d --build && docker compose ps` -> all services healthy
  - `curl localhost:8000/health; docker compose restart api worker` -> healthy again after the restart
  - `real MR with the whole stack running in compose` -> the review reaches pending_approval

### T-26 - Offline end-to-end and full suite

- Risk: **medium** | Depends on: T-24 | Requirements: AC-3, AC-16, AC-25, NFR-8, NFR-2
- Outcome: offline end-to-end: signed webhook -> worker -> review -> approve -> publish with fakes; two deliveries with same key -> one review, at most one publication; review + ingest via base_url to fake OpenAI-compatible server; full suite passes with no network and no API keys
- Automated gate `e2e`: `docker compose up -d --wait db redis && env -u OPENAI_API_KEY uv run pytest -q`
- Manual check:
  - `network off; env -u OPENAI_API_KEY uv run pytest -q` -> the whole suite is green
  - `uv run python tests/fake_openai.py; point base_url at it and run app.graph and app.ingest` -> the fake server log shows every request

### T-27 - Evaluation on the golden set

- Risk: **medium** | Depends on: T-19 | Requirements: FR-26, AC-15
- Outcome: eval command over the 5 golden diffs created by the specialist tasks: reports detection by agent type, file and overlapping lines; scoring tested offline; the real-LLM run (AC-15, >= 4/5) is manual and recorded as proof
- Automated gate `eval`: `uv run pytest tests/test_evaluate.py -q`
- Manual check:
  - `uv run python -m app.evaluate` -> a 5-row table (diff, expected agent, detected yes/no, file:lines) and a summary such as '4/5'

## M9 - Dashboard

**Outcome:** An approver works in the browser: login, queue, approve/reject, history, trace, costs.

**Milestone demo:** http://localhost:3000: login, approve 2 of 3, the comments are on the MR; Costs matches `/costs`.

### T-28 - Dashboard: login and approval queue

- Risk: **high** | Depends on: T-24 | Requirements: FR-30, NFR-3, AC-28, AC-29
- Outcome: Next.js TypeScript dashboard: token login checked against API and kept only in httpOnly SameSite=Strict cookie, logout, approval queue with review detail, approve all/subset, reject with required reason, publish again for publish_failed; server-side API calls only
- Automated gate `dashboard-auth`: `cd dashboard && npm ci && npm run build && npx playwright test tests/auth-queue.spec.ts`
- Manual check:
  - `cd dashboard && npm run dev, open http://localhost:3000` -> login with a GitLab token; DevTools shows an httpOnly cookie and empty localStorage
  - `queue -> review -> approve 2 of 3 findings` -> exactly 2 comments appear on the GitLab MR
  - `reject without a reason` -> the button is disabled
  - `log in as a Developer and approve` -> a visible 403 error

### T-29 - Dashboard: history, trace, costs, compose

- Risk: **medium** | Depends on: T-28, T-25 | Requirements: FR-30, FR-25, AC-30, AC-31
- Outcome: dashboard history (project/state filters), per-review trace, costs page (today vs budget, per agent, per day); dashboard compose service reaching the API over the compose network
- Automated gate `dashboard-pages`: `cd dashboard && npm run build && npx playwright test tests/pages.spec.ts`
- Automated gate `dashboard-compose`: `docker compose up -d --build --wait && docker compose exec -T dashboard node -e "fetch(process.env.API_URL+'/health').then(r=>process.exit(r.ok?0:1))"`
- Manual check:
  - `History, Trace and Costs pages` -> filters work; events in time order with cost; totals match GET /costs
  - `docker compose up -d, open http://localhost:3000` -> the dashboard runs from its container and reaches the API
