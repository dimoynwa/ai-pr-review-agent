# Milestones — ai-pr-review-agent

> Генерирано от плана в Genesis (`.genesis/PLAN.md`) на 2026-12-12, преди одобрението му. Източникът е Genesis; при промяна на задачите този файл се обновява.

## Принцип

След **всяка** задача има ръчна проверка: команда, която човек пуска, и резултат, който вижда. Освен това всяка задача има задължителен автоматичен gate (pytest/playwright), който Genesis изпълнява. Ръчната проверка не замества gate-а.

Всеки модул, по който работи задача, има `python -m app.<module>` вход за ръчната проверка (ponytail: `__main__` демо в самия модул, без отделни скриптове).

## Предпоставки за ръчните проверки

- Docker (за `db` и `redis`), `uv`, Python 3.14; Node.js за M9.
- `.env` по `.env.example`.
- От M2: API ключ за chat и embedding модела или локален OpenAI-compatible сървър (`base_url`). Ръчните проверки харчат малко реални пари; бюджетът е ограничен от `DAILY_BUDGET_USD`.
- От M3: тестов проект в GitLab 19.2 в allowlist-а, bot PAT (`api` scope) и тестов MR. За истински webhook GitLab трябва да може да достигне URL-а.
- От M6: публикуването на бележки и коментари става **само в тестовия MR**.

## Обзор

| Milestone | Задачи | Резултат |
|---|---|---|
| **M1** Основа и данни | T-01–T-04 | Локалният стек работи: конфигурация, база с цялата схема, audit log и дневен бюджет. |
| **M2** Достъп до модели и защита на тайни | T-05–T-06 | Конфигурираният chat и embedding модел отговаря; всяко извикване се маскира, таксува и минава през бюджета. |
| **M3** Вход от GitLab | T-07–T-08 | Подписан webhook поставя job в опашката; агентът чете истински MR от GitLab. |
| **M4** Знание за кода (RAG) | T-09–T-10 | Проектът е индексиран; търсенето намира правилния код. |
| **M5** Специалисти и агрегатор | T-11–T-17 | Всеки от четирите агента прави ревю на diff и открива заложения проблем; агрегаторът слива и филтрира. |
| **M6** Автоматично ревю от край до край | T-18–T-21 | Отваряне на MR в GitLab автоматично води до ревю в `pending_approval`; рестарт не губи работа; размерът и бюджетът се спазват. |
| **M7** Одобрение и публикуване (MVP) | T-22–T-24 | Approver одобрява през REST API и коментарите се появяват в GitLab MR-а. |
| **M8** Готовност за експлоатация | T-25–T-27 | Целият стек работи в compose; офлайн suite-ът е зелен; качеството е измерено върху golden set. |
| **M9** Dashboard | T-28–T-29 | Approver работи през браузъра: login, опашка, approve/reject, история, trace, разходи. |

Зависимости между milestones: M1 → M2 → M3 → M4 → M5 → M6 → M7 → M8 → M9. M3 (T-07) и части от M5 (T-12) могат да започнат веднага след T-01.

## M1 — Основа и данни

**Резултат:** Локалният стек работи: конфигурация, база с цялата схема, audit log и дневен бюджет.

**Демо на milestone-а:** `docker compose up -d db redis`, после `uv run python -m app.db`, `app.events tail` и `app.budget`.

### T-01 — Основа на проекта и конфигурация

- Риск: **low** · Зависи от: — · Изисквания: NFR-3, NFR-8, NFR-9
- Резултат: uv project with pinned deps installable on Python 3.14; typed Settings from env/.env; .env.example documents every variable; .env gitignored; offline pytest harness with fake LLM and fake GitLab
- Автоматичен gate `tests`: `uv sync --locked && uv run pytest tests/test_config.py -q`
- Ръчна проверка:
  - `uv sync && uv run python -m app.config` → Python 3.14, всички настройки в таблица, тайните като ***; при липсваща задължителна променлива има ясна грешка с името ѝ

### T-02 — Compose (db, redis) и схема

- Риск: **high** · Зависи от: T-01 · Изисквания: FR-25, FR-27, FR-23, FR-5, NFR-7, AC-1
- Резултат: docker-compose db (timescaledb-ha) + redis with named volumes; idempotent schema: code_chunks (vector(EMBEDDING_DIMENSIONS), DiskANN cosine, simple tsvector GIN), agent_events hypertable with 7-day retention, reviews unique (project_id,mr_iid,head_sha), findings, hitl_decisions; apply_schema() and embedding-dimension mismatch check
- Автоматичен gate `schema`: `docker compose up -d --wait db redis && uv run pytest tests/test_schema.py -q`
- Ръчна проверка:
  - `docker compose up -d db redis && uv run python -m app.db (два пъти)` → разширенията timescaledb, vector и vectorscale, петте таблици, hypertable и retention policy; второто пускане минава без грешка
  - `docker compose exec db psql -U postgres -c '\dt'` → таблиците се виждат и в psql

### T-03 — agent_events (само insert)

- Риск: **medium** · Зависи от: T-02 · Изисквания: FR-20, NFR-3, NFR-7
- Резултат: insert-only agent_events writer record_event(review_id|None, project, agent, type, model, tokens_in, tokens_out, cost_usd, latency_ms, outcome); no update/delete path; error text redacted so tokens/keys are never stored; tail/today_spend/events_for_review read helpers
- Автоматичен gate `events`: `docker compose up -d --wait db redis && uv run pytest tests/test_events.py -q`
- Ръчна проверка:
  - `uv run python -m app.events demo && uv run python -m app.events tail` → последните events в таблица; демо event-ът се вижда с всички полета, а Bearer токенът в текста на грешката е маскиран

### T-04 — BudgetGuard

- Риск: **medium** · Зависи от: T-03 · Изисквания: FR-22
- Резултат: BudgetGuard: before every LLM or embedding call, blocks with BudgetExceeded when today's UTC spend from agent_events is >= DAILY_BUDGET_USD (default 10); allows otherwise; one call may overshoot by its own cost
- Автоматичен gate `budget`: `docker compose up -d --wait db redis && uv run pytest tests/test_budget.py -q`
- Ръчна проверка:
  - `uv run python -m app.budget` → "today $X / $10.00 — allowed"
  - `DAILY_BUDGET_USD=0 uv run python -m app.budget` → "blocked"

## M2 — Достъп до модели и защита на тайни

**Резултат:** Конфигурираният chat и embedding модел отговаря; всяко извикване се маскира, таксува и минава през бюджета.

**Демо на milestone-а:** `app.models chat`, после `app.events tail`: извикването е със записана цена; `app.masking` не пропуска тайни.

### T-05 — Model provider

- Риск: **medium** · Зависи от: T-03, T-04 · Изисквания: FR-23, FR-29, FR-22, FR-20, AC-23, AC-25
- Резултат: model provider: chat and embedding models built separately from 'provider:model' via LangChain init_chat_model/init_embeddings, each with optional base_url and own API key (any OpenAI-compatible server); EMBEDDING_REQUEST_DIMENSIONS toggles the dimensions param; returned vector size checked; price table with refuse-to-start for unpriced models (0 valid); every call guarded by BudgetGuard and recorded as llm.call/embedding.call with tokens and cost
- Автоматичен gate `models`: `docker compose up -d --wait db redis && uv run pytest tests/test_models.py -q`
- Ръчна проверка:
  - `uv run python -m app.models chat "Say hello"` → отговорът на модела, tokens и цена в USD
  - `uv run python -m app.models embed "def foo(): pass"` → дължината на вектора е 256
  - `uv run python -m app.events tail` → events llm.call и embedding.call с цена
  - `модел без цена → uv run python -m app.models chat hi` → грешка при старт, която назовава модела

### T-06 — Маскиране на тайни

- Риск: **high** · Зависи от: T-01 · Изисквания: FR-9, NFR-4, AC-11
- Резултат: mask_secrets(text) replaces private keys, AWS/API-key/token patterns and high-entropy password/secret/token assignments before any LLM or embedding call
- Автоматичен gate `masking`: `uv run pytest tests/test_masking.py -q`
- Ръчна проверка:
  - `uv run python -m app.masking tests/fixtures/secrets.diff` → diff-ът е с [MASKED:…] на мястото на AWS ключа и private key-а, а обикновеният код е непроменен

## M3 — Вход от GitLab

**Резултат:** Подписан webhook поставя job в опашката; агентът чете истински MR от GitLab.

**Демо на milestone-а:** `app.webhook send` дава 200 и job в Redis; `app.gitlab mr <p> <iid>` показва MR-а.

### T-07 — FastAPI app и webhook

- Риск: **high** · Зависи от: T-01 · Изисквания: FR-1, FR-2, FR-3, FR-4, FR-5, NFR-1, AC-2, AC-3, AC-17
- Резултат: FastAPI app (app/api.py) with GET /health and POST /webhook: Standard Webhooks HMAC-SHA256 verification (constant time, timestamp tolerance, X-Gitlab-Token rejected) before any work; allowlist; MR open/reopen/update-with-oldrev, draft ignored, draft->ready reviewed; push to default branch only; webhook-id SET NX 7d; enqueue review/index ARQ job; delete id and 503 on enqueue failure; < 1 s. Dev helper 'python -m app.webhook send' signs and posts a fixture payload
- Автоматичен gate `webhook`: `uv run pytest tests/test_webhook.py -q`
- Ръчна проверка:
  - `uv run fastapi dev app/api.py, после uv run python -m app.webhook send tests/fixtures/mr_open.json` → HTTP 200; job-ът се вижда в Redis (docker compose exec redis redis-cli ZRANGE arq:queue 0 -1)
  - `същото с --bad-signature, --stale и --token-only` → HTTP 401, нищо ново в опашката
  - `същия webhook-id два пъти` → в опашката има един job
  - `по желание: project webhook в GitLab към този URL` → в Recent events на GitLab се вижда 200

### T-08 — GitLab клиент

- Риск: **medium** · Зависи от: T-03 · Изисквания: FR-7, FR-20, NFR-6
- Резултат: GitLab REST v4 client (httpx, PAT): MR, diff + diff_refs, notes, positioned discussions, existing discussions, current user, member access level; per-call timeout, 3 retries with exponential backoff, gitlab.call event per call; CLI 'python -m app.gitlab mr|access'
- Автоматичен gate `gitlab`: `docker compose up -d --wait db redis && uv run pytest tests/test_gitlab.py -q`
- Ръчна проверка:
  - `uv run python -m app.gitlab mr <project> <iid> срещу истински тестов MR` → заглавие, state, draft, diff_refs, променени файлове и брой добавени/премахнати редове
  - `uv run python -m app.gitlab access <project> <username>` → access level, например Maintainer (40)
  - `uv run python -m app.events tail` → gitlab.call events с латентност

## M4 — Знание за кода (RAG)

**Резултат:** Проектът е индексиран; търсенето намира правилния код.

**Демо на milestone-а:** `app.ingest <p>` (второто пускане е с 0 embeddings), после `app.retrieval <p> "<identifier>"`.

### T-09 — Ingest

- Риск: **medium** · Зависи от: T-05, T-06, T-08 · Изисквания: FR-18, FR-19, FR-23, AC-26
- Резултат: CLI 'python -m app.ingest <project>' and '--rebuild': line chunking of text files (skip binary, large, ignore globs), masked embedding via model provider, content-hash skip, upsert; dimension mismatch aborts batch with no chunks written; reindex_paths() for push events incl. deleted files
- Автоматичен gate `ingest`: `docker compose up -d --wait db redis && uv run pytest tests/test_ingest.py -q`
- Ръчна проверка:
  - `uv run python -m app.ingest <project>` → статистика: файлове, chunks, embedded, skipped
  - `пак същата команда` → embedded 0
  - `EMBEDDING_DIMENSIONS=768 uv run python -m app.ingest --rebuild` → таблицата се създава наново с новия размер

### T-10 — Хибридно търсене

- Риск: **medium** · Зависи от: T-09 · Изисквания: FR-17, AC-12
- Резултат: retrieve(project, query, k=8): DiskANN cosine ANN + simple tsvector search filtered by project, fused with RRF; CLI 'python -m app.retrieval <project> <query>'
- Автоматичен gate `retrieval`: `docker compose up -d --wait db redis && uv run pytest tests/test_retrieval.py -q`
- Ръчна проверка:
  - `uv run python -m app.retrieval <project> "<име на функция>"` → top-8 с file:lines и ранговете от vector и FTS; chunk-ът, който дефинира функцията, е сред тях

## M5 — Специалисти и агрегатор

**Резултат:** Всеки от четирите агента прави ревю на diff и открива заложения проблем; агрегаторът слива и филтрира.

**Демо на milestone-а:** `app.specialists.<agent> eval/golden/<diff>` за всеки агент; `app.aggregate` върху примерни findings.

### T-11 — Finding схема и общ runner

- Риск: **medium** · Зависи от: T-05, T-06 · Изисквания: FR-10, FR-11, NFR-5, AC-27
- Резултат: shared Finding contract and specialist runner: pydantic Finding with closed category enum (model-facing schema excludes agent_type/agreed_agents); run_specialist(agent, prompt, diff, chunks) masks input, wraps diff and chunks as delimited untrusted data, calls structured output with 120 s timeout and 3 retries, invalid output = failure, prompt version on llm.call; CLI demo with a minimal generic prompt
- Автоматичен gate `runner`: `docker compose up -d --wait db redis && uv run pytest tests/test_specialist_runner.py -q`
- Ръчна проверка:
  - `uv run python -m app.specialists.runner tests/fixtures/sample.diff` → валидирани findings като JSON от реалния модел
  - `същото с --fake-invalid` → "specialist failure: validation" (fake модел връща category извън списъка)

### T-12 — Graph state

- Риск: **medium** · Зависи от: T-01 · Изисквания: FR-6, FR-11
- Резултат: graph state: ReviewState TypedDict (review id, project, MR iid, head sha, diff, diff_refs, context chunks, findings with append reducer so parallel branches never overwrite, failed_agents, partial, kept findings, overall_confidence, status); demo runs an in-memory stub graph
- Автоматичен gate `state`: `uv run pytest tests/test_state.py -q`
- Ръчна проверка:
  - `uv run python -m app.state` → stub граф с 4 паралелни клона, единият пада; в слетия state са findings от трите клона, failed_agents=[…] и partial=true

### T-13 — Security specialist и prompt

- Риск: **medium** · Зависи от: T-11, T-12 · Изисквания: FR-10, FR-11, NFR-5
- Резултат: security specialist + prompt: app/prompts/security.md (versioned; focus on injection, secrets, auth, crypto, unsafe-deserialization, input-validation, data-exposure, vulnerable-dependency; selective, evidenced, rationale+confidence required) and the security node (sets agent_type=security, writes findings into ReviewState, records itself as failed on error); golden diff(s) with one planted issue each: eval/golden/security-sql-injection.diff, eval/golden/security-hardcoded-secret.diff; CLI 'python -m app.specialists.security <diff> [--project P]'
- Автоматичен gate `security`: `docker compose up -d --wait db redis && uv run pytest tests/test_specialist_security.py -q`
- Ръчна проверка:
  - `uv run python -m app.specialists.security eval/golden/security-sql-injection.diff --project <p>` → таблица с findings (severity, category, file:lines, summary, confidence); заложеният проблем е открит

### T-14 — Quality specialist и prompt

- Риск: **medium** · Зависи от: T-11, T-12 · Изисквания: FR-10, FR-11, NFR-5
- Резултат: quality specialist + prompt: app/prompts/quality.md (versioned; focus on logic-error, error-handling, concurrency, resource-leak, performance, complexity; selective, evidenced, rationale+confidence required) and the quality node (sets agent_type=quality, writes findings into ReviewState, records itself as failed on error); golden diff(s) with one planted issue each: eval/golden/quality-off-by-one.diff; CLI 'python -m app.specialists.quality <diff> [--project P]'
- Автоматичен gate `quality`: `docker compose up -d --wait db redis && uv run pytest tests/test_specialist_quality.py -q`
- Ръчна проверка:
  - `uv run python -m app.specialists.quality eval/golden/quality-off-by-one.diff --project <p>` → таблица с findings (severity, category, file:lines, summary, confidence); заложеният проблем е открит

### T-15 — Tests specialist и prompt

- Риск: **medium** · Зависи от: T-11, T-12 · Изисквания: FR-10, FR-11, NFR-5
- Резултат: tests specialist + prompt: app/prompts/tests.md (versioned; focus on missing-test, weak-test; selective, evidenced, rationale+confidence required) and the tests node (sets agent_type=tests, writes findings into ReviewState, records itself as failed on error); golden diff(s) with one planted issue each: eval/golden/tests-missing-test.diff; CLI 'python -m app.specialists.tests <diff> [--project P]'
- Автоматичен gate `tests`: `docker compose up -d --wait db redis && uv run pytest tests/test_specialist_tests.py -q`
- Ръчна проверка:
  - `uv run python -m app.specialists.tests eval/golden/tests-missing-test.diff --project <p>` → таблица с findings (severity, category, file:lines, summary, confidence); заложеният проблем е открит

### T-16 — Docs specialist и prompt

- Риск: **medium** · Зависи от: T-11, T-12 · Изисквания: FR-10, FR-11, NFR-5
- Резултат: docs specialist + prompt: app/prompts/docs.md (versioned; focus on missing-doc, outdated-doc; selective, evidenced, rationale+confidence required) and the docs node (sets agent_type=docs, writes findings into ReviewState, records itself as failed on error); golden diff(s) with one planted issue each: eval/golden/docs-outdated-doc.diff; CLI 'python -m app.specialists.docs <diff> [--project P]'
- Автоматичен gate `docs`: `docker compose up -d --wait db redis && uv run pytest tests/test_specialist_docs.py -q`
- Ръчна проверка:
  - `uv run python -m app.specialists.docs eval/golden/docs-outdated-doc.diff --project <p>` → таблица с findings (severity, category, file:lines, summary, confidence); заложеният проблем е открит

### T-17 — Агрегатор

- Риск: **medium** · Зависи от: T-11 · Изисквания: FR-12, AC-20, AC-27
- Резултат: aggregator: drop findings whose file is not in the diff; dedupe same file + overlapping lines + same category keeping highest confidence and listing other agents in agreed_agents; drop below MIN_FINDING_CONFIDENCE except CRITICAL; overall_confidence = mean of kept or 1.0; CLI prints kept/dropped with reasons
- Автоматичен gate `aggregate`: `uv run pytest tests/test_aggregate.py -q`
- Ръчна проверка:
  - `uv run python -m app.aggregate tests/fixtures/findings_sample.json` → kept и dropped с причина (out-of-diff, duplicate→agreed_agents, low-confidence), запазен CRITICAL с ниска увереност и overall_confidence

## M6 — Автоматично ревю от край до край

**Резултат:** Отваряне на MR в GitLab автоматично води до ревю в `pending_approval`; рестарт не губи работа; размерът и бюджетът се спазват.

**Демо на milestone-а:** Worker и API са пуснати; отваряш истински MR → `app.reviews list` показва ревю в `pending_approval`.

### T-18 — Checkpointer

- Риск: **medium** · Зависи от: T-02, T-12 · Изисквания: FR-6, FR-27, AC-5
- Резултат: checkpointer: LangGraph AsyncPostgresSaver on the compose database, tables set up idempotently, thread_id = review id; interrupted thread resumes from last completed node; delete_checkpoints(review_ids); CLI demo with stop/resume and list
- Автоматичен gate `checkpoint`: `docker compose up -d --wait db redis && uv run pytest tests/test_checkpoint.py -q`
- Ръчна проверка:
  - `uv run python -m app.checkpoint demo --stop-after specialists` → спира след паралелните нодове
  - `uv run python -m app.checkpoint demo --resume` → изпълнени са само aggregate и hitl_gate
  - `uv run python -m app.checkpoint list` → thread-овете и последният завършен нод на всеки

### T-19 — Свързване на review графа

- Риск: **medium** · Зависи от: T-08, T-10, T-13, T-14, T-15, T-16, T-17, T-18 · Изисквания: FR-6, FR-11, AC-4, AC-5, AC-6
- Резултат: review graph wiring: fetch_mr -> build_context (masked retrieval) -> security|quality|tests|docs in parallel -> aggregate -> hitl_gate on checkpointed ReviewState; reviews and findings persisted; partial review completes; CLI 'python -m app.graph <project> <iid>' and 'python -m app.reviews list|show'
- Автоматичен gate `graph`: `docker compose up -d --wait db redis && uv run pytest tests/test_graph.py -q`
- Ръчна проверка:
  - `uv run python -m app.graph <project> <iid> срещу истински тестов MR` → прогрес по нодове, крайните findings и state pending_approval
  - `uv run python -m app.reviews list / show <id>` → ред с ревюто и неговите findings
  - `uv run python -m app.events tail` → spans и четирите llm.call с цена

### T-20 — Проверки в графа (размер, бюджет, HITL, supersede)

- Риск: **high** · Зависи от: T-19 · Изисквания: FR-8, FR-13, FR-14, FR-22, FR-28, AC-7, AC-9, AC-10, AC-14, AC-20
- Резултат: review gates in the graph: MAX_DIFF_LINES skip (no LLM/embedding calls, skipped_too_large, one note), BudgetGuard block -> budget_exceeded + one note, status notes posted directly, HITL gate (AUTO_PUBLISH only if not partial, no CRITICAL, confidence >= threshold -> approved), new head supersedes older unpublished reviews
- Автоматичен gate `gates`: `docker compose up -d --wait db redis && uv run pytest tests/test_review_gates.py -q`
- Ръчна проверка:
  - `MAX_DIFF_LINES=5 uv run python -m app.graph <p> <iid>` → skipped_too_large; бележката „too large“ се вижда в GitLab MR-а; events tail не показва LLM извиквания
  - `DAILY_BUDGET_USD=0 uv run python -m app.graph <p> <iid>` → budget_exceeded и една бележка в MR-а
  - `AUTO_PUBLISH=true върху чист MR` → state approved; ако има CRITICAL, остава pending_approval
  - `нов commit в MR-а и пак app.graph` → в reviews list старото ревю е superseded

### T-21 — ARQ worker

- Риск: **medium** · Зависи от: T-07, T-20 · Изисквания: FR-4, FR-19, FR-27, FR-29, NFR-6, AC-18, AC-23, AC-24
- Резултат: ARQ worker: review job, index job (push reindex), startup checks (schema apply, price table, embedding dims), 15-minute stuck-review sweep -> failed, daily cleanup of reviews/findings/decisions/checkpoints older than 7 days
- Автоматичен gate `worker`: `docker compose up -d --wait db redis && uv run pytest tests/test_worker.py -q`
- Ръчна проверка:
  - `uv run arq app.worker.WorkerSettings и uv run fastapi dev app/api.py; отвори или обнови истински MR (или app.webhook send)` → worker-ът поема job-а; reviews list показва ново ревю в pending_approval без ръчна намеса
  - `рестарт на worker-а по време на ревю` → ревюто завършва след рестарта
  - `push към default branch` → логът на index job-а показва reindex само на променените файлове

## M7 — Одобрение и публикуване (MVP)

**Резултат:** Approver одобрява през REST API и коментарите се появяват в GitLab MR-а.

**Демо на milestone-а:** `curl …/approve` → inline коментари и summary в MR-а; при грешка `publish_failed` и после `/publish`.

### T-22 — REST API: auth и четене

- Риск: **high** · Зависи от: T-21 · Изисквания: FR-15, FR-21, FR-24, FR-31, NFR-3, AC-13, AC-19, AC-22
- Резултат: REST read API on app/api.py: Bearer GitLab token validated via /api/v4/user (never logged/stored), Reporter+ read checks, GET /reviews (pending + filtered history, readable projects only), GET /reviews/{id} with findings and total cost, GET /reviews/{id}/events in time order, GET /costs; same startup checks as worker
- Автоматичен gate `api-read`: `docker compose up -d --wait db redis && uv run pytest tests/test_api_read.py -q`
- Ръчна проверка:
  - `http://localhost:8000/docs` → Swagger UI с всички read endpoints
  - `curl -H "Authorization: Bearer $MY_TOKEN" localhost:8000/reviews?state=pending_approval` → JSON списък с ревюта
  - `/reviews/{id}, /reviews/{id}/events, /costs` → детайли с цена, events по време и разходи
  - `без токен или с токен без достъп` → 401 / 403

### T-23 — REST API: решения

- Риск: **high** · Зависи от: T-22 · Изисквания: FR-5, FR-15, FR-24, AC-8, AC-21
- Резултат: decision endpoints (Maintainer+): approve as-is or with finding subset, reject with reason, retry failed/budget_exceeded; 409 on wrong state, 409 + superseded if MR closed, 403 for Developer; insert-only decisions with username/timestamp/reason; approve sets approved and enqueues the 'publish' ARQ job without waiting
- Автоматичен gate `api-decisions`: `docker compose up -d --wait db redis && uv run pytest tests/test_api_decisions.py -q`
- Ръчна проверка:
  - `curl -X POST …/reviews/{id}/approve -d '{"finding_ids":[…]}' с Maintainer токен` → 200, state approved, ред в hitl_decisions с username, publish job в Redis
  - `същата заявка отново` → 409
  - `reject с reason` → rejected и записана причина
  - `Developer токен` → 403
  - `retry на failed ревю` → ревюто се пуска отново и стига до pending_approval

### T-24 — Publish job и повторно publish

- Риск: **high** · Зависи от: T-08, T-23 · Изисквания: FR-13, FR-16, FR-32, AC-8, AC-14, AC-32
- Резултат: ARQ publish job without LLM calls + POST /reviews/{id}/publish (Maintainer+, only publish_failed): inline discussions on changed lines via diff_refs, unchanged-line findings in summary, one summary note (note id stored; 'Changes requested' on HIGH/CRITICAL), fingerprint skip of posted findings, retries then publish_failed with error event, superseded if MR closed or newer head; never approves or merges
- Автоматичен gate `publish`: `docker compose up -d --wait db redis && uv run pytest tests/test_publish.py -q`
- Ръчна проверка:
  - `worker-ът работи; approve на ревю през API` → в GitLab MR-а има inline коментари на правилните редове и summary с „Changes requested“ при HIGH/CRITICAL; state published
  - `approve с невалиден PAT` → publish_failed; грешката се вижда в /reviews/{id}/events
  - `поправен PAT, после POST /reviews/{id}/publish` → published, без дублирани коментари и с един summary

## M8 — Готовност за експлоатация

**Резултат:** Целият стек работи в compose; офлайн suite-ът е зелен; качеството е измерено върху golden set.

**Демо на milestone-а:** `docker compose up -d --build` е healthy; `pytest` без мрежа е зелен; `app.evaluate` дава поне 4/5.

### T-25 — Deploy на api и worker в compose

- Риск: **medium** · Зависи от: T-24 · Изисквания: FR-25, AC-1
- Резултат: Dockerfile and compose api + worker services; schema re-applied on every start; stack healthy and survives restart
- Автоматичен gate `compose`: `docker compose up -d --build --wait db redis api worker && uv run pytest tests/test_compose.py -q`
- Ръчна проверка:
  - `docker compose up -d --build && docker compose ps` → всички услуги са healthy
  - `curl localhost:8000/health; docker compose restart api worker` → healthy и след рестарта
  - `истински MR при стек, пуснат изцяло в compose` → ревюто стига до pending_approval

### T-26 — Офлайн E2E и целият suite

- Риск: **medium** · Зависи от: T-24 · Изисквания: AC-3, AC-16, AC-25, NFR-8, NFR-2
- Резултат: offline end-to-end: signed webhook -> worker -> review -> approve -> publish with fakes; two deliveries with same key -> one review, at most one publication; review + ingest via base_url to fake OpenAI-compatible server; full suite passes with no network and no API keys
- Автоматичен gate `e2e`: `docker compose up -d --wait db redis && env -u OPENAI_API_KEY uv run pytest -q`
- Ръчна проверка:
  - `изключи мрежата; env -u OPENAI_API_KEY uv run pytest -q` → целият suite е зелен
  - `uv run python tests/fake_openai.py; насочи base_url към него и пусни app.graph и app.ingest` → логът на fake сървъра показва всяка заявка

### T-27 — Eval върху golden set

- Риск: **medium** · Зависи от: T-19 · Изисквания: FR-26, AC-15
- Резултат: eval command over the 5 golden diffs created by the specialist tasks: reports detection by agent type, file and overlapping lines; scoring tested offline; the real-LLM run (AC-15, >= 4/5) is manual and recorded as proof
- Автоматичен gate `eval`: `uv run pytest tests/test_evaluate.py -q`
- Ръчна проверка:
  - `uv run python -m app.evaluate` → таблица с 5 реда (diff, очакван агент, открит ✓/✗, file:lines) и обобщение, напр. „4/5“

## M9 — Dashboard

**Резултат:** Approver работи през браузъра: login, опашка, approve/reject, история, trace, разходи.

**Демо на milestone-а:** http://localhost:3000: login → approve на 2 от 3 → коментарите са в MR-а; Costs съвпада с `/costs`.

### T-28 — Dashboard: login и опашка

- Риск: **high** · Зависи от: T-24 · Изисквания: FR-30, NFR-3, AC-28, AC-29
- Резултат: Next.js TypeScript dashboard: token login checked against API and kept only in httpOnly SameSite=Strict cookie, logout, approval queue with review detail, approve all/subset, reject with required reason, publish again for publish_failed; server-side API calls only
- Автоматичен gate `dashboard-auth`: `cd dashboard && npm ci && npm run build && npx playwright test tests/auth-queue.spec.ts`
- Ръчна проверка:
  - `cd dashboard && npm run dev → http://localhost:3000` → login с GitLab токен; в DevTools cookie-то е httpOnly, а localStorage е празен
  - `опашка → ревю → approve на 2 от 3 findings` → в GitLab MR-а се появяват точно 2 коментара
  - `reject без причина` → бутонът е неактивен
  - `login като Developer и approve` → видима грешка 403

### T-29 — Dashboard: история, trace, разходи, compose

- Риск: **medium** · Зависи от: T-28, T-25 · Изисквания: FR-30, FR-25, AC-30, AC-31
- Резултат: dashboard history (project/state filters), per-review trace, costs page (today vs budget, per agent, per day); dashboard compose service reaching the API over the compose network
- Автоматичен gate `dashboard-pages`: `cd dashboard && npm run build && npx playwright test tests/pages.spec.ts`
- Автоматичен gate `dashboard-compose`: `docker compose up -d --build --wait && docker compose exec -T dashboard node -e "fetch(process.env.API_URL+'/health').then(r=>process.exit(r.ok?0:1))"`
- Ръчна проверка:
  - `страниците History, Trace и Costs` → филтрите работят; events са подредени по време с цена; сумите съвпадат с GET /costs
  - `docker compose up -d → http://localhost:3000` → dashboard-ът работи от контейнер и вижда API-то
