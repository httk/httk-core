"""Tests for the scheduling-algorithm registry tier."""

import sys
from collections import OrderedDict
from pathlib import Path

import pytest

import httk.registry
from httk.core._discover import discover_and_register
from httk.core.register import (
    SchedulingAlgorithmSupport,
    known_scheduling_algorithms,
    register_scheduling_algorithm,
    scheduling,
    scheduling_algorithm,
)


@pytest.fixture(autouse=True)
def _isolated(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(scheduling, "_algorithms", {})


def test_register_and_lookup() -> None:
    register_scheduling_algorithm("backfill", factory="pkg.sched:Backfill", options=("window", "depth", "window"))
    register_scheduling_algorithm("plain", factory="pkg:make")
    assert known_scheduling_algorithms() == ("backfill", "plain")
    assert scheduling_algorithm("backfill") == SchedulingAlgorithmSupport(
        "backfill", "pkg.sched:Backfill", ("depth", "window")
    )
    assert scheduling_algorithm("plain").options == ()


def test_idempotent_and_conflicting() -> None:
    register_scheduling_algorithm("a", factory="pkg:x", options=["o"])
    register_scheduling_algorithm("a", factory="pkg:x", options=("o",))
    with pytest.raises(ValueError, match="different values"):
        register_scheduling_algorithm("a", factory="pkg:y", options=("o",))


@pytest.mark.parametrize(
    "kwargs",
    [
        {"name": "Greedy", "factory": "pkg:x"},
        {"name": "1a", "factory": "pkg:x"},
        {"name": "a-b", "factory": "pkg:x"},
        {"name": "a", "factory": "pkg"},
        {"name": "a", "factory": "pkg:"},
        {"name": "a", "factory": ":x"},
        {"name": "a", "factory": "pkg:a.b"},
        {"name": "a", "factory": "pkg..m:x"},
        {"name": "a", "factory": 3},
        {"name": "a", "factory": "pkg:x", "options": "window"},
        {"name": "a", "factory": "pkg:x", "options": ("a.b",)},
        {"name": "a", "factory": "pkg:x", "options": ("Up",)},
        {"name": "a", "factory": "pkg:x", "options": (1,)},
    ],
)
def test_registration_validation(kwargs: dict) -> None:
    with pytest.raises(ValueError):
        register_scheduling_algorithm(**kwargs)
    assert known_scheduling_algorithms() == ()


def test_unknown_name_lists_known() -> None:
    register_scheduling_algorithm("a", factory="pkg:x")
    with pytest.raises(KeyError, match="no scheduling algorithm registered.*known: a"):
        scheduling_algorithm("missing")


def test_resolve() -> None:
    register_scheduling_algorithm("od", factory="collections:OrderedDict")
    assert scheduling_algorithm("od").resolve() is OrderedDict
    register_scheduling_algorithm("bad", factory="collections:NoSuchThing")
    with pytest.raises(AttributeError):
        scheduling_algorithm("bad").resolve()
    register_scheduling_algorithm("missing", factory="no_such_module_xyz:x")
    with pytest.raises(ImportError):
        scheduling_algorithm("missing").resolve()


def test_discovery_walks_scheduling_tier(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    package = tmp_path / "scheduling" / "test_discovery_sched"
    package.mkdir(parents=True)
    package.joinpath("__init__.py").write_text(
        "from httk.core.register import register_scheduling_algorithm\n"
        "register_scheduling_algorithm('discovered', factory='not_imported.mod:Cls', options=('window',))\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(httk.registry, "__path__", [str(tmp_path), *httk.registry.__path__])
    try:
        discover_and_register()
        assert scheduling_algorithm("discovered").options == ("window",)
        assert "not_imported" not in sys.modules
    finally:
        sys.modules.pop("httk.registry.scheduling.test_discovery_sched", None)
        sys.modules.pop("httk.registry.scheduling", None)
