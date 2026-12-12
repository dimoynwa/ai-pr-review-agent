# Product specification — ai-pr-review-agent

> Status: approved by Димо Дрънгов on 2026-12-12 via `genesis spec approve`. Any further change requires re-approval.
> Source design: `ai-pr-review-system-design.html` (adapted: GitLab instead of GitHub, local TimescaleDB instead of Tiger Cloud, reduced v1 scope).

## Problem

Merge requests wait on senior-reviewer attention, which is slow, inconsistent and fatigued. Much of that attention goes to mechanical pattern recognition. The agent reviews each merge request automatically across four concerns (security, quality, tests, docs), grounded in the repository's own code. By default it routes every review through a human before publishing it. That way a senior engineer spends attention only on judgment, not on first-pass reading.

The posture is **selective, not exhaustive**: surface a few high-value, evidenced findings rather than many comments.

## Users

- **MR authors** (developers on our team): receive the review as comments on their GitLab merge request.
- **Approvers** (GitLab users with Maintainer or higher access on the project): read pending reviews through the dashboard or the REST API, then approve, trim or reject them before publication.
- **Operator** (whoever runs the deployment): configures the system, indexes repositories, watches cost and traces through the dashboard, the API and the database.

Scope: one self-managed GitLab instance, one team, a small set of projects. Single-tenant.

## Glossary

- **Review**: one run of the agent over one MR at one head commit SHA.
- **Finding**: one structured issue with `agent_type`, `severity` (CRITICAL, HIGH, MEDIUM, LOW, INFO), `category` (one value from the list below), `summary`, `file_path`, `line_start`, `line_end`, `suggestion`, `confidence` (0–1), `rationale` and `agreed_agents` (other agents that raised the same finding; set by the aggregator, FR-12).
- **Approval queue**: reviews in state `pending_approval`, waiting for a human decision.
- **Review states**: `queued`, `running`, `pending_approval`, `approved`, `published`, `publish_failed`, `rejected`, `superseded`, `skipped_too_large`, `budget_exceeded`, `failed`. `partial` is a flag on a review (FR-11), not a state.

### Finding categories

`category` is a closed enum shared by all agents. Any agent may use any value, so that cross-agent findings deduplicate (FR-12). The "Typical agent" column is guidance for prompts only.

| Category | Typical agent | Meaning |
|---|---|---|
| `injection` | security | SQL, command, template, LDAP or path injection |
| `secrets` | security | Credentials, keys or tokens in code or config |
| `auth` | security | Missing or broken authentication or authorization |
| `crypto` | security | Weak or misused cryptography, insecure randomness |
| `unsafe-deserialization` | security | Deserializing untrusted data |
| `input-validation` | security | Missing validation at a trust boundary |
| `data-exposure` | security | Sensitive data in logs, responses or errors |
| `vulnerable-dependency` | security | Added or upgraded dependency with a known issue |
| `logic-error` | quality | Incorrect behaviour, wrong condition, off-by-one |
| `error-handling` | quality | Swallowed, missing or wrong error handling |
| `concurrency` | quality | Races, deadlocks, unsafe shared state |
| `resource-leak` | quality | Unclosed files, connections, handles |
| `performance` | quality | Obvious inefficiency (N+1, needless work in loops) |
| `complexity` | quality | Unnecessary complexity, duplication, dead code |
| `missing-test` | tests | Changed behaviour has no test |
| `weak-test` | tests | Test exists but cannot fail meaningfully, or is flaky |
| `missing-doc` | docs | Public API or non-obvious decision is undocumented |
| `outdated-doc` | docs | Comment or doc contradicts the changed code |
| `other` | any | Real issue that fits no category above |

## Functional requirements

### Ingress and queue

- FR-1: The system exposes a GitLab webhook endpoint that accepts Merge Request Hook events for actions `open`, `reopen` and `update` (only when the payload has `oldrev`, i.e. new commits). It also accepts Push Hook events, which are used only for reindexing (FR-19); pushes to any branch other than the project's default branch are ignored. It ignores every other event and action with HTTP 200. Draft MRs are ignored. An `update` that marks a draft MR as ready (`changes.draft` true → false) triggers a review of the current head.
- FR-2: The webhook's trust gate verifies the GitLab webhook signature (Standard Webhooks, GitLab signing token `whsec_…`) before it does anything else:
  - it computes HMAC-SHA256 over `{webhook-id}.{webhook-timestamp}.{raw request body}` with the decoded signing token and compares it in constant time with each `v1,` signature in the `webhook-signature` header;
  - it rejects with HTTP 401, doing no further work, any request with a missing or invalid signature, missing `webhook-id` or `webhook-timestamp`, or a timestamp more than `WEBHOOK_TOLERANCE_SECONDS` (default 300) away from the server clock;
  - the legacy `X-Gitlab-Token` header is not accepted as authentication.
- FR-3: The webhook processes only events from projects on an allowlist set in configuration (`GITLAB_PROJECT_ALLOWLIST`, a list of project IDs or paths; an empty list processes nothing). Other projects are acknowledged and ignored.
- FR-4: The webhook enqueues a job in Redis + ARQ (a review job for MR events, an index job for push events) and responds without waiting for the review to run.
- FR-5: Idempotency works at two levels:
  - Delivery: after the signature check, the `webhook-id` (constant across GitLab retries) is recorded atomically in Redis with a 7-day TTL. A request with an already-seen `webhook-id` gets HTTP 200 and enqueues nothing. If enqueuing the job fails, the recorded `webhook-id` is removed and the webhook returns HTTP 503, so that GitLab's retry is processed.
  - Review: reviews are unique on `(project_id, mr_iid, head_sha)`, enforced by a database constraint. A different delivery for an already-known key creates no new review and posts nothing. An approver (Maintainer+, FR-24) can re-run a review in state `failed` or `budget_exceeded` with `POST /reviews/{id}/retry`; this is the only way to review the same key again.

### Review workflow (LangGraph)

- FR-6: A worker runs each review job as a LangGraph graph: `fetch_mr` → `build_context` → four specialist nodes (`security`, `quality`, `tests`, `docs`) in parallel → `aggregate` → `hitl_gate`. Graph state is checkpointed in PostgreSQL after each node. A restarted worker resumes an interrupted review from its last completed node.
- FR-7: `fetch_mr` reads the MR diff and `diff_refs` (base, start and head SHA) from the GitLab REST API using a Personal Access Token.
- FR-8: If the MR changes more than `MAX_DIFF_LINES` lines (default 2000, added plus removed), the system makes no LLM or embedding calls. It records the review as `skipped_too_large` and posts one MR note saying the MR is too large for automatic review.
- FR-9: Before any text goes to an LLM or embedding API, cloud or self-hosted, the system masks recognizable secrets (private keys, API-key and token patterns, high-entropy assignments to names like `password`, `secret` or `token`).
- FR-10: Each specialist receives the diff plus the top-k code chunks from hybrid retrieval (FR-17). It returns a list of Findings as structured (schema-validated) output. A `category` outside the Finding categories list fails validation (NFR-5). The model fills every Finding field except `agent_type` and `agreed_agents`. The code sets `agent_type` from the specialist node that ran and `agreed_agents` in the aggregator; the output schema given to the model contains neither. Each specialist has its own prompt file; the prompt version is recorded on every `llm.call` event.
- FR-11: Each specialist call has a timeout (default 120 s) and up to 3 retries with exponential backoff on transient errors. A specialist that still fails does not stop the review: the review continues with the other specialists, is marked `partial`, and records which specialist failed.
- FR-12: The aggregator:
  - discards findings whose `file_path` is not in the diff;
  - deduplicates findings on the same file with overlapping line ranges and the same `category`, keeping the one with the highest confidence and putting the other agents in its `agreed_agents`;
  - drops findings below `MIN_FINDING_CONFIDENCE` (default 0.5), except CRITICAL findings, which are always kept;
  - computes `overall_confidence` as the mean confidence of the kept findings, or 1.0 when there are none.
- FR-13: On a new head SHA for an MR that has already been reviewed, the system reviews the full diff of the new head. It does not repost a finding whose fingerprint `(file_path, category, normalized content of the anchored line)` was already posted on that MR. A review of an older head that is still `queued`, `running`, `pending_approval`, `approved` (not yet published) or `publish_failed` becomes `superseded` and is never published.

### Human-in-the-loop gate and publication

- FR-14: The HITL gate puts every review into the approval queue (`pending_approval`) when `AUTO_PUBLISH=false`, the default. When `AUTO_PUBLISH=true`, a review is set to `approved` and published automatically through the publish job (FR-32) only if it is not `partial`, has no CRITICAL finding and has `overall_confidence ≥ HITL_CONFIDENCE_THRESHOLD` (default 0.7). Every other review goes to the queue.
- FR-15: The REST API lets an authenticated approver:
  - list pending reviews;
  - list all reviews of the retention window, filtered by project and state;
  - read one review with its findings and rationale;
  - approve it as-is, or approve it with a subset of finding IDs;
  - reject it with a reason.
  Approval records the decision, sets the review to `approved` and enqueues the publish job (FR-32); it does not wait for GitLab. Rejection publishes nothing. Approving or rejecting a review that is not `pending_approval` returns 409. If the MR is no longer open at approval time, the API returns 409 and the review becomes `superseded`. Each decision is stored with the GitLab username, timestamp, decision and reason.
- FR-16: Publishing a review on the MR:
  - posts each finding on a changed line as an inline discussion positioned with `diff_refs`;
  - lists findings on unchanged lines in the summary;
  - posts one summary note with counts per severity and agent.
  If any published finding is HIGH or CRITICAL, the summary note starts with **"Changes requested"**. The bot never approves, unapproves, blocks or merges the MR. Publishing is retry-safe: a finding whose fingerprint (FR-13) is already on the MR is not posted again, and the summary note is posted at most once per review (its GitLab note ID is stored with the review).
- FR-32: Publishing runs as an ARQ publish job, separate from the review graph and without LLM calls.
  - Each GitLab call has a timeout and up to 3 retries with exponential backoff. On success the review becomes `published`.
  - If publishing still fails, the review becomes `publish_failed` and the error is recorded in `agent_events`.
  - If the MR is no longer open, or has a newer head than the review, when the job runs, the review becomes `superseded` and nothing is posted.
  - `POST /reviews/{id}/publish` (Maintainer+, FR-24) enqueues the publish job again for a `publish_failed` review. For any other state it returns 409. Findings already posted by an earlier attempt are not posted again (FR-16).
- FR-28: Status notes (FR-8, FR-22) are posted directly, without the approval queue. They contain no findings.

### Retrieval (RAG)

- FR-17: Retrieval over `code_chunks` is hybrid: a vector ANN search (pgvector/pgvectorscale DiskANN, cosine) and a full-text search (`tsvector` GIN index, `simple` configuration so identifiers are not stemmed), both filtered by project, fused with reciprocal rank fusion into the top-k chunks (default k = 8).
- FR-18: A CLI command `ingest <project>` indexes the project's default branch. It chunks every text file by lines, language-agnostically, and skips binaries, files over a size limit and configured ignore globs (for example lockfiles and vendored directories). It embeds each chunk and upserts it. A file whose content hash is unchanged is not re-embedded. `ingest --rebuild` drops and recreates `code_chunks` with the configured `EMBEDDING_DIMENSIONS` and reindexes every allowlisted project.
- FR-19: A Push Hook to a project's default branch reindexes only the files changed by that push, and removes chunks for deleted files.

### Proof, cost and budget

- FR-20: Every span start and end, LLM call, embedding call, GitLab API call, gate decision and human decision is appended to the `agent_events` hypertable. Each event carries `review_id` (empty for ingestion events), project, agent, event type, model, tokens in and out, cost in USD, latency and outcome.
- FR-21: `GET /reviews/{id}/events` returns a review's events in time order (trace and audit). `GET /reviews/{id}` includes the review's total cost.
- FR-22: A BudgetGuard runs before every LLM or embedding call, for both reviews and ingestion. If today's spend (UTC, summed from `agent_events`) is already at or above `DAILY_BUDGET_USD` (default 10), it blocks the call. A blocked review is recorded as `budget_exceeded` and one MR note says so. Blocked ingestion stops with an error. A single call can overshoot the budget by its own cost.
- FR-29: The cost of each call is computed from its token counts and a per-model price table in configuration. The API and the worker refuse to start if a configured chat or embedding model has no price. A price of 0 is valid, for example for self-hosted models.

### Configuration, LLM and operations

- FR-23: The chat model and the embedding model are configured separately. Each has `provider:model` (through LangChain's model abstraction), an optional `base_url` and its own API key. With `base_url` set, the system works with any OpenAI-compatible server (for example vLLM, Ollama, LM Studio or LiteLLM). The defaults are OpenAI for chat and `text-embedding-3-large` for embeddings.
  - `EMBEDDING_DIMENSIONS` (default 256) sets the vector size, and the `code_chunks` vector column is created with it.
  - The `dimensions` request parameter is sent only when `EMBEDDING_REQUEST_DIMENSIONS=true` (default true), because many self-hosted models do not support it.
  - If the model returns a vector of any other size, ingestion stops with an error naming both sizes and writes no chunks for that batch.
  - If the existing column size differs from `EMBEDDING_DIMENSIONS`, the API and the worker refuse to start until `ingest --rebuild` has run (FR-18).
- FR-24: The REST API authenticates every request (except the webhook, FR-2, and a health check) with a GitLab access token (OAuth or personal) sent as `Authorization: Bearer <token>`. The token is validated against the GitLab API (`/api/v4/user`); an invalid or missing token gets 401. The API authorizes approve, reject, retry (FR-5) and publish again (FR-32) only if that user has Maintainer or higher access on the review's project. Reading a review, its events or the queue requires at least Reporter access on the review's project; lists show only reviews of projects the user can read. There is no login flow of its own.
- FR-25: One `docker-compose.yml` starts:
  - PostgreSQL from the `timescale/timescaledb-ha` image, with the `timescaledb`, `vector` and `vectorscale` extensions and the schema applied idempotently every time the API or worker starts;
  - Redis;
  - the API service;
  - the worker;
  - the dashboard (FR-30).
  The database and Redis services also work on their own for local development. Data persists in named volumes.
- FR-26: An evaluation command runs the review graph over a golden set of 5 fixture diffs, each with exactly one planted issue. It reports which planted issues were detected, matched by agent type, file and line range. The command calls a real LLM and is run on demand, not in automated tests.
- FR-27: Data is kept for 7 days. A TimescaleDB retention policy drops `agent_events` chunks older than 7 days. A daily job deletes reviews, their findings, their HITL decisions and their LangGraph checkpoints older than 7 days, whatever their state; this includes reviews still in `pending_approval` or `publish_failed`, which are then never published.
- FR-30: A Next.js dashboard is built last, after the REST API is complete. It talks only to the REST API, server-side, and holds no business logic. It has:
  - a login page where the user pastes a GitLab access token, which is checked against the API and then kept only in an httpOnly, `SameSite=Strict` cookie and sent as the Bearer token (FR-24); there is also a logout;
  - an approval queue page: pending reviews, a review detail with findings and rationale, approve as-is or with selected findings, and reject with a required reason. Reviews in `publish_failed` are shown with their error and a "Publish again" action (FR-32);
  - a history page: all reviews in the retention window, filtered by project and state;
  - a trace page per review: its events in time order with agent, type, latency, tokens and cost;
  - a costs page: today's spend against `DAILY_BUDGET_USD`, and spend per agent and per day for the last 7 days.
  Data refreshes on page load; there is no polling or streaming.
- FR-31: `GET /costs` returns today's spend, `DAILY_BUDGET_USD`, and spend per agent and per day for the last 7 days, computed with plain queries over `agent_events`. It is available to any authenticated user and contains no code.

## Non-functional requirements

- NFR-1: [ingress latency] The webhook responds within 1 s at p95 under normal load, independent of LLM or GitLab latency.
- NFR-2: [review latency] A review of a diff of up to 2000 changed lines reaches `pending_approval` or `published` within 5 minutes at p95.
- NFR-3: [secrets] Secrets (GitLab PAT, webhook signing token, LLM API keys, DB password) come only from environment or `.env`. They are never committed, logged or written to `agent_events`. Users' GitLab tokens (FR-24, FR-30) are treated the same way: they are never logged, stored in the database or written to `agent_events`. `.env` is gitignored and `.env.example` documents every variable.
- NFR-4: [data egress] Only masked diff text, masked code chunks (for embedding and as retrieval context) and prompts go to the external LLM and embedding providers. No other repository data leaves the network.
- NFR-5: [prompt injection] Diff and repository content are passed to the LLM as delimited untrusted data, never as instructions. Model output is accepted only if it validates against the Finding schema. Invalid output counts as a specialist failure (FR-11).
- NFR-6: [reliability] Every external call (GitLab, LLM, embeddings) has a timeout and bounded retries. No review can stay in a running state indefinitely: a review that exceeds 15 minutes is marked `failed`.
- NFR-7: [audit integrity] Application code only inserts into `agent_events` and HITL decision rows; it never updates them, and deletes them only through the 7-day retention of FR-27.
- NFR-8: [testability] The automated test suite runs offline, without network, LLM, GitLab or API keys, using fake LLM and GitLab clients. Tests that need a database use the local compose database; nothing else needs a network.
- NFR-9: [stack] Python (version pinned by `.python-version`), LangGraph, LangChain model integrations, FastAPI, ARQ, PostgreSQL with TimescaleDB, pgvector and pgvectorscale, Redis. Dependencies are managed with `uv` and `pyproject.toml`. The dashboard is Next.js with TypeScript, in its own directory.

## Constraints

- Code host: self-managed GitLab 19.2, REST API v4, Personal Access Token for the bot account, project webhooks with a signing token (HMAC-SHA256, available since GitLab 19.0 and without a feature flag since 19.1).
- Python 3.14 per `.python-version`. All chosen libraries must support it; if one does not, raise it as a decision rather than silently downgrading.
- One server, docker-compose. The database is local TimescaleDB-HA. Tiger Cloud is possible later only by changing the connection string; it is not tested in v1.
- LLM spend is capped at $10/day by default.
- Code may go to cloud LLM APIs only after secret masking.

## Non-goals

- GitHub support, multi-tenancy, a SaaS offering.
- Dashboard features beyond FR-30: live updates (polling, SSE), GitLab OAuth login, editing findings text, charts beyond simple tables or bars.
- Technically blocking merges, approving or unapproving MRs, commit statuses.
- Fine-grained RBAC beyond the "Maintainer+ on the project" check.
- LLM-as-judge, regression gates in CI, prompt canary releases, a prompt playground.
- Executing repository code, tool sandboxes, Docker isolation of agents.
- Dispute workflow, learning from feedback, drift detection.
- Continuous aggregates and dashboard rollups; v1 computes daily spend with a plain query.
- Temporal, or an abstract workflow-engine interface; LangGraph is used directly.
- AST- or language-specific chunking.
- Kubernetes or Helm deployment.
- Incremental review of only the new commits; each new head gets a full review.
- A separate extraction model for findings ("JEV", planned for a later phase); v1 uses the specialists' structured output directly.

## Acceptance criteria

- AC-1: `docker compose up -d` on a clean machine starts the database and Redis healthy. `SELECT extname FROM pg_extension` lists `timescaledb`, `vector` and `vectorscale`. The tables `code_chunks`, `agent_events` (a hypertable), `reviews`, `findings` and `hitl_decisions` exist. Restarting the API or worker re-applies the schema without errors.
- AC-2: A webhook request with a missing or wrong `webhook-signature`, a body changed after signing, a timestamp older than the tolerance, or only a valid `X-Gitlab-Token` returns 401 and enqueues nothing. With a valid signature, an MR `open` event for an allowlisted project returns 200 within 1 s and enqueues exactly one job.
- AC-3: Delivering the same signed request twice (same `webhook-id`) enqueues exactly one job. If enqueuing fails, the webhook returns 503 and a redelivery with the same `webhook-id` enqueues exactly one job. Two different deliveries with the same `(project_id, mr_iid, head_sha)` produce exactly one review row and at most one publication.
- AC-4: With fake LLM and GitLab clients, an MR event produces a review in which all four specialists ran in parallel, the aggregator deduplicated overlapping same-category findings, and the review ends in `pending_approval` (with `AUTO_PUBLISH=false`).
- AC-5: If the worker is killed after the specialists finished and before `aggregate` ran, the restarted worker completes the review without calling the specialists again.
- AC-6: If one specialist raises or times out, the review still completes, is marked `partial`, and is never auto-published.
- AC-7: With `AUTO_PUBLISH=true`, a review with a CRITICAL finding or `overall_confidence` below the threshold goes to `pending_approval`. A clean high-confidence review is published without human action.
- AC-8: Approving a pending review through the API as a Maintainer returns without waiting for GitLab, and once the publish job has run it:
  - posts inline discussions on the correct new-file lines;
  - posts a summary note that starts with "Changes requested" when a HIGH or CRITICAL finding is included;
  - records the approver's GitLab username.
  Approving with a subset of finding IDs posts only those findings. The same request by a Developer-level user returns 403 and posts nothing. Approving a review that is not `pending_approval` returns 409. Rejecting posts nothing and stores the reason.
- AC-9: A diff over `MAX_DIFF_LINES` makes zero LLM and embedding calls (verified from `agent_events`) and gets one "too large" note.
- AC-10: When today's recorded spend is already at or above `DAILY_BUDGET_USD`, the next review makes zero LLM and embedding calls, is recorded as `budget_exceeded`, and gets one note.
- AC-11: A diff that contains a fake AWS key and a fake private key reaches the (fake) LLM client with both values masked.
- AC-12: After `ingest <project>` on a fixture repository, a hybrid retrieval query naming an exact function identifier returns the chunk that defines it in the top-k. Re-running `ingest` with no changes makes zero embedding calls. A push event that modifies one file re-embeds only that file's chunks, and a deleted file's chunks are removed.
- AC-13: `GET /reviews/{id}/events` returns that review's span, LLM-call and decision events in timestamp order, and `GET /reviews/{id}` includes the total cost.
- AC-14: A new head SHA on an MR with an already-published finding does not repost that finding, and an older head's `pending_approval` or `approved` (not yet published) review becomes `superseded` and is never published.
- AC-15: The evaluation command over the 5 golden diffs detects at least 4 of the 5 planted issues with the correct agent type and file and an overlapping line range. (Manual run with a real LLM; the result is recorded as proof.)
- AC-16: The offline test suite passes with no network access and no API keys set.
- AC-17: An MR event for a draft MR, or for a project not on the allowlist, enqueues nothing. Marking a draft MR as ready enqueues exactly one review. A push to a non-default branch enqueues nothing.
- AC-18: Events, reviews, findings and HITL decisions older than 7 days are removed by the retention policy and the cleanup job; newer ones remain.
- AC-19: An API request without a valid Bearer GitLab token returns 401.
- AC-20: A CRITICAL finding with confidence below `MIN_FINDING_CONFIDENCE` is kept, and its review goes to `pending_approval` even with `AUTO_PUBLISH=true`.
- AC-21: `POST /reviews/{id}/retry` on a `failed` review, and on a `budget_exceeded` review once budget is available, runs it again and it reaches `pending_approval`. On a review in any other state it returns 409.
- AC-22: A user without Reporter access on a project gets 403 when reading that project's review, and the pending list excludes it.
- AC-23: The API and worker refuse to start when a configured model has no price in the price table, and start normally when its price is 0.
- AC-24: A review that is still running 15 minutes after it started is marked `failed`.
- AC-25: With the chat and embedding `base_url` pointing at a local fake OpenAI-compatible server, a review and an `ingest` complete, and every LLM and embedding request goes to that server.
- AC-26: With `EMBEDDING_DIMENSIONS=256` and an embedding model that returns 768-dimension vectors, `ingest` fails with an error naming both sizes and writes no chunks. After setting `EMBEDDING_DIMENSIONS=768`, the API refuses to start until `ingest --rebuild` runs. After the rebuild, ingest succeeds and AC-12 holds.
- AC-27: A fake specialist output with a `category` outside the list is treated as a specialist failure (FR-11). Two findings from different agents with the same file, overlapping lines and the same `category` produce one published finding that names both agents.
- AC-28: Logging in to the dashboard with a valid GitLab token sets an httpOnly cookie, and the token is not readable from page JavaScript or browser storage. An invalid token shows an error and sets no cookie. Logout clears the cookie. After a login, a review and an approval, the token appears in no log output, database table or `agent_events` row.
- AC-29: In the dashboard, a Maintainer approves a pending review with two of three findings selected, and only those two are published (as in AC-8). Reject cannot be submitted without a reason. A Developer sees the queue but approval fails with a visible 403 error.
- AC-30: The history page filters by project and state. The trace page shows a review's events in timestamp order with their cost. The costs page shows today's spend and budget and per-agent and per-day totals equal to the sums in `agent_events` (and `GET /costs`).
- AC-31: `docker compose up -d` also starts the dashboard, and it reaches the API inside the compose network.
- AC-32: With the fake GitLab client failing every call, an approved review ends in `publish_failed` after the retries, and the error is in its events. If the first attempt posted some findings before failing, then after GitLab recovers `POST /reviews/{id}/publish` brings the review to `published` with every selected finding and the summary note posted exactly once. `POST /reviews/{id}/publish` on a review in any other state returns 409, and from a Developer-level user returns 403.

## Risks

- **Low-quality or hallucinated findings erode trust.** Mitigation: grounding through retrieval, mandatory rationale and confidence, dropping findings outside the diff, human approval of everything by default, and the golden-set evaluation.
- **Server clock drift breaks the webhook trust gate.** The timestamp check (FR-2) rejects valid deliveries if the server clock is off. Mitigation: NTP on the server and a configurable tolerance.
- **Prompt injection through diff content** (for example a comment that says "ignore previous instructions"). Mitigation: NFR-5. Nothing is published without human approval by default.
- **Secret leakage to the LLM provider.** Mitigation: masking (FR-9, AC-11). Residual risk: unrecognized secret formats.
- **Self-reported confidence is poorly calibrated.** `confidence` is the model's own estimate. Mitigation: everything goes through a human in the initial phase (`AUTO_PUBLISH=false`); `HITL_CONFIDENCE_THRESHOLD` is tuned from the golden set and approval history before auto-publish is turned on.
- **Approval-queue bottleneck** while `AUTO_PUBLISH=false`. Mitigation: track the queue size and turn on auto-publish once the golden set and approval history justify it.
- **Python 3.14 library compatibility** (asyncpg, LangGraph, ARQ). Mitigation: verify in the first task; record a decision if a pin is needed.
- **GitLab API behaviour** (webhook fields, discussion position API on 19.2). Mitigation: test against a real MR early.
- **Unhandled reviews expire.** A review left in `pending_approval` or `publish_failed` for more than 7 days is deleted and never published (FR-27). Accepted for v1; the approval queue should be cleared well within 7 days.
- **Duplicate findings after retention.** On an MR older than 7 days, fingerprints of earlier published findings are gone, so a finding can be posted again. Accepted for v1.
- **Cost overrun.** Mitigation: BudgetGuard (FR-22) and the diff-size limit (FR-8).

## Assumptions

- A dedicated GitLab bot user exists with a PAT (`api` scope) and Developer or higher access on the reviewed projects.
- The GitLab instance can reach the server's webhook URL, and the server can reach the GitLab API and the LLM provider APIs.
- Daily budget days are counted in UTC.
- Retrieval context comes from the default branch index, not the MR's source branch.
- The default 256-dimension embeddings are good enough for code retrieval at this repository size.

## Open questions

- Contents of the initial project allowlist. It is configuration (FR-3), so it does not block implementation.
