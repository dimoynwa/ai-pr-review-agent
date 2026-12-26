# Milestones - ai-pr-review-agent

> Generated from the Genesis plan (`.genesis/PLAN.md`) on 2026-12-12, before plan approval; amended on 2026-12-12 for codeatlas graph context instead of vector retrieval in reviews, with the embedding stack kept dormant for a later RAG phase (DECISION-e2c20be7, superseding DECISION-5fc74644); amended on 2026-12-26 for Grode, used as a locked Python library, instead of codeatlas (DECISION-1f1dad99). Genesis is the source of truth; this file is updated whenever the tasks change.

## Principle

Every task ends with a **manual check**: a command a person runs and a result they can see. Each task also has a mandatory automated gate (pytest/playwright) that Genesis runs. The manual check does not replace the gate.

Every module a task touches gets a `python -m app.<module>` entry point for its manual check (a `__main__` demo inside the module, no separate scripts).

## Prerequisites for manual checks

- Docker (for `db` and `redis`), `uv`, Python 3.14; Node.js for M9.
- `.env` filled in from `.env.example`.
- From M2: an API key for the chat model, or a local OpenAI-compatible server (`base_url`). Manual checks spend a small amount of real money, capped by `DAILY_BUDGET_USD`.
- From M3: a test project on GitLab 19.2 in the allowlist, a bot PAT (`api` scope) and a test MR. For a real webhook, GitLab must be able to reach the URL.
- From M4: read access to the Grode repository for `uv sync` (it is a git dependency locked in `uv.lock`); no separate install.
- From M6: notes and comments are posted **only on the test MR**.

## Overview

| Milestone | Tasks | Outcome |
|---|---|---|
| **M1** Foundation and data | T-01-T-04 | The local stack runs: configuration, database with the full schema, audit log and daily budget. |
| **M2** Model access and secret safety | T-05-T-06 | The configured chat and embedding models answer (reviews use chat only; embeddings stay dormant for the RAG phase); every call is masked, priced and guarded by the budget. |
| **M3** GitLab ingress | T-07-T-08 | A signed webhook enqueues a job; the agent reads a real MR from GitLab. |
| **M4** Code graph context (Grode) | T-31, T-33-T-36 | Push events are ignored; a real MR gets graph context from its head and base commits. The dormant vector stack stays. |
| **M5** Specialists and aggregator | T-11-T-17 | Each of the four agents reviews a diff and finds its planted issue; the aggregator merges and filters. |
| **M6** Automatic end-to-end review | T-18-T-21 | Opening an MR in GitLab automatically produces a review in `pending_approval`; a restart loses no work; size and budget limits hold. |
| **M7** Approval and publication (MVP) | T-22-T-24 | An approver approves through the REST API and the comments appear on the GitLab MR. |
| **M8** Operational readiness | T-25-T-27 | The whole stack runs in compose; the offline suite is green; quality is measured on the golden set. |
| **M9** Dashboard | T-28-T-29 | An approver works in the browser: login, queue, approve/reject, history, trace, costs. |
| Later phase: RAG pipeline | not planned yet | `ingest` of the default branch into `code_chunks`, hybrid retrieval over it as a second ContextRetriever, push reindex (FR-18 ingest part, FR-19, AC-26 ingest part). Uses the embedding model, `code_chunks` and the dimension check that already exist; push routing comes back from git tag `vector-rag-baseline`. |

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

## M4 - Code graph context (Grode)

**Outcome:** Push events are ignored, and a real MR gets a small, relevant review context from Grode graphs of its head and base commits. The embedding model, `code_chunks` and the dimension check stay, unused by reviews, for the later RAG phase.

**Milestone demo:** `app.codegraph build <p> <sha>` (second run is a cache hit), then `app.context <p> <iid>` on a real MR.

T-09 (ingest) and T-10 (hybrid retrieval) were rejected and replaced by T-34 and T-35 (DECISION-5fc74644, `docs/spikes/codeatlas-graph-context.md`); ingest and retrieval return in the later RAG phase. T-32 (remove embeddings) was rejected: the embedding stack stays dormant (DECISION-e2c20be7). T-36 holds the retriever-neutral `ReviewContext` (DECISION-7f376d09). On 2026-12-26 Grode replaced codeatlas (DECISION-1f1dad99): T-34 builds the graph with the locked Grode library and renames the T-31 column `codeatlas_version` to `grode_version`; T-35 is `GrodeRetriever`. Grode must first provide an index entry point that includes tests, a public query API and a tag to lock. The codeatlas spike stays in `docs/spikes/` as history.

### T-31 - Add the code graph cache to the schema

- Risk: **medium** | Depends on: T-02 | Requirements: FR-25, FR-27, FR-35, AC-1
- Outcome: add the code graph cache and the review context column to the schema (follow-up to T-02): schema.sql gets a new table code_graphs (project_id, sha, codeatlas_version, graph bytea gzip, created_at; primary key (project_id, sha); index on created_at for the 7-day cleanup run by T-21) and a nullable reviews.context jsonb column (ADD COLUMN IF NOT EXISTS) for the stored review context; app.db lists code_graphs among the expected tables. code_chunks, the vector and vectorscale extensions, apply_schema(conn, dimensions) and the embedding-dimension startup check stay unchanged (dormant for the RAG phase, DECISION-e2c20be7)
- Automated gate `schema`: `docker compose up -d --wait db redis && uv run pytest tests/test_schema.py -q`
- Manual check:
  - `docker compose up -d db redis && uv run python -m app.db (run twice)` -> extensions timescaledb, vector, vectorscale; tables agent_events, code_chunks, code_graphs, findings, hitl_decisions, reviews; hypertable and retention policy; the dimension check passes; the second run passes
  - `on a volume created by the earlier schema, uv run python -m app.db` -> code_graphs and reviews.context added, existing rows kept
  - `docker compose exec db psql -U postgres -c '\d code_graphs'` -> the columns, the primary key and the created_at index

### T-32 - Remove embeddings from models and config (rejected)

- Rejected on 2026-12-12 (DECISION-e2c20be7): the embedding model, its settings, `Models.embed` and the vector-size check stay in the code, dormant until the RAG phase.

### T-33 - Remove push handling from the webhook

- Risk: **medium** | Depends on: T-07 | Requirements: FR-1, FR-4, FR-19, AC-17
- Outcome: remove push handling from the webhook (follow-up to T-07): route() handles merge_request only; a Push Hook to any branch is acknowledged with 200 and enqueues nothing; the index job, tests/fixtures/push.json and the Push Hook header logic of the dev helper go; a test sends an inline signed push payload and sees it ignored; docs/gitlab-setup.md asks only for Merge request events; the Postman push request is removed or turned into an 'ignored' check; signature verification is untouched
- Automated gate `webhook`: `uv run pytest tests/test_webhook.py -q`
- Manual check:
  - `uv run fastapi dev app/api.py, then uv run python -m app.webhook send tests/fixtures/mr_open.json` -> HTTP 200 and one review job in Redis
  - `a signed push payload ({"object_kind": "push"} for an allowlisted project) sent with app.webhook send` -> HTTP 200 ignored; docker compose exec redis redis-cli ZRANGE arq:queue 0 -1 shows no new job

### T-34 - Graph of a commit

- Risk: **high** | Depends on: T-08, T-31 | Requirements: FR-18, FR-20, FR-35, FR-36, FR-37, NFR-6, AC-35, AC-37
- Outcome: graph of a commit with Grode (DECISION-1f1dad99): Grode added to pyproject.toml as a git dependency on its GitLab/GitHub repository, locked to one commit in uv.lock; GitLab.archive(project, sha) streams repository/archive.tar.gz?sha=<sha> with the client's timeout and retries, an ARCHIVE_MAX_BYTES limit and a gitlab.call event; extraction into a fresh temporary directory with tarfile filter 'data', never executed, removed afterwards; grode.index(root, out, include_tests=True, workers=1) runs in a spawned child process with GRODE_TIMEOUT_SECONDS (the child is killed on expiry) and its run report gives nodes, edges and file errors; a grode.index event (latency, nodes, outcome); the graph is stored gzip in code_graphs with the Grode version (locked commit + GRAPH_SCHEMA_VERSION); the T-31 column codeatlas_version is renamed grode_version idempotently in schema.sql; a cache hit for the same (project_id, sha) and version downloads nothing, another version rebuilds, concurrent builds leave one row; helpers grode_version() (also printed by the CLI and used by T-25) and delete_graphs_older_than(days) for the T-21 cleanup; settings GRODE_TIMEOUT_SECONDS and ARCHIVE_MAX_BYTES in config and .env.example; a small fixture Java project tests/fixtures/java_repo (head and base) is packed into archives at test time; tests index it with the locked Grode, no network
- Automated gate `codegraph`: `docker compose up -d --wait db redis && uv run pytest tests/test_codegraph.py tests/test_gitlab.py tests/test_config.py tests/test_schema.py -q`
- Manual check:
  - `uv run python -m app.codegraph build <project> <sha> against a real project` -> archive size and download time, index time, nodes and edges, Grode version, stored gzip size
  - `the same command again` -> 'cache hit', no download
  - `GRODE_TIMEOUT_SECONDS=1 uv run python -m app.codegraph build <project> <other sha>` -> timeout reported, nothing stored, temporary directory gone
  - `uv run python -m app.events tail` -> gitlab.call (archive) and grode.index events with latency

### T-35 - Review context from the graph

- Risk: **medium** | Depends on: T-34, T-36 | Requirements: FR-17, FR-33, FR-34, FR-37, AC-12, AC-33, AC-34
- Outcome: review context: map_diff(diff, head graph, base graph) turns hunks into touched new-side and removed old-side lines and classifies methods by span as modified, added or deleted, excluding implicit and Lombok-generated members (Grode synthetic); files Grode does not index (YAML, properties, Gradle, SQL) map to no method, small ones (CONTEXT_FILE_MAX_BYTES) are read from the head snapshot; GrodeRetriever.retrieve(project_id, diff_refs, diffs), the first ContextRetriever (T-36), returns a ReviewContext that gives per changed method its source sliced by span, up to CONTEXT_MAX_CALLERS direct callers with source (callers in the diff not repeated), endpoints reaching it, I/O it reaches, covering tests, and for a deleted method the base callers that survive into head; 'no static callers; may be framework-invoked' wording naming the Grode role tag (controller, scheduled, bean, middleware, aspect) when there is one, and a 'callers may be incomplete' note when Grode has unresolved call sites that may reach the method; queries in-process through Grode's public query API, each graph loaded once per review, one grode.query event per graph; the MAX_CONTEXT_TOKENS cap through ReviewContext.cap() (T-36); storage form ReviewContext.to_json(); T-35 alone owns the fallback: a graph build or query failure gives diff-only context with a 'graph context unavailable' note; the codeatlas wording in app/review_context.py docstrings becomes retriever-neutral; settings in config and .env.example; '--json' writes the context for the specialist CLIs
- Automated gate `context`: `docker compose up -d --wait db redis && uv run pytest tests/test_context.py tests/test_config.py -q`
- Manual check:
  - `uv run python -m app.context <project> <iid> against a real MR` -> changed methods (kind, file:lines) and per method callers, endpoints, I/O, covering tests and surviving base callers; framework-invoked methods labelled; token estimate against the cap
  - `MAX_CONTEXT_TOKENS=500 uv run python -m app.context <project> <iid>` -> capped, remaining methods by title only
  - `the same command again` -> graphs from the cache, no download
  - `uv run python -m app.events tail` -> at most one grode.query event per graph

### T-36 - Retriever-neutral review context

- Risk: **low** | Depends on: T-01 | Requirements: FR-10, FR-34, AC-34
- Outcome: context retriever contract (DECISION-7f376d09): ContextItem(kind, title, text) and ReviewContext(items, capped, source) dataclasses; ReviewContext.render() gives the delimited untrusted-data text the specialists receive, one section per item with its kind and title; ReviewContext.cap(max_tokens) keeps items in order up to the limit, lists the rest by title only and sets capped; to_json()/from_json() for storage in reviews.context; ContextRetriever Protocol with async retrieve(project_id, diff_refs, diffs) -> ReviewContext. No registry, factory or setting to choose a retriever until a second implementation exists
- Automated gate `review_context`: `uv run pytest tests/test_review_context.py -q`
- Manual check:
  - `uv run python -m app.review_context demo` -> a sample ReviewContext rendered as the specialists see it
  - `uv run python -m app.review_context demo --max-tokens 50` -> capped=true and the remaining items listed by title

## M5 - Specialists and aggregator

**Outcome:** Each of the four agents reviews a diff and finds its planted issue; the aggregator merges and filters.

**Milestone demo:** `app.specialists.<agent> eval/golden/<diff>` for each agent; `app.aggregate` on sample findings.

### T-11 - Finding schema and shared runner

- Risk: **medium** | Depends on: T-05, T-06, T-36 | Requirements: FR-10, FR-11, NFR-5, AC-27
- Outcome: shared Finding contract and specialist runner: pydantic Finding with closed category enum (model-facing schema excludes agent_type/agreed_agents); run_specialist(agent, prompt, diff, context: ReviewContext (T-36)) masks input (through Models), wraps the diff and context.render() as delimited untrusted data, calls structured output with 120 s timeout and 3 retries, invalid output = failure, prompt version on llm.call; CLI demo with a minimal generic prompt
- Automated gate `runner`: `docker compose up -d --wait db redis && uv run pytest tests/test_specialist_runner.py -q`
- Manual check:
  - `uv run python -m app.specialists.runner tests/fixtures/sample.diff` -> validated findings as JSON from the real model
  - `same with --fake-invalid` -> "specialist failure: validation" (the fake model returns a category outside the list)

### T-12 - Graph state

- Risk: **medium** | Depends on: T-01, T-36 | Requirements: FR-6, FR-11
- Outcome: graph state: ReviewState TypedDict (review id, project, MR iid, head sha, diff, diff_refs, review context (ReviewContext, T-36), findings with append reducer so parallel branches never overwrite, failed_agents, partial, kept findings, overall_confidence, status); demo runs an in-memory stub graph
- Automated gate `state`: `uv run pytest tests/test_state.py -q`
- Manual check:
  - `uv run python -m app.state` -> stub graph with 4 parallel branches, one failing; merged state holds the findings of the other three, failed_agents=[...] and partial=true

### T-13 - Security specialist and prompt

- Risk: **medium** | Depends on: T-11, T-12 | Requirements: FR-10, FR-11, NFR-5
- Outcome: security specialist + prompt: app/prompts/security.md (versioned; focus on injection, secrets, auth, crypto, unsafe-deserialization, input-validation, data-exposure, vulnerable-dependency; selective, evidenced, rationale+confidence required; explains the review context sections: callers, endpoints, I/O, covering tests, surviving base callers, and that 'may be framework-invoked' is not dead code) and the security node (sets agent_type=security, writes findings into ReviewState, records itself as failed on error); golden diff(s) with one planted issue each: eval/golden/security-sql-injection.diff, eval/golden/security-hardcoded-secret.diff; CLI 'python -m app.specialists.security <diff> [--context FILE]' (FILE: review context JSON from 'python -m app.context ... --json')
- Automated gate `security`: `docker compose up -d --wait db redis && uv run pytest tests/test_specialist_security.py -q`
- Manual check:
  - `uv run python -m app.specialists.security eval/golden/security-sql-injection.diff [--context <file>]` -> findings table (severity, category, file:lines, summary, confidence); the planted issue is found

### T-14 - Quality specialist and prompt

- Risk: **medium** | Depends on: T-11, T-12 | Requirements: FR-10, FR-11, NFR-5
- Outcome: quality specialist + prompt: app/prompts/quality.md (versioned; focus on logic-error, error-handling, concurrency, resource-leak, performance, complexity; selective, evidenced, rationale+confidence required; explains the review context sections: callers, endpoints, I/O, covering tests, surviving base callers, and that 'may be framework-invoked' is not dead code) and the quality node (sets agent_type=quality, writes findings into ReviewState, records itself as failed on error); golden diff(s) with one planted issue each: eval/golden/quality-off-by-one.diff; CLI 'python -m app.specialists.quality <diff> [--context FILE]' (FILE: review context JSON from 'python -m app.context ... --json')
- Automated gate `quality`: `docker compose up -d --wait db redis && uv run pytest tests/test_specialist_quality.py -q`
- Manual check:
  - `uv run python -m app.specialists.quality eval/golden/quality-off-by-one.diff [--context <file>]` -> findings table (severity, category, file:lines, summary, confidence); the planted issue is found

### T-15 - Tests specialist and prompt

- Risk: **medium** | Depends on: T-11, T-12 | Requirements: FR-10, FR-11, NFR-5
- Outcome: tests specialist + prompt: app/prompts/tests.md (versioned; focus on missing-test, weak-test; selective, evidenced, rationale+confidence required; explains the review context sections: callers, endpoints, I/O, covering tests, surviving base callers, and that 'may be framework-invoked' is not dead code; uses the covering tests in the context as evidence for missing-test and weak-test) and the tests node (sets agent_type=tests, writes findings into ReviewState, records itself as failed on error); golden diff(s) with one planted issue each: eval/golden/tests-missing-test.diff; CLI 'python -m app.specialists.tests <diff> [--context FILE]' (FILE: review context JSON from 'python -m app.context ... --json')
- Automated gate `tests`: `docker compose up -d --wait db redis && uv run pytest tests/test_specialist_tests.py -q`
- Manual check:
  - `uv run python -m app.specialists.tests eval/golden/tests-missing-test.diff [--context <file>]` -> findings table (severity, category, file:lines, summary, confidence); the planted issue is found

### T-16 - Docs specialist and prompt

- Risk: **medium** | Depends on: T-11, T-12 | Requirements: FR-10, FR-11, NFR-5
- Outcome: docs specialist + prompt: app/prompts/docs.md (versioned; focus on missing-doc, outdated-doc; selective, evidenced, rationale+confidence required; explains the review context sections: callers, endpoints, I/O, covering tests, surviving base callers, and that 'may be framework-invoked' is not dead code) and the docs node (sets agent_type=docs, writes findings into ReviewState, records itself as failed on error); golden diff(s) with one planted issue each: eval/golden/docs-outdated-doc.diff; CLI 'python -m app.specialists.docs <diff> [--context FILE]' (FILE: review context JSON from 'python -m app.context ... --json')
- Automated gate `docs`: `docker compose up -d --wait db redis && uv run pytest tests/test_specialist_docs.py -q`
- Manual check:
  - `uv run python -m app.specialists.docs eval/golden/docs-outdated-doc.diff [--context <file>]` -> findings table (severity, category, file:lines, summary, confidence); the planted issue is found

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

- Risk: **medium** | Depends on: T-08, T-35, T-13, T-14, T-15, T-16, T-17, T-18 | Requirements: FR-6, FR-11, AC-4, AC-5, AC-6, FR-17, FR-34, FR-37, AC-34, AC-37
- Outcome: review graph wiring: fetch_mr -> build_context (GrodeRetriever from T-35 for head_sha and base_sha, its ReviewContext stored in reviews.context via to_json(); the diff-only fallback is T-35's) -> security|quality|tests|docs in parallel -> aggregate -> hitl_gate on checkpointed ReviewState; reviews and findings persisted; partial review completes; CLI 'python -m app.graph <project> <iid>' and 'python -m app.reviews list|show'
- Automated gate `graph`: `docker compose up -d --wait db redis && uv run pytest tests/test_graph.py -q`
- Manual check:
  - `uv run python -m app.graph <project> <iid> against a real test MR` -> per-node progress, final findings and state pending_approval
  - `uv run python -m app.reviews list / show <id>` -> the review row, its findings and a summary of its review context (changed methods, callers)
  - `uv run python -m app.events tail` -> spans and the four llm.call events with cost

### T-20 - Review gates (size, budget, HITL, supersede)

- Risk: **high** | Depends on: T-19 | Requirements: FR-8, FR-13, FR-14, FR-22, FR-28, AC-7, AC-9, AC-10, AC-14, AC-20
- Outcome: review gates in the graph: MAX_DIFF_LINES skip checked before build_context (no LLM call, no archive download, no Grode run, skipped_too_large, one note), BudgetGuard block (no LLM call) -> budget_exceeded + one note, status notes posted directly, HITL gate (AUTO_PUBLISH only if not partial, no CRITICAL, confidence >= threshold -> approved), new head supersedes older unpublished reviews
- Automated gate `gates`: `docker compose up -d --wait db redis && uv run pytest tests/test_review_gates.py -q`
- Manual check:
  - `MAX_DIFF_LINES=5 uv run python -m app.graph <p> <iid>` -> skipped_too_large; the 'too large' note is visible on the GitLab MR; events tail shows no llm.call, archive download or grode events
  - `DAILY_BUDGET_USD=0 uv run python -m app.graph <p> <iid>` -> budget_exceeded and one note on the MR
  - `AUTO_PUBLISH=true on a clean MR` -> state approved; with a CRITICAL finding it stays pending_approval
  - `new commit on the MR, then app.graph again` -> reviews list shows the older review as superseded

### T-21 - ARQ worker

- Risk: **medium** | Depends on: T-07, T-20 | Requirements: FR-4, FR-27, FR-29, NFR-6, AC-18, AC-23, AC-24, FR-35, FR-36
- Outcome: ARQ worker: review job (no index job), startup checks (schema apply with the embedding-dimension check kept from T-02, price table for the chat and embedding models), 15-minute stuck-review sweep -> failed, daily cleanup of reviews/findings/decisions/checkpoints and cached code_graphs older than 7 days
- Automated gate `worker`: `docker compose up -d --wait db redis && uv run pytest tests/test_worker.py -q`
- Manual check:
  - `uv run arq app.worker.WorkerSettings and uv run fastapi dev app/api.py; open or update a real MR (or app.webhook send)` -> the worker picks up the job; reviews list shows a new review in pending_approval with no manual step
  - `restart the worker during a review` -> the review completes after the restart

## M7 - Approval and publication (MVP)

**Outcome:** An approver approves through the REST API and the comments appear on the GitLab MR.

**Milestone demo:** `curl .../approve` posts inline comments and a summary on the MR; on failure `publish_failed`, then `/publish`.

### T-22 - REST API: auth and reads

- Risk: **high** | Depends on: T-21 | Requirements: FR-15, FR-21, FR-24, FR-31, NFR-3, AC-13, AC-19, AC-22
- Outcome: REST read API on app/api.py: Bearer GitLab token validated via /api/v4/user (never logged/stored), Reporter+ read checks, GET /reviews (pending + filtered history, readable projects only), GET /reviews/{id} with findings and total cost, GET /reviews/{id}/events in time order, GET /costs; same startup checks as the worker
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

- Risk: **medium** | Depends on: T-24 | Requirements: FR-25, AC-1, FR-36, AC-36
- Outcome: Dockerfile and compose api + worker services; the image installs dependencies with uv sync --locked, so Grode comes at the commit locked in uv.lock; if the Grode repository is private it is read with a token passed as a BuildKit build secret (never stored in an image layer; .env.example documents the variable name); schema re-applied on every start; stack healthy and survives restart
- Automated gate `compose`: `docker compose up -d --build --wait db redis api worker && uv run pytest tests/test_compose.py -q`
- Manual check:
  - `docker compose up -d --build && docker compose ps` -> all services healthy
  - `docker compose exec worker uv run python -m app.codegraph version` -> the Grode commit locked in uv.lock
  - `curl localhost:8000/health; docker compose restart api worker` -> healthy again after the restart
  - `real MR with the whole stack running in compose` -> the review reaches pending_approval with graph context

### T-26 - Offline end-to-end and full suite

- Risk: **medium** | Depends on: T-24 | Requirements: AC-3, AC-16, AC-25, NFR-8, NFR-2
- Outcome: offline end-to-end: signed webhook -> worker -> review (graphs built from fixture archives served by the fake GitLab client with the locked Grode, no network) -> approve -> publish with fakes; two deliveries with same key -> one review, at most one publication; a review via the chat base_url to the fake OpenAI-compatible server; full suite passes with no network and no API keys
- Automated gate `e2e`: `docker compose up -d --wait db redis && env -u OPENAI_API_KEY uv run pytest -q`
- Manual check:
  - `network off; env -u OPENAI_API_KEY uv run pytest -q` -> the whole suite is green
  - `uv run python tests/fake_openai.py; point the chat base_url at it and run app.graph` -> the fake server log shows every request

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
