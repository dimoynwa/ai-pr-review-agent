# Spike: codeatlas code graph instead of vector retrieval

> Superseded on 2026-12-26 by DECISION-1f1dad99: the graph comes from the Grode library instead of codeatlas. The context design here (head and base graphs, method mapping by span, callers, endpoints, I/O, covering tests) still holds; the codeatlas-specific parts (CLI install, version check, batch queries) do not.

Date: 2026-12-12. Status: findings for a human decision. No product code was
changed; the throwaway spike script lived outside the repository.

## Question

Can a codeatlas graph of the exact MR commits replace the vector database
(`code_chunks`, embeddings, `ingest`, push reindex) as the review context, and
what does that change in the plan? Sub-question: is a graph of `base_sha` worth
having next to the graph of `head_sha`?

## Verdict

Yes, for Java. The diff maps exactly to graph methods, the context is small and
relevant, the base graph proves or disproves deletions, and the test graph
names the tests that reach a changed method. The embedding stack can be
removed from the specification. Two gaps need handling in the design, not in
codeatlas: framework entry points have no static callers, and each `codeatlas q`
call costs about 0.5 s, so queries must be batched.

## Setup

- Target: `paysafe/consumer/core-wallet/paysafe-wallet-onboarding` (1,805 files,
  1,208 Java).
- codeatlas 1.0.0 (graph schema v40), JSON store, CLI only.
- Snapshots: GitLab `repository/archive.tar.gz?sha=<sha>` for `head_sha` and
  `base_sha` of each MR (read-only token, `read_repository`). No clone.
- MRs:
  - !879 "Persist non-null request context into execution context": modifies
    existing methods (+47 -48 Java, 5 main files, 5 test files, 2 non-Java).
  - !893 "Remove dead code": deletions (-196 Java, 16 main files).
- Mapping: diff hunks give the touched new-side lines (added lines and the
  position of each deletion) and removed old-side lines. A method is changed if
  its `start_line..end_line` span in the graph covers a touched line. Head
  methods also present in the base graph are `modified`, head-only are `added`,
  base-only are `deleted`.
- Context per changed method: its source (sliced by span from the same
  snapshot), up to five direct callers' source, endpoints that reach it, and
  I/O (db, http, cache, kafka) reached after it.

## Measurements

| Step | Result |
|---|---|
| Archive download per snapshot | 1.1 MB, 2.4-5.3 s |
| `codeatlas index` per snapshot (main only) | 4.5-5.3 s, ~7.7k nodes, ~12.6k edges |
| Same with `--include-tests` | 11.9 s, 11.4k nodes, 31.9k edges |
| Graph size, main only | 11.6 MB JSON, 0.69 MB gzip |
| Graph size, with tests | 22 MB JSON, 1.4 MB gzip |
| `codeatlas q` per call (loads the JSON each time) | 0.52 s average, 1.04 s max (128 calls) |
| !879: changed methods | 4 modified, 2 added, 0 deleted |
| !879: context vs diff | ~2.4k tokens of context for a ~2.8k-token diff |
| !893: changed methods | 1 modified, 25 deleted |
| !893: context vs diff | ~1.4k tokens of context for a ~2.9k-token diff |

## Findings

1. **Diff to methods works.** Every Java file in both MRs mapped to the right
   methods by span. Test files map to nothing unless the graph is built with
   `--include-tests`.
2. **Context is relevant and small.** For !879 the new method
   `ProcessContextService#copyRequestContextTo` came back with its 4 callers
   (all four tasks the MR edits), and each task came with the HTTP and cache
   calls it reaches. This is the context a reviewer needs. Text similarity would
   not reliably return it.
3. **The base graph pays off for deletions.** For !893 every deleted method had
   no caller that survives into head, which is evidence that the code was dead.
   Negative control: simulating the deletion of
   `ProcessContextService#getRequestContext()` in !879's base graph returns 10
   callers that would break. Without a base graph a deleted method has no node
   to ask about. Recommendation: build both graphs. Use head for modified and
   added methods and base for deleted ones.
4. **The test graph names the covering tests.** With `--include-tests`, 16 of
   the 20 transitive callers of `copyRequestContextTo` are tests, for example
   `ProcessContextServiceTest#whenCopyRequestContextToThenPersistNonNullValues`.
   This gives the tests specialist direct evidence for `missing-test` and
   `weak-test`.
5. **Gap: framework entry points.** The `executeTask` methods extend Flowable's
   `JavaTask` and are invoked by the engine from BPMN, so they have 0 static
   callers and no endpoint reaches them. This is correct for static analysis, not
   a bug. Downstream analysis still works: 140 methods are reachable from
   `SendSmsTask#executeTask`. The prompt must say that "no callers" can mean
   "framework-invoked".
6. **Noise to filter.** Implicit or Lombok constructors show up as changed
   methods with a one-line `@Component` span. A caller that is itself in the
   diff is repeated. Both are easy to filter.
7. **Latency.** One `codeatlas q` call loads the whole graph. 26 changed methods
   with 4 queries each took about 55 s for !893. Use one process per review that
   loads the graph once (the codeatlas Python library, or one script run with the
   codeatlas tool environment), and cap how many methods get full context.
8. **Non-Java files** (yaml, properties, gradle, sql) are left to the agent, as
   decided. The specialists get the diff, and an agent may read a small file from
   the head snapshot.

## Proposed design

```
review job (project_id, mr_iid, head_sha)
  fetch_mr        diff + diff_refs                                   (T-08)
  snapshots       archive of head_sha and base_sha -> temp dirs      (GitLab client)
  graphs          cache by (project_id, sha) in Postgres (gzip bytea, 7-day retention);
                  on a miss: codeatlas index --include-tests -> store
  map_diff        hunks -> modified / added / deleted method ids by span
  context         per method, in one codeatlas process:
                    head: source, direct callers (source), endpoints -> it, it -> tag:io, tests -> it
                    base (deleted): callers that survive into head
                  dedupe, drop implicit constructors, cap size; stored with the review
  specialists     masked diff + masked context                       (T-11..T-16)
```

The graph is built on demand for the MR commits. There is no default-branch
index, no push reindex and no embedding model.

## Plan impact

### Specification

| Item | Change |
|---|---|
| FR-17 (hybrid retrieval) | Replace: graph context for changed methods (callers, endpoints, I/O, covering tests, surviving callers of deleted methods) from head and base graphs. |
| FR-18 (`ingest`) | Replace: graph of a commit from its GitLab archive, cached per (project, sha). |
| FR-19 (push reindex) | Remove. |
| FR-1, FR-4 | Remove the Push Hook and the index job. Only MR events are handled. |
| FR-10 | "top-k code chunks" becomes "graph context". |
| FR-8, FR-9, FR-20, FR-22, FR-29 | Drop the "embedding" wording. Only chat calls remain. |
| FR-23 | Drop the embedding model, `EMBEDDING_DIMENSIONS` and `EMBEDDING_REQUEST_DIMENSIONS`. |
| FR-25 | Postgres no longer needs `vector` and `vectorscale`. TimescaleDB stays. |
| FR-27 | Add graph-cache retention (7 days). |
| NFR-4 | Stricter: only the masked diff, the masked graph context and prompts leave the network. |
| NFR-6 | Embeddings out. The archive download and codeatlas run need a timeout. |
| NFR-9 | Replace pgvector and pgvectorscale with codeatlas (pinned version). |
| AC-1 | No `vector`/`vectorscale` extensions and no `code_chunks` table. Add the graph cache table. |
| AC-9, AC-10, AC-25 | Drop embedding and `ingest` wording. |
| AC-12 | Replace: on a fixture MR the context contains the callers of a changed method and the surviving callers of a deleted one. A repeat review of the same sha does not re-index. |
| AC-17 | Drop "a push to a non-default branch enqueues nothing". |
| AC-26 | Remove. |
| Assumptions (retrieval from default branch; 256-dim embeddings) | Replace: context comes from the exact MR commits. codeatlas covers Java, and other files are read by the agent. |
| Non-goal "AST- or language-specific chunking" | Remove. The graph is AST-based by design. |
| New | Mapping from diff to methods, context size cap, wording for framework-invoked methods, codeatlas as a dependency. |

### Tasks

| Task | State | Change |
|---|---|---|
| T-02 schema | done | Follow-up: drop `code_chunks`, the vector extensions and the dimension check. Add `code_graphs (project_id, sha, graph bytea, created_at)` with retention. |
| T-05 models | done | Follow-up: remove the embedding model, `embed()`, the embedding settings and prices. Chat stays. |
| T-06, T-30 masking | done | Unchanged. The graph context passes through `Models` masking. |
| T-07 webhook | done | Follow-up: remove push routing, the `index` job and the push fixture. |
| T-08 GitLab | done | Add `archive(project, sha)`. |
| T-09 ingest | queued | Replace with "graph of a commit": archive, `codeatlas index --include-tests`, cache in Postgres, timeouts, `gitlab`/`codeatlas` events. |
| T-10 retrieval | queued | Replace with "diff to methods to context": span mapping, head/base queries in one process, filtering, size cap. Manual check on a real MR. |
| T-11 runner | queued | `chunks` becomes `context`. Delimited untrusted data stays. |
| T-12 state | queued | `context chunks` becomes `graph context`. |
| T-13..T-16 specialists | queued | Prompts explain the context sections. The tests specialist uses the covering tests. |
| T-19 graph wiring | queued | `build_context` uses the new T-10. Depends on the new T-09/T-10. |
| T-20 gates | queued | The diff-size skip also skips graph building. Embedding wording goes away. |
| T-21 worker | queued | No index job and no embedding-dimension startup check. Check that codeatlas is on PATH with the pinned version. Add graph-cache cleanup to the daily job. |
| T-25 Docker | queued | Install pinned codeatlas in the image. It comes from internal GitLab, so the build needs read access. |
| T-26 offline e2e | queued | Drop `ingest`. Use fixture archives instead of the network. |
| T-22..T-24, T-27..T-29 | queued | Unchanged. T-29 could show the review context. |

Net effect: less infrastructure (no embedding provider, key, cost, vector
extensions, ingest CLI, push path) in exchange for one pinned internal CLI. The
remaining work is about the same: two tasks are replaced, not added, and three
done tasks get small removal follow-ups.

## Risks and open points

- **Building the image with codeatlas.** codeatlas installs from internal
  GitLab, so the Docker build needs a read token or a prebuilt wheel.
- **Upgrades.** codeatlas output can change between versions. Pin the version
  and store it with each cached graph, so an upgrade invalidates the cache.
- **Languages.** Only Java (and TypeScript) get structure. Other code still gets
  the diff and the agent's own reading.
- **Large MRs.** Context per method must be capped. A rename of many methods
  could otherwise blow the budget. FR-8's diff-size limit still applies first.
- **Untrusted code.** Archives are MR content. Extract them with
  `tarfile` filter `data` into a fresh temp dir and never execute them. codeatlas
  only parses.

## Next steps (if approved)

1. Reopen the plan in Genesis. Amend SPEC.md as above and re-check and
   re-approve the spec and plan.
2. Replace T-09 and T-10. Add follow-ups to remove the embedding parts of
   T-02, T-05 and T-07.
3. Record the decision (graph context instead of vector retrieval) with this
   file as its source.
