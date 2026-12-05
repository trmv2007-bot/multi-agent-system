"""Replay a recorded run instead of calling a model again.

A replay is only honest if it consumes *what actually happened*. So the
supervisor writes every response text to ``<trace_dir>/objects/<sha256>.txt`` and
puts three things on ``model.response``: the role, the attempt and the SHA-256 of
the prompt. :class:`RecordedProvider` looks up the answer to the exact
``(role, attempt, prompt)`` it is asked for:

* an exact match is normal;
* a match on ``(role, prompt)`` with a different attempt is the answer a retried
  call eventually got — replaying the retry storm is not the point;
* no match raises :class:`ReplayExhausted`. It is a typed error, not a re-roll:
  a trace that recorded fewer answers than the replay asks for cannot prove
  anything, and silently calling a real model would make the comparison
  meaningless.

Two calls with the same prompt and role are two recorded answers in trace order,
consumed in that order — a deterministic model should not make them differ, and
the runtime's own evals keep validation serial so the order is the trace's.
"""

from __future__ import annotations

from collections import deque
from collections.abc import Iterable
from pathlib import Path

from pydantic import BaseModel, ConfigDict, Field

from mas import blobs
from mas.contracts import ModelResponseEvent
from mas.providers.types import Completion, Messages, ResponseSchema
from mas.trace import TraceStore


class RecordedResponse(BaseModel):
    """One answer the trace recorded, with the call it belongs to."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    role: str = ""
    attempt: int = Field(default=1, ge=1)
    prompt_sha256: str = ""
    text: str
    model: str = ""
    provider: str = "gateway"
    prompt_tokens: int = 0
    completion_tokens: int = 0
    finish_reason: str = "stop"


class ReplayExhausted(Exception):
    """The replay asked for a call the recording does not contain."""

    def __init__(
        self,
        role: str | None,
        attempt: int | None,
        prompt_sha256: str,
        *,
        recorded: int,
        remaining: int,
    ) -> None:
        super().__init__(
            f"the replay asked for role {role!r} attempt {attempt} with prompt "
            f"{prompt_sha256[:12]}..., but the trace recorded no unused answer for it "
            f"({recorded} recorded, {remaining} unused)"
        )
        self.role = role
        self.attempt = attempt
        self.prompt_sha256 = prompt_sha256
        self.recorded = recorded
        self.remaining = remaining


def recorded_from_trace(trace: TraceStore, run_id: str) -> list[RecordedResponse]:
    """Every replayable response of a run, in trace order.

    A response without ``text_sha256`` (an older trace, or a blob that could not
    be written) is skipped: its text is gone, and a replay cannot invent it. The
    caller ends up with a shorter recording and a ``ReplayExhausted`` if the
    replay needs one of those calls.
    """
    base = Path(getattr(trace, "base", "."))
    responses: list[RecordedResponse] = []
    for event in trace.read(run_id):
        if not isinstance(event, ModelResponseEvent):
            continue
        payload = event.payload
        if not payload.text_sha256:
            continue
        try:
            text = blobs.read(base, payload.text_sha256)
        except blobs.BlobError:
            continue
        responses.append(
            RecordedResponse(
                role=payload.role,
                attempt=payload.attempt,
                prompt_sha256=payload.prompt_sha256 or "",
                text=text,
                model=payload.model,
                provider=payload.provider,
                prompt_tokens=payload.prompt_tokens,
                completion_tokens=payload.completion_tokens,
            )
        )
    return responses


class RecordedProvider:
    """A provider that answers from a recording, never from a model."""

    name = "recorded"

    def __init__(self, responses: Iterable[RecordedResponse]) -> None:
        self._responses: list[RecordedResponse] = list(responses)
        self._queues: dict[tuple[str, int, str], deque[RecordedResponse]] = {}
        for response in self._responses:
            key = (response.role, response.attempt, response.prompt_sha256)
            self._queues.setdefault(key, deque()).append(response)
        self.calls: list[tuple[str | None, int | None, str]] = []

    @property
    def total(self) -> int:
        return len(self._responses)

    @property
    def remaining(self) -> int:
        return sum(len(queue) for queue in self._queues.values())

    def complete(  # noqa: PLR0913 - mirrors the Provider protocol
        self,
        messages: Messages,
        *,
        model: str,
        response_schema: ResponseSchema | None = None,
        max_tokens: int | None = None,
        temperature: float | None = None,
        timeout_s: float | None = None,
        role: str | None = None,
        attempt: int | None = None,
    ) -> Completion:
        digest = blobs.messages_digest(messages)
        self.calls.append((role, attempt, digest))
        response = self._take(role or "", attempt or 1, digest)
        if response is None:
            response = self._take_any_attempt(role or "", digest)
        if response is None:
            raise ReplayExhausted(
                role,
                attempt,
                digest,
                recorded=len(self._responses),
                remaining=self.remaining,
            )
        return Completion(
            text=response.text,
            model=response.model or model,
            prompt_tokens=response.prompt_tokens,
            completion_tokens=response.completion_tokens,
            finish_reason=response.finish_reason,
        )

    def _take(self, role: str, attempt: int, digest: str) -> RecordedResponse | None:
        queue = self._queues.get((role, attempt, digest))
        if queue:
            return queue.popleft()
        return None

    def _take_any_attempt(self, role: str, digest: str) -> RecordedResponse | None:
        for (key_role, _attempt, key_digest), queue in self._queues.items():
            if key_role == role and key_digest == digest and queue:
                return queue.popleft()
        return None


__all__ = [
    "RecordedProvider",
    "RecordedResponse",
    "ReplayExhausted",
    "recorded_from_trace",
]
