"""The API's typed failures, and the one JSON body shape every error uses.

FastAPI's default error bodies are a mix: a validation failure is
``{"detail": [...]}``, an ``HTTPException`` is ``{"detail": "..."}``, and an
unhandled exception is a stack trace in the server log and a bare 500 to the
client. A dashboard cannot render three shapes, and a stack trace on a personal
PC's HTTP surface leaks paths and library versions.

So every failure here is an :class:`ApiError` with a stable ``kind``, and the app
renders exactly one shape::

    {"error": {"kind": "not_found", "message": "no run ...", "fields": [...]}}

``fields`` appears only for a validation failure. ``kind`` is the value a client
branches on; ``message`` is for a person and may change wording between releases.
"""

from __future__ import annotations

from typing import Any


class ApiError(Exception):
    """A failure the API can describe to a client without leaking internals."""

    status_code: int = 400
    kind: str = "invalid_request"

    def __init__(
        self,
        message: str,
        *,
        kind: str | None = None,
        status_code: int | None = None,
        fields: list[dict[str, Any]] | None = None,
        headers: dict[str, str] | None = None,
    ) -> None:
        super().__init__(message)
        self.message = message
        if kind is not None:
            self.kind = kind
        if status_code is not None:
            self.status_code = status_code
        self.fields = fields
        self.headers = headers


class UnknownRunError(ApiError):
    status_code = 404
    kind = "not_found"

    def __init__(self, run_id: str) -> None:
        super().__init__(f"no run {run_id!r} in this API's state store")


class UnknownClaimError(ApiError):
    status_code = 404
    kind = "not_found"

    def __init__(self, claim_id: str) -> None:
        super().__init__(f"no claim {claim_id!r} in this run's ledger")


class UnknownSourceError(ApiError):
    status_code = 404
    kind = "not_found"

    def __init__(self, source_id: str) -> None:
        super().__init__(f"no source {source_id!r} in this run's state")


class SourceNotCapturedError(ApiError):
    """The run knows the source id, but that capture failed and has no snapshot."""

    status_code = 404
    kind = "source_not_captured"

    def __init__(self, source_id: str, error: str | None) -> None:
        detail = f": {error}" if error else ""
        super().__init__(f"source {source_id!r} was never captured{detail}")


class SnapshotMissingError(ApiError):
    status_code = 404
    kind = "snapshot_missing"

    def __init__(self, sha256: str) -> None:
        super().__init__(f"the snapshot object {sha256!r} is not on disk")


class SnapshotDamagedError(ApiError):
    """The object exists but no longer hashes to its address.

    A 500, deliberately: this is disk damage or a hand-edited ledger, not a bad
    request, and the client must not treat a wrong quote as evidence.
    """

    status_code = 500
    kind = "snapshot_corrupt"

    def __init__(self, sha256: str, detail: str) -> None:
        super().__init__(f"snapshot object {sha256!r} is corrupt: {detail}")


class RunFinishedError(ApiError):
    """The run is already terminal, so cancelling it would rewrite history."""

    status_code = 409
    kind = "conflict"

    def __init__(self, run_id: str, status: str) -> None:
        super().__init__(f"run {run_id!r} is already {status}; there is nothing to cancel")


class RunActiveError(ApiError):
    """A challenge during a live run would race the run's own ledger writer."""

    status_code = 409
    kind = "run_active"

    def __init__(self, run_id: str, status: str) -> None:
        super().__init__(
            f"run {run_id!r} is {status}; a claim can be challenged once the run is "
            "terminal, so the challenge does not race the run's own ledger writer"
        )


class QueueFullError(ApiError):
    status_code = 429
    kind = "queue_full"

    def __init__(self, depth: int, maximum: int) -> None:
        super().__init__(
            f"the run queue already holds {depth} waiting run(s), the maximum is {maximum}; "
            "wait for one to start or cancel a queued run",
            headers={"Retry-After": "5"},
        )


class ManagerClosedError(ApiError):
    status_code = 503
    kind = "unavailable"

    def __init__(self) -> None:
        super().__init__("the run manager is not running")


class BuildWorkspaceMissingError(ApiError):
    """The run has no build workspace: it is not a build, or it wrote nothing."""

    status_code = 404
    kind = "not_found"

    def __init__(self, run_id: str) -> None:
        super().__init__(f"no build workspace for run {run_id!r}")


class BuildFileNotFoundError(ApiError):
    status_code = 404
    kind = "not_found"

    def __init__(self, path: str) -> None:
        super().__init__(f"no file {path!r} in this build's workspace")


class BuildPathRefusedError(ApiError):
    """A path that would escape the run's workspace, refused before a read."""

    status_code = 400
    kind = "invalid_path"

    def __init__(self, path: str) -> None:
        super().__init__(f"path {path!r} is not a relative path inside the build workspace")


class BuildFileTooLargeError(ApiError):
    status_code = 413
    kind = "file_too_large"

    def __init__(self, path: str, size: int, maximum: int) -> None:
        super().__init__(f"{path!r} is {size} bytes; this endpoint serves at most {maximum}")


class BuildFileNotTextError(ApiError):
    """Only UTF-8 text is served; a binary fragment is not a page a person can read."""

    status_code = 415
    kind = "unsupported_media_type"

    def __init__(self, path: str) -> None:
        super().__init__(f"{path!r} is not valid UTF-8 text")


class ChallengeUnavailableError(ApiError):
    """No validator could be built for the challenge (e.g. no model configured)."""

    status_code = 503
    kind = "challenge_unavailable"


def error_body(
    kind: str,
    message: str,
    *,
    fields: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """The one JSON shape every error response uses."""
    detail: dict[str, Any] = {"kind": kind, "message": message}
    if fields is not None:
        detail["fields"] = fields
    return {"error": detail}


__all__ = [
    "ApiError",
    "BuildFileNotFoundError",
    "BuildFileNotTextError",
    "BuildFileTooLargeError",
    "BuildPathRefusedError",
    "BuildWorkspaceMissingError",
    "ChallengeUnavailableError",
    "ManagerClosedError",
    "QueueFullError",
    "RunActiveError",
    "RunFinishedError",
    "SnapshotDamagedError",
    "SnapshotMissingError",
    "SourceNotCapturedError",
    "UnknownClaimError",
    "UnknownRunError",
    "UnknownSourceError",
    "error_body",
]


class UnknownCaptureError(ApiError):
    """No capture with that name was recorded for this run."""

    status_code = 404
    kind = "not_found"

    def __init__(self, run_id: str, name: str) -> None:
        super().__init__(f"run {run_id!r} has no capture named {name!r}")


class ComputerNotAllowedError(ApiError):
    """A computer run was requested without the explicit permission."""

    status_code = 403
    kind = "computer_not_allowed"

    def __init__(self) -> None:
        super().__init__(
            "computer use is off for this API request: send "
            '{"mode": "computer", "task": ..., "allow_computer": true} explicitly'
        )
