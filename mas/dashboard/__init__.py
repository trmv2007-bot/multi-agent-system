"""The phase-5 dashboard: one page, plain ES modules, no build step.

The Python side of this package is only the location of the assets -
:mod:`mas.api.app` serves ``static/`` and returns ``index.html`` at ``/``. The
page reads nothing but the API in ``docs/CONTRACTS.md`` §15, so there is no
dashboard-specific configuration and no secret in this tree.

``static/`` ships as package data (``pyproject.toml``); the modules import each
other by relative path, and ``markdown.js`` is the v1 renderer copied unchanged,
so a pip-installed copy behaves exactly like a checkout.
"""

from pathlib import Path

STATIC_DIR = Path(__file__).resolve().parent / "static"
"""Where the page and its assets live on disk."""

__all__ = ["STATIC_DIR"]
