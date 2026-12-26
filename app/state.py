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
    review_id: int
    project_id: int
    mr_iid: int
    head_sha: str
    diff: str
    diff_refs: dict[str, str]
    context: ReviewContext
    findings: Annotated[list[dict[str, Any]], operator.add]
    failed_agents: Annotated[list[str], operator.add]
    partial: bool
    kept_findings: list[dict[str, Any]]
    overall_confidence: float
    status: str


def stub_graph(fail: str | None = None):
    """Four parallel stub specialists, then a join that sets ``partial``.

    The stub for ``fail`` raises; like a real specialist node it catches its
    own error and records itself in ``failed_agents``.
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
    state = stub_graph(fail="docs").invoke(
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
