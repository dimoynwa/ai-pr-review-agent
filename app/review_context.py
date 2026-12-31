"""Retriever-neutral review context (FR-10, FR-34, DECISION-7f376d09).

A :class:`ContextRetriever` turns an MR into a :class:`ReviewContext`. The
specialists, the size cap and storage in ``reviews.context`` see only the
``ReviewContext``, never the retriever that built it, so a retriever (the
Grode one, :class:`app.context.GrodeRetriever`) can later be joined or
replaced by another.

Manual check::

    uv run python -m app.review_context demo
    uv run python -m app.review_context demo --max-tokens 50

The first prints a sample context as the specialists receive it; the second
caps it, so later items are listed by title only and ``capped="true"``.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from collections.abc import Sequence
from dataclasses import asdict, dataclass, field, replace
from html import escape
from typing import Any, Protocol, runtime_checkable

# Closing tags inside untrusted text would end its section early (NFR-5).
_CLOSING_TAG = re.compile(r"</(item|omitted|review_context)", re.IGNORECASE)


def _neutralize(text: str) -> str:
    """``</item>`` becomes ``<\\/item>``: still readable, no longer a delimiter."""
    return _CLOSING_TAG.sub(r"<\\/\1", text)


def estimate_tokens(text: str) -> int:
    """Rough token count, 4 characters each (the same estimate as app.models)."""
    return len(text) // 4 + 1


@dataclass(frozen=True)
class ContextItem:
    """One piece of context: ``kind`` such as method, caller, endpoint, io, test or file."""

    kind: str
    title: str
    text: str

    def render(self) -> str:
        return (
            f'<item kind="{escape(self.kind)}" title="{escape(self.title)}">\n'
            f"{_neutralize(self.text)}\n</item>"
        )


@dataclass(frozen=True)
class ReviewContext:
    """What the specialists get next to the diff; ``omitted`` lists titles cut by the cap."""

    items: list[ContextItem]
    source: str
    capped: bool = False
    omitted: list[str] = field(default_factory=list)

    def render(self) -> str:
        """Delimited untrusted data for the specialist prompt (FR-10, NFR-5)."""
        parts = [f'<review_context source="{escape(self.source)}" capped="{str(self.capped).lower()}">']
        parts += [item.render() for item in self.items] or ["(no context)"]
        if self.omitted:
            listed = "\n".join(f"- {_neutralize(title)}" for title in self.omitted)
            parts.append(f"<omitted reason=\"context cap\">\n{listed}\n</omitted>")
        parts.append("</review_context>")
        return "\n".join(parts)

    def cap(self, max_tokens: int) -> ReviewContext:
        """Keep items in order while they fit; list the rest by title only (FR-34)."""
        kept: list[ContextItem] = []
        used = 0
        for index, item in enumerate(self.items):
            used += estimate_tokens(item.render())
            if used > max_tokens:
                rest = [i.title for i in self.items[index:]]
                return replace(self, items=kept, capped=True, omitted=self.omitted + rest)
            kept.append(item)
        return self

    def to_json(self) -> str:
        return json.dumps(asdict(self))

    @classmethod
    def from_json(cls, raw: str) -> ReviewContext:
        data = json.loads(raw)
        return cls(
            items=[ContextItem(**item) for item in data["items"]],
            source=data["source"],
            capped=data["capped"],
            omitted=data["omitted"],
        )


@runtime_checkable
class ContextRetriever(Protocol):
    """Builds the review context of one MR from its ``diff_refs`` and per-file diffs."""

    async def retrieve(
        self, project_id: int, diff_refs: dict[str, str], diffs: list[dict[str, Any]]
    ) -> ReviewContext: ...


def sample() -> ReviewContext:
    """A small context in the shape a graph retriever produces."""
    method = "com.acme.OrderService#place(Order)"
    return ReviewContext(
        source="demo",
        items=[
            ContextItem("method", f"modified {method}", "public void place(Order o) {\n  repo.save(o);\n}"),
            ContextItem("caller", "caller com.acme.OrderController#create(OrderRequest)",
                        "orders.place(request.toOrder());"),
            ContextItem("endpoint", "endpoints reaching it", "POST /api/v1/orders"),
            ContextItem("io", "I/O after it", "OrderRepository#save(Order) [db.write]"),
            ContextItem("test", "covering tests", "OrderServiceTest#placeSavesTheOrder()"),
        ],
    )


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m app.review_context", description=__doc__.splitlines()[0]
    )
    commands = parser.add_subparsers(dest="command", required=True)
    demo = commands.add_parser("demo", help="print a sample context as the specialists see it")
    demo.add_argument("--max-tokens", type=int, help="apply the context cap first")
    args = parser.parse_args(argv)
    context = sample()
    if args.max_tokens is not None:
        context = context.cap(args.max_tokens)
    print(context.render())
    return 0


if __name__ == "__main__":
    sys.exit(main())
