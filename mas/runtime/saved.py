"""Saved answers: a name for one run's answer, and the rules for giving it.

Saving is metadata. The run row, its ledger and its trace are untouched: a save
writes one row in the ``saved`` table of the run index, carrying a title and the
moment it was kept. Everything the answer rests on is already in the ledger, so
naming it cannot change it, and a prune can still reason from the ledger alone
about which captures a saved answer cites.

Only a terminal research run can be saved. A run that is still writing may still
change its answer, so a name given now could point at different words later; and
a build or a computer run has no answer to name, so a title for one would be a
title for nothing. When no title is given, the question becomes the name: a
saved answer is never unnamed, and the sentence the person wrote is the one they
will recognise in a list.
"""

from __future__ import annotations

from typing import Final

from mas.runtime.engine import RunStore, SavedRun
from mas.runtime.state import TERMINAL_STATUSES, RunState

TITLE_MAX_CHARS: Final = 200
"""A title is one line. Longer input is refused, never silently cut."""

DEFAULT_TITLE_CHARS: Final = 80
"""How much of a question an automatic title keeps."""

ELLIPSIS: Final = "…"


class SavedAnswerError(Exception):
    """A save that cannot be made, as the one sentence a person reads."""


def title_from(question: str, *, limit: int = DEFAULT_TITLE_CHARS) -> str:
    """A title from a question: one line, cut at a word boundary when long.

    This is only the default. An explicitly given title is kept as it was given
    (whitespace collapsed), because the person chose those words.
    """
    words = " ".join((question or "").split())
    if not words:
        return "Untitled answer"
    if len(words) <= limit:
        return words
    cut = words[:limit]
    if " " in cut:
        cut = cut.rsplit(" ", 1)[0]
    return f"{cut.rstrip(' ,.;:')}{ELLIPSIS}"


def clean_title(title: str) -> str:
    """One line of text, or a refusal when it is too long to be a title."""
    words = " ".join((title or "").split())
    if len(words) > TITLE_MAX_CHARS:
        raise SavedAnswerError(
            f"a title is one line of at most {TITLE_MAX_CHARS} characters; "
            f"that one is {len(words)}"
        )
    return words


def save_run(store: RunStore, run_id: str, *, title: str = "") -> SavedRun:
    """Name a finished research run's answer, or rename an already saved one."""
    row = store.run_row(run_id)
    if row is None:
        raise SavedAnswerError(f"there is no run {run_id} in this state directory to save")
    if row.mode != "research":
        raise SavedAnswerError(
            f"{run_id} is a {row.mode} run; only a research answer can be saved"
        )
    state = store.load_state(run_id)
    if state.status not in TERMINAL_STATUSES:
        raise SavedAnswerError(
            f"run {run_id} is still {state.status}; an answer can be saved once it is finished"
        )
    named = clean_title(title) or title_from(state.question)
    return store.set_saved(run_id, title=named)


def unsave_run(store: RunStore, run_id: str) -> bool:
    """Forget a name. The run and its ledger stay exactly as they were."""
    return store.clear_saved(run_id)


def saved_answers(store: RunStore) -> list[SavedRun]:
    """Every saved answer, newest save first."""
    return store.saved_rows()


def saved_status(state: RunState) -> str:
    """The short status word ``mas saved`` prints, with its two qualifiers.

    ``status_line`` is the sentence for one run's full report; a list row needs
    the same facts in one or two words, so a degraded or partial answer is
    marked here and explained where the run is opened.
    """
    marks: list[str] = []
    if state.partial and state.status == "succeeded":
        marks.append("partial")
    if state.degraded:
        marks.append("degraded")
    return f"{state.status} ({', '.join(marks)})" if marks else state.status


__all__ = [
    "DEFAULT_TITLE_CHARS",
    "TITLE_MAX_CHARS",
    "SavedAnswerError",
    "clean_title",
    "save_run",
    "saved_answers",
    "saved_status",
    "title_from",
    "unsave_run",
]
