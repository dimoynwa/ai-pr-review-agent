"""Review graph state (FR-6, FR-11).

``ReviewState`` is what every node of the review graph reads and returns. The
four specialists run in parallel in one LangGraph step, so the fields they
write - ``findings`` and ``failed_agents`` - have an append reducer: each
branch's update is added to the others', never overwrites them.

Manual check::

    uv run python -m app.state

runs a stub graph with four parallel branches, one of them failing, and
prints the merged state: the other three branches' findings,
``failed_agents=['docs']`` and ``partial=True``.
"""

from __future__ import annotations

import operator
from collections.abc import Callable
from typing import Annotated, Any, TypedDict

from langgraph.graph import END, START, StateGraph

from app.review_context import ReviewContext, sample

AGENTS = ("security", "quality", "tests", "docs")


class ReviewState(TypedDict, total=False):
    # Id of the row in the reviews table; also the checkpoint thread id (T-18).
    # Example: 42
    review_id: int
    # GitLab project id of the MR.
    # Example: 1187
    project_id: int
    # MR number within the project (the iid GitLab shows, not its global id).
    # Example: 909 (the "!909" in the MR URL)
    mr_iid: int
    # Commit the review is for; a newer head supersedes this review.
    # Example: "4a441f18c4f7d36a4536fba8eb1dc76b00bf4b34"
    head_sha: str
    # Unified diff of the MR, as the specialists receive it.
    # Example: "--- a/src/main/java/com/acme/OrderService.java\n+++ b/...\n@@ -21,3 +21,4 @@\n-    repo.save(o);\n+    repo.saveAndFlush(o);"
    diff: str
    # GitLab's base_sha, start_sha and head_sha, used to build the graph
    # context and to position inline comments when publishing.
    # Example: {"base_sha": "9f1c2e0...", "start_sha": "9f1c2e0...", "head_sha": "4a441f1..."}
    diff_refs: dict[str, str]
    # Code context around the changed methods (callers, endpoints, I/O,
    # tests), built once by build_context and read by every specialist.
    # Example: ReviewContext(source="grode", items=[ContextItem("caller",
    #   "caller com.acme.OrderController#create(OrderRequest)", "orders.place(request.toOrder());")])
    context: ReviewContext
    # Every finding the specialists returned; parallel branches append.
    # Example: [{"agent_type": "security", "category": "injection", "severity": "HIGH",
    #   "file": "src/main/java/com/acme/OrderRepo.java", "start_line": 31, "end_line": 33,
    #   "summary": "SQL built by string concatenation", "confidence": 0.9}]
    findings: Annotated[list[dict[str, Any]], operator.add]
    # Specialists that failed (error, timeout or invalid output); parallel
    # branches append.
    # Example: ["docs"]
    failed_agents: Annotated[list[str], operator.add]
    # True when at least one specialist failed; a partial review is never
    # auto-published.
    # Example: True (when failed_agents == ["docs"])
    partial: bool
    # Findings left after the aggregator filtered and deduplicated them.
    # Example: the injection finding above, with "agreed_agents": ["quality"]
    #   when the quality agent reported the same lines too
    kept_findings: list[dict[str, Any]]
    # Mean confidence of kept_findings (1.0 when none); used by the auto-publish gate.
    # Example: 0.85
    overall_confidence: float
    # Review state, one of the reviews.state values in schema.sql.
    # Example: "pending_approval" (others: "skipped_too_large", "budget_exceeded", "failed")
    status: str


# --- Test and demo only: not the review graph (that is T-19). ---------------


def __stub_graph(fail: str | None = None):
    """TEST/DEMO ONLY. Four parallel stub specialists, then a join that sets ``partial``.

    Used by ``tests/test_state.py`` and ``python -m app.state`` to show the
    reducers merging parallel branches. The stub for ``fail`` raises; like a
    real specialist node it catches its own error and records itself in
    ``failed_agents``.
    """

    def specialist(agent: str) -> Callable[[ReviewState], dict[str, Any]]:
        def node(state: ReviewState) -> dict[str, Any]:
            try:
                if agent == fail:
                    raise TimeoutError(f"{agent} timed out")
                finding = {"agent_type": agent, "file": "A.java", "summary": f"{agent} finding"}
                return {"findings": [finding]}
            except Exception:
                return {"failed_agents": [agent]}

        return node

    def join(state: ReviewState) -> dict[str, Any]:
        return {"partial": bool(state.get("failed_agents")), "status": "pending_approval"}

    graph = StateGraph(ReviewState)
    for agent in AGENTS:
        graph.add_node(agent, specialist(agent))
        graph.add_edge(START, agent)
    graph.add_node("join", join)
    graph.add_edge(list(AGENTS), "join")
    graph.add_edge("join", END)
    return graph.compile()


def main() -> int:
    state = __stub_graph(fail="docs").invoke(
        {"review_id": 1, "project_id": 1, "mr_iid": 1, "head_sha": "abc", "diff": "",
         "diff_refs": {}, "context": sample(), "findings": [], "failed_agents": []}
    )
    for finding in state["findings"]:
        print(f"finding  {finding['agent_type']:<8} {finding['summary']}")
    print(f"failed_agents={state['failed_agents']}  partial={state['partial']}  "
          f"status={state['status']}  context items={len(state['context'].items)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
