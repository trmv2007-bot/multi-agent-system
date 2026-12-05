"""The fastapi ceiling has a canary: a plain request must answer 200.

FastAPI 0.142.0 introduced ``fastapi/telemetry/``, whose ASGI middleware calls
its logger shim as ``get_logger(name, level, format)`` and raises
``TypeError: get_logger() takes 1 positional argument but 3 positional arguments
(and 1 keyword-only argument) were given`` on every request in the CI runner.
The v1 server tests are what caught it, which meant five unrelated failures and a
root cause two layers down in a dependency.

``pyproject.toml`` holds ``fastapi<0.142`` for that reason. This test is the
guard: it runs the smallest possible app through the real client, so lifting the
ceiling fails here — with our name on it — instead of in the legacy suite.
"""

from __future__ import annotations

import fastapi
from fastapi import FastAPI
from fastapi.testclient import TestClient


def test_a_minimal_fastapi_app_still_answers_a_plain_request() -> None:
    app = FastAPI()

    @app.get("/health")
    def health() -> dict[str, str]:
        return {"status": "healthy"}

    response = TestClient(app).get("/health")

    assert response.status_code == 200
    assert response.json() == {"status": "healthy"}


def test_the_installed_fastapi_stays_below_the_broken_telemetry_release() -> None:
    major_minor = tuple(int(part) for part in fastapi.__version__.split(".")[:2])
    assert major_minor < (0, 142), (
        f"fastapi {fastapi.__version__} is installed; 0.142.0 added a telemetry "
        "middleware that breaks every request, so keep pyproject's ceiling and "
        "this assertion in step"
    )
