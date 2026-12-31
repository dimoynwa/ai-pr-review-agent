"""Contract for the aggregator (FR-12, AC-20, AC-27). Offline: no DB, no model."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from app.aggregate import aggregate, diff_files, main
from app.findings import Finding

SAMPLE = Path(__file__).resolve().parent / "fixtures" / "findings_sample.json"
DIFF = json.loads(SAMPLE.read_text())["diff"]
REPO = "src/main/java/com/acme/orders/OrderRepository.java"
CLIENT = "src/main/java/com/acme/orders/PaymentClient.java"


def finding(agent: str = "security", *, path: str = REPO, lines: tuple[int, int] = (21, 23),
            category: str = "injection", severity: str = "HIGH", confidence: float = 0.9) -> dict[str, Any]:
    return Finding(agent_type=agent, severity=severity, category=category, summary="s",
                   file_path=path, line_start=lines[0], line_end=lines[1], suggestion="",
                   confidence=confidence, rationale="r").model_dump()


def test_diff_files_are_the_new_side_paths() -> None:
    assert diff_files(DIFF) == {REPO, CLIENT}
    assert diff_files("--- a/gone.py\n+++ /dev/null\n@@ -1 +0,0 @@\n-x\n") == set()


def test_cross_agent_dedupe_keeps_the_most_confident_and_names_the_other_agent() -> None:
    # AC-27: same file, overlapping lines, same category, different agents -> one finding.
    quality = finding("quality", lines=(22, 22), confidence=0.7)
    security = finding("security", lines=(21, 23), confidence=0.9)
    out = aggregate(DIFF, [quality, security], 0.5)
    assert [(f["agent_type"], f["agreed_agents"]) for f in out.kept] == [("security", ["quality"])]
    assert out.dropped[0][0]["agent_type"] == "quality"
    assert out.dropped[0][1].startswith("duplicate")
    assert quality["agreed_agents"] == [] and security["agreed_agents"] == []  # inputs untouched


def test_not_merged_when_lines_do_not_overlap_or_category_differs() -> None:
    a = finding("security", lines=(21, 22))
    b = finding("quality", lines=(23, 23))
    c = finding("quality", lines=(21, 22), category="logic-error")
    assert len(aggregate(DIFF, [a, b, c], 0.5).kept) == 3


def test_same_agent_duplicate_is_dropped_without_listing_itself() -> None:
    out = aggregate(DIFF, [finding(confidence=0.9), finding(confidence=0.6)], 0.5)
    assert len(out.kept) == 1 and out.kept[0]["agreed_agents"] == []


def test_low_confidence_critical_is_kept_and_out_of_diff_dropped() -> None:
    # AC-20: a CRITICAL below MIN_FINDING_CONFIDENCE survives.
    critical = finding(path=CLIENT, lines=(10, 10), category="secrets",
                       severity="CRITICAL", confidence=0.2)
    weak = finding("quality", category="complexity", severity="MEDIUM", confidence=0.3)
    outside = finding("tests", path="src/Other.java", category="missing-test", confidence=0.95)
    high = finding(confidence=0.8)
    out = aggregate(DIFF, [critical, weak, outside, high], 0.5)
    assert sorted(f["severity"] for f in out.kept) == ["CRITICAL", "HIGH"]
    reasons = {f["agent_type"] + f["category"]: why for f, why in out.dropped}
    assert reasons["testsmissing-test"] == "out-of-diff"
    assert reasons["qualitycomplexity"].startswith("low-confidence")
    assert out.overall_confidence == pytest.approx((0.2 + 0.8) / 2)


@pytest.mark.parametrize(("critical_conf", "other_conf"), [(0.3, 0.4), (0.6, 0.9)])
def test_critical_duplicate_wins_over_a_more_confident_one(
        critical_conf: float, other_conf: float) -> None:
    # A CRITICAL merged into a more confident HIGH would be lost below the cut
    # (0.3/0.4) or would let the review auto-publish without a CRITICAL (0.6/0.9).
    critical = finding("security", severity="CRITICAL", confidence=critical_conf)
    other = finding("quality", severity="HIGH", confidence=other_conf)
    out = aggregate(DIFF, [other, critical], 0.5)
    assert [(f["agent_type"], f["severity"], f["agreed_agents"]) for f in out.kept] == [
        ("security", "CRITICAL", ["quality"])]
    assert out.overall_confidence == pytest.approx(critical_conf)


def test_overall_confidence_is_one_when_nothing_is_kept() -> None:
    assert aggregate(DIFF, [], 0.5).overall_confidence == 1.0
    assert aggregate(DIFF, [finding(confidence=0.1)], 0.5).overall_confidence == 1.0


def test_cli_prints_kept_dropped_with_reasons_and_overall_confidence(
        capsys: pytest.CaptureFixture[str]) -> None:
    assert main([str(SAMPLE)]) == 0
    out = capsys.readouterr().out
    for expected in ("KEPT (3)", "DROPPED (3)", "out-of-diff", "duplicate of security",
                     "agreed_agents=['quality']", "low-confidence", "CRITICAL",
                     "overall_confidence=0.63"):
        assert expected in out
