"""Session-wide setup shared by this repository's tests.

``tests/module/test_examples.py`` runs each example script in a *subprocess* whose
working directory is a fresh temporary one, so an example that writes files
cannot pollute the checkout. That interacts badly with one thing: Python
resolves a **relative** ``PYTHONPATH`` entry against each process's own working
directory, not against the directory pytest was started in.

It matters whenever a repository is tested straight from a source checkout
rather than from an install — the sibling httk repositories are developed that
way, with invocations such as ``PYTHONPATH=src:../httk-store/src pytest``. Left
alone, those relative entries would resolve against the temporary directory in
the child process and point at nothing, so every example would fail to import
its own package: a false failure that says nothing about the example.

Absolutizing the inherited entries once, up front, makes them mean what the
caller meant — in this process and in every subprocess it spawns. It is a no-op
when ``PYTHONPATH`` is unset (the installed case, including CI) or when its
entries are already absolute.
"""

import os
from pathlib import Path

#: The ``tests/`` directory and the repository root, for tests that read repository files.
TESTS_DIR = Path(__file__).resolve().parent
REPO_ROOT = TESTS_DIR.parent

_PYTHONPATH = os.environ.get("PYTHONPATH")
if _PYTHONPATH:
    os.environ["PYTHONPATH"] = os.pathsep.join(
        os.path.abspath(entry) if entry else entry for entry in _PYTHONPATH.split(os.pathsep)
    )


def time_limit(seconds: float, ceiling: float | None = None) -> float:
    """Return the wall-clock limit for work expected to take well under *seconds*.

    Local runs keep the limit as written, so a slowdown shows first where it is cheapest to
    investigate. Remote CI (``CI`` set, as GitHub Actions does) shares a few CPUs between many
    test workers, so it multiplies the limit by 10; ``HTTK_TEST_TIME_SCALE`` overrides the factor.
    *ceiling* caps the scaled limit below the slow path the test rules out when that path is a
    fixed time, such as a timeout in the code, so a scaled limit never accepts it.
    """
    raw = os.environ.get("HTTK_TEST_TIME_SCALE", "").strip()
    if raw:
        scale = float(raw)
        if not 0 < scale < float("inf"):
            raise ValueError(f"HTTK_TEST_TIME_SCALE must be a positive number, not {raw!r}")
    else:
        scale = 1.0 if os.environ.get("CI", "").strip().lower() in ("", "0", "false") else 10.0
    scaled = seconds * scale
    return scaled if ceiling is None else min(scaled, ceiling)
