"""Tier 2 entry point: run the integration suite against Home Assistant 2026.12+.

Why this file exists
--------------------
``pytest-homeassistant-custom-component`` is the only packaged harness for
custom-integration tests, and its newest release (0.13.375) targets Home
Assistant 2026.10.4. Two changes since then stop it loading on 2026.12:

1. Home Assistant now aliases ``httpx`` to ``httpx2`` at import time and
   refuses if ``httpx`` is already imported. The harness imports ``respx``
   (and therefore ``httpx``) before it imports Home Assistant, so Home
   Assistant must be imported first - which only a launcher can guarantee,
   because pytest loads entry-point plugins before any conftest or ``-p``.
2. A few private test helpers moved module. They are re-exported at their old
   location below, and nothing else is changed.

Each bridge is checked rather than assumed: if Home Assistant already exposes
the name where the harness expects it, nothing is touched. When the harness
catches up with 2026.12 this file reduces to ``pytest.main()`` and can go.

Usage (from the repository root)::

    python tests/integration/run_tier2.py [pytest args...]
"""

from __future__ import annotations

import importlib
import os
import sys
from pathlib import Path

import homeassistant  # noqa: F401  # must precede respx/httpx - see (1)

# (module the harness imports from, name, module that now holds it)
_MOVED: tuple[tuple[str, str, str], ...] = (
    (
        "homeassistant.components.logger",
        "_clear_logger_overwrites",
        "homeassistant.components.logger.helpers",
    ),
)


def _bridge_moved_helpers() -> None:
    for old_module, name, new_module in _MOVED:
        old = importlib.import_module(old_module)
        if hasattr(old, name):
            continue
        setattr(old, name, getattr(importlib.import_module(new_module), name))


def main() -> int:
    import pytest

    _bridge_moved_helpers()
    here = Path(__file__).resolve().parent
    # `custom_components` is imported from the repository root, as Home
    # Assistant itself would load it from the config directory.
    sys.path.insert(0, str(here.parents[1]))
    # pytest only honours `testpaths` when started from the rootdir.
    os.chdir(here)
    # pytest.ini's `testpaths` scopes a bare run to this directory; explicit
    # paths on the command line override it as usual.
    return pytest.main(
        ["-c", str(here / "pytest.ini"), "--rootdir", str(here), *sys.argv[1:]]
    )


if __name__ == "__main__":
    sys.exit(main())
