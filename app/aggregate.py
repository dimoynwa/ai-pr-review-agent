"""The aggregator (FR-12): filter and deduplicate the specialists' findings.

:func:`aggregate` takes the MR diff and every finding the specialists returned
(``ReviewState["findings"]``) and, in this order:

1. drops a finding whose ``file_path`` is not a file of the diff (new side);
2. merges findings on the same file, with overlapping lines and the same
   ``category``: the most confident one is kept - a CRITICAL one first, so a
   group with a CRITICAL finding stays CRITICAL - and the other agents go into
   its ``agreed_agents``;
3. drops a finding below ``MIN_FINDING_CONFIDENCE``, unless it is CRITICAL.

``overall_confidence`` is the mean confidence of the kept findings, 1.0 when
none are kept. Deduplicating before the confidence cut lets a low-confidence
duplicate still count as agreement.

Manual check::

    uv run python -m app.aggregate tests/fixtures/findings_sample.json

``FILE`` is JSON ``{"diff": "...", "findings": [...]}``; the command prints the
kept findings, the dropped ones with their reason, and ``overall_confidence``.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from collections.abc import Sequence
from pathlib import Path
from typing import Any, NamedTuple

from app.config import Settings
from app.specialists.security import table

_NEW_FILE = re.compile(r"^\+\+\+ b/(.+?)\s*$", re.MULTILINE)


class Aggregated(NamedTuple):
    kept: list[dict[str, Any]]
    dropped: list[tuple[dict[str, Any], str]]  # (finding, reason)
    overall_confidence: float


def diff_files(diff: str) -> set[str]:
    """Paths of the files the diff changes, on the new side (deleted files excluded)."""
    return set(_NEW_FILE.findall(diff))


def _same_issue(a: dict[str, Any], b: dict[str, Any]) -> bool:
    return (a["file_path"] == b["file_path"] and a["category"] == b["category"]
            and a["line_start"] <= b["line_end"] and b["line_start"] <= a["line_end"])


def aggregate(diff: str, findings: list[dict[str, Any]], min_confidence: float) -> Aggregated:
    """Apply FR-12 to ``findings``; the input dicts are not modified."""
    files = diff_files(diff)
    dropped: list[tuple[dict[str, Any], str]] = []
    unique: list[dict[str, Any]] = []
    # CRITICAL first, then most confident: the first finding of a duplicate group is
    # the one kept, so a CRITICAL duplicate is never merged away (FR-12, AC-20, FR-14).
    order = sorted(findings, key=lambda f: (f["severity"] == "CRITICAL", f["confidence"]),
                   reverse=True)
    for finding in order:
        finding = {**finding, "agreed_agents": list(finding.get("agreed_agents") or [])}
        if finding["file_path"] not in files:
            dropped.append((finding, "out-of-diff"))
            continue
        kept = next((k for k in unique if _same_issue(k, finding)), None)
        if kept is None:
            unique.append(finding)
            continue
        agent = finding["agent_type"]
        if agent != kept["agent_type"] and agent not in kept["agreed_agents"]:
            kept["agreed_agents"].append(agent)
        dropped.append((finding, f"duplicate of {kept['agent_type']} "
                                 f"{kept['file_path']}:{kept['line_start']}-{kept['line_end']}"))
    result: list[dict[str, Any]] = []
    for finding in unique:
        if finding["confidence"] < min_confidence and finding["severity"] != "CRITICAL":
            dropped.append((finding, f"low-confidence ({finding['confidence']:.2f} < {min_confidence:.2f})"))
        else:
            result.append(finding)
    overall = sum(f["confidence"] for f in result) / len(result) if result else 1.0
    return Aggregated(result, dropped, overall)


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m app.aggregate", description="Filter and deduplicate findings (FR-12).")
    parser.add_argument("file", help='JSON {"diff": "...", "findings": [...]}')
    parser.add_argument("--min-confidence", type=float,
                        default=Settings.model_fields["min_finding_confidence"].default,
                        help="MIN_FINDING_CONFIDENCE (default %(default)s)")
    args = parser.parse_args(argv)
    data = json.loads(Path(args.file).read_text())
    out = aggregate(data["diff"], data["findings"], args.min_confidence)
    print(f"KEPT ({len(out.kept)})")
    print(table(out.kept))
    for finding in out.kept:
        if finding["agreed_agents"]:
            print(f"  {finding['agent_type']} {finding['file_path']}:{finding['line_start']}"
                  f" agreed_agents={finding['agreed_agents']}")
    print(f"\nDROPPED ({len(out.dropped)})")
    for finding, reason in out.dropped:
        print(f"  {finding['agent_type']:<8} {finding['severity']:<8} {finding['category']:<14} "
              f"{finding['file_path']}:{finding['line_start']}-{finding['line_end']}  {reason}")
    print(f"\noverall_confidence={out.overall_confidence:.2f}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
