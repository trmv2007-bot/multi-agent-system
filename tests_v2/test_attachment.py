"""Phase 31 R4-14: attach a claim to the page that asserts it, not the one that repeats it.

The fixture is two excerpts of round 4's own captures: the Implementation Note
Q1 extracted from, and the minutes page it also captured, which states the
decision itself. A third capture from the same run (the 2026 statement) states a
different decision with different numerals and must never be preferred.
"""

from __future__ import annotations

import json
from pathlib import Path

from mas.agents.attachment import prefer_attachment, rank_attachments
from mas.ledger.models import SnapshotText

FIXTURE = json.loads(
    (Path(__file__).parent / "fixtures" / "p31" / "q1_attachment.json").read_text(encoding="utf-8")
)


def _snapshot(item: dict[str, str]) -> SnapshotText:
    return SnapshotText(source_id=item["source_id"], sha256=item["sha256"], text=item["text"])


def test_the_decision_page_outranks_the_directive() -> None:
    """The minutes sentence that decided the range wins over the Desk directive."""
    ranked = rank_attachments(
        FIXTURE["claim_text"],
        FIXTURE["directive"]["quote"],
        [_snapshot(FIXTURE["directive"]), _snapshot(FIXTURE["statement"])],
    )
    assert ranked, "the minutes page states the decision the claim reports"
    best = ranked[0]
    assert best.source_id == FIXTURE["statement"]["source_id"]
    assert best.quote.startswith("In support of its goals, the Committee decided")
    assert "4-1/4 to 4-1/2 percent" in best.quote
    assert best.score >= 10
    assert "target" in best.shared_terms and "funds" in best.shared_terms


def test_a_decision_with_different_numerals_is_never_preferred() -> None:
    """The 2026 statement has the decision verb and the objects, not the numerals."""
    ranked = rank_attachments(
        FIXTURE["claim_text"],
        FIXTURE["directive"]["quote"],
        [_snapshot(FIXTURE["directive"]), _snapshot(FIXTURE["other_decision"])],
    )
    assert ranked == []
    assert (
        prefer_attachment(
            FIXTURE["claim_text"],
            FIXTURE["directive"]["quote"],
            [_snapshot(FIXTURE["directive"]), _snapshot(FIXTURE["other_decision"])],
        )
        is None
    )


def test_a_claim_whose_only_source_is_the_directive_is_unchanged() -> None:
    """No better captured sentence exists, so the claim keeps the directive."""
    snapshots = [_snapshot(FIXTURE["directive"])]
    assert rank_attachments(FIXTURE["claim_text"], FIXTURE["directive"]["quote"], snapshots) == []
    assert (
        prefer_attachment(FIXTURE["claim_text"], FIXTURE["directive"]["quote"], snapshots) is None
    )


def test_a_claim_already_attached_to_the_decision_is_not_moved() -> None:
    """A decision quote is the document that made the decision; nothing to rank."""
    assert (
        rank_attachments(
            FIXTURE["claim_text"],
            FIXTURE["statement"]["quote"],
            [_snapshot(FIXTURE["directive"]), _snapshot(FIXTURE["statement"])],
        )
        == []
    )
