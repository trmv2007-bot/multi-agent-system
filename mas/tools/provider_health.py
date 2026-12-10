"""Per-provider search health, remembered across runs.

Phase 18's second recommendation and phase 20's first measured fact: this
machine's Mojeek address was challenged on every probe and every query that
phase 19's live run sent, and the next run spent a request and a chain pass to
learn exactly the same thing. Nothing in the run remembered it. A chain with a
memory is still three providers tried once each; it just tries the one that
answered last time first.

**Deprioritised, never skipped.** A provider that challenged within the
cooldown is moved behind every provider that did not: it is still in the chain,
still tried when the healthy ones fail, and a run with one healthy provider and
two cooling still searches. Skipping a provider on remembered evidence would
turn a stale file into a dead end, and the cooldown is short on purpose.

**A success clears it.** The rule is ``last_challenge_at > last_success_at``
and inside the cooldown, so one answered query makes a provider healthy again
on the next run: recovery never waits for a human or for the timer. The timer
only covers the case where the cooling provider was never reached (a healthy
earlier provider served), which is also why the record has to expire.

**The file is a cache of facts about other people's servers.** It is written
atomically (a temporary file in the same directory, then ``os.replace``) and a
missing, unreadable or corrupt file loads as "no memory", never as an
exception: remembering is an optimisation, and a search that failed because it
could not read its own notes would be a worse bug than the one this fixes. A
failed write is dropped for the same reason.

Two runs may write it at once. The last writer wins, which is bounded and
harmless: both wrote real observations, and the next run re-learns from one of
them. The file holds no query text, no page content and no credentials — only
the provider name, when it refused, when it last answered, and how many
refusals it has in a row.
"""

from __future__ import annotations

import os
import tempfile
import time
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Final, Literal, Protocol, TypeVar

from pydantic import BaseModel, ConfigDict, Field

from mas.contracts import age_words

HEALTH_FILE: Final = "provider_health.json"
"""The file's name inside the state directory."""

DEFAULT_COOLDOWN_S: Final = 600.0
"""Ten minutes: long enough to skip a sticky challenge, short enough to forget."""

HEALTH_VERSION: Final = 1

_SECONDS_PER_MINUTE: Final = 60

AttemptState = Literal["ok", "no_results", "challenged", "empty", "http_error", "error"]


class ProviderHealth(BaseModel):
    """What one provider has done lately, from this machine's point of view.

    ``last_challenge_at`` and ``last_success_at`` are epoch seconds, so they
    survive a restart and compare across runs without a clock conversion.
    ``consecutive_challenges`` is the streak a person reads ("3 in a row"); it
    is reset by a success and never by time, because a provider that keeps
    refusing after the cooldown is still refusing.
    """

    model_config = ConfigDict(extra="ignore")

    provider: str
    last_challenge_at: float = 0.0
    consecutive_challenges: int = Field(default=0, ge=0)
    last_success_at: float = 0.0
    last_state: str = ""


class HealthFile(BaseModel):
    """The file's payload: a version, and one record per provider."""

    model_config = ConfigDict(extra="ignore")

    version: int = HEALTH_VERSION
    providers: dict[str, ProviderHealth] = Field(default_factory=dict)


class ProviderDeferral(BaseModel):
    """Why one provider was tried last in a chain pass, in a person's words.

    It is the answer to "was the chain ordering arbitrary?": the provider, the
    cooldown it is inside, how long ago it challenged and how many times in a
    row. It travels on the outcome, the run state and the trace so the same
    sentence appears wherever a person looks.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    provider: str
    reason: str
    last_challenge_age_s: int = Field(default=0, ge=0)
    consecutive_challenges: int = Field(default=0, ge=0)


class _Named(Protocol):
    """Anything the chain orders: a provider is its name plus its functions."""

    @property
    def name(self) -> str: ...


class _Attempted(Protocol):
    """The part of an attempt the health memory reads."""

    @property
    def provider(self) -> str: ...

    @property
    def state(self) -> str: ...


P = TypeVar("P", bound=_Named)


class ProviderHealthStore:
    """The chain's memory of which providers are refusing this machine.

    One instance per run is enough: the file is re-read before every chain
    pass's ordering and again before every write, so a run's own successes are
    visible to its later queries and another run's write is never clobbered by
    a value read at process start.
    """

    def __init__(
        self,
        path: Path,
        *,
        cooldown_s: float = DEFAULT_COOLDOWN_S,
        clock: Callable[[], float] = time.time,
    ) -> None:
        if cooldown_s <= 0:
            raise ValueError(f"cooldown_s must be positive, got {cooldown_s!r}")
        self.path = Path(path)
        self.cooldown_s = cooldown_s
        self._clock = clock

    def load(self) -> dict[str, ProviderHealth]:
        """The remembered providers, or ``{}`` for no memory at all.

        A missing file is the first run. An unreadable or corrupt one is a file
        that cannot be trusted, and the honest reading of that is "nothing is
        known", not a crash and not a guess.
        """
        try:
            raw = self.path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            return {}
        try:
            payload = HealthFile.model_validate_json(raw)
        except ValueError:
            return {}
        return dict(payload.providers)

    def order(self, chain: Sequence[P]) -> tuple[list[P], tuple[ProviderDeferral, ...]]:
        """The chain with cooling providers last, and the reason for each move.

        The partition is stable: providers keep their chain order inside each
        group, so the normal case is the phase-18 order unchanged and a cooling
        provider only ever moves behind one that did not challenge.
        """
        health = self.load()
        now = self._clock()
        healthy: list[P] = []
        cooling: list[P] = []
        deferrals: list[ProviderDeferral] = []
        for provider in chain:
            record = health.get(provider.name)
            if record is None or not self._cooling(record, now):
                healthy.append(provider)
                continue
            cooling.append(provider)
            age_s = max(0, int(now - record.last_challenge_at))
            deferrals.append(
                ProviderDeferral(
                    provider=provider.name,
                    reason=self._reason(record, age_s),
                    last_challenge_age_s=age_s,
                    consecutive_challenges=record.consecutive_challenges,
                )
            )
        return [*healthy, *cooling], tuple(deferrals)

    def record(self, attempts: Sequence[_Attempted]) -> None:
        """Fold one chain pass's attempts into the file.

        Only challenges demote a provider: an HTTP error or a timeout is this
        machine's network or that minute's load, not the engine's opinion of
        the query, and demoting on it would hide a working provider behind ten
        minutes of nothing. A challenge is the engine saying it will not answer
        this address right now, which is exactly what the cooldown is for.
        """
        if not attempts:
            return
        health = self.load()
        now = self._clock()
        changed = False
        for attempt in attempts:
            existing = health.get(attempt.provider)
            record = existing or ProviderHealth(provider=attempt.provider)
            record.last_state = attempt.state
            if attempt.state == "challenged":
                record.last_challenge_at = now
                record.consecutive_challenges += 1
            elif attempt.state in {"ok", "no_results"}:
                record.last_success_at = now
                record.consecutive_challenges = 0
            else:
                continue
            health[attempt.provider] = record
            changed = True
        if changed:
            self.save(health)

    def save(self, health: dict[str, ProviderHealth]) -> None:
        """Write the memory atomically, or drop it.

        A temp file in the destination's own directory, flushed to disk, then
        ``os.replace``: a reader sees the old file or the new one, never half a
        line. A failure here (a read-only directory, a full disk) loses the
        memory for the next run and never fails this one.
        """
        text = HealthFile(providers=health).model_dump_json(indent=1)
        temporary: str | None = None
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            handle, temporary = tempfile.mkstemp(
                prefix=f"{self.path.name}.", suffix=".tmp", dir=self.path.parent
            )
            with os.fdopen(handle, "w", encoding="utf-8") as stream:
                stream.write(text)
                stream.flush()
                os.fsync(stream.fileno())
            Path(temporary).replace(self.path)
            temporary = None
        except OSError:
            return
        finally:
            if temporary is not None:
                try:
                    Path(temporary).unlink(missing_ok=True)
                except OSError:  # pragma: no cover - the temp dir vanished
                    pass

    def _cooling(self, record: ProviderHealth, now: float) -> bool:
        """True when the provider challenged more recently than it answered."""
        if record.last_challenge_at <= record.last_success_at:
            return False
        return 0 <= now - record.last_challenge_at < self.cooldown_s

    def _reason(self, record: ProviderHealth, age_s: int) -> str:
        streak = (
            f", {record.consecutive_challenges} in a row"
            if record.consecutive_challenges > 1
            else ""
        )
        return (
            f"challenged {_when(age_s)}{streak}; cooling for "
            f"{_cooldown_words(self.cooldown_s)}, so it was tried last"
        )


def _when(age_s: int) -> str:
    """When the challenge happened, in the words a person reads."""
    return "just now" if age_s <= 0 else age_words(age_s)


def _cooldown_words(seconds: float) -> str:
    if seconds < _SECONDS_PER_MINUTE:
        return f"{int(seconds)} s"
    minutes = int(seconds // 60)
    return f"{minutes} min"


__all__ = [
    "DEFAULT_COOLDOWN_S",
    "HEALTH_FILE",
    "HEALTH_VERSION",
    "HealthFile",
    "ProviderDeferral",
    "ProviderHealth",
    "ProviderHealthStore",
]
