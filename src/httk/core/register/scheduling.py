"""Scheduling-algorithm registry."""

#
#    The high-throughput toolkit (httk)
#    Copyright (C) 2012-2024 the httk AUTHORS
#
#    This program is free software: you can redistribute it and/or modify
#    it under the terms of the GNU Affero General Public License as
#    published by the Free Software Foundation; either version 3 of the
#    License, or (at your option) any later version.
#
#    This program is distributed in the hope that it will be useful,
#    but WITHOUT ANY WARRANTY; without even the implied warranty of
#    MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
#    GNU Affero General Public License for more details.
#
#    You should have received a copy of the GNU Affero General Public License
#    along with this program.  If not, see <http://www.gnu.org/licenses/>.
import re
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import Any

from httk.core._plugins import resolve_callable

__all__ = [
    "SchedulingAlgorithmSupport",
    "known_scheduling_algorithms",
    "register_scheduling_algorithm",
    "scheduling_algorithm",
]


@dataclass(frozen=True)
class SchedulingAlgorithmSupport:
    """Store registration metadata for one scheduling algorithm.

    :param name: The algorithm name that a manager selects (``manager.scheduling = <name>``).
    :param factory: The ``"module.path:attribute"`` reference to a class or callable
        that httk-workflow calls with the algorithm's options.
    :param options: The bare option names the algorithm recognizes, sorted; httk-workflow maps
        them to the settings ``manager.scheduling.<name>.<option>``.
    """

    name: str
    factory: str
    options: tuple[str, ...] = ()

    def resolve(self) -> Callable[..., Any]:
        """Import and return the factory.

        :return: The factory, a class or callable taking the options mapping.
        :raises ImportError: If the factory module cannot be imported.
        :raises AttributeError: If the factory module has no such attribute.
        :raises TypeError: If the attribute is not callable.
        """

        return resolve_callable(self.factory)


_NAME = re.compile(r"[a-z][a-z0-9_]*")
_FACTORY = re.compile(r"[A-Za-z_][A-Za-z0-9_]*(?:\.[A-Za-z_][A-Za-z0-9_]*)*:[A-Za-z_][A-Za-z0-9_]*")
_algorithms: dict[str, SchedulingAlgorithmSupport] = {}


def register_scheduling_algorithm(name: str, *, factory: str, options: Sequence[str] = ()) -> None:
    """Register a scheduling algorithm.

    Registration stores strings only; nothing is imported until
    :meth:`SchedulingAlgorithmSupport.resolve` is called. Re-registering a name
    with identical values is a no-op.

    :param name: The algorithm name, matching ``[a-z][a-z0-9_]*``.
    :param factory: The ``"module.path:attribute"`` factory reference.
    :param options: Bare option names, each matching ``[a-z][a-z0-9_]*``; stored sorted and deduplicated.
    :raises ValueError: If a value is invalid or ``name`` is registered with different values.
    """

    if not isinstance(name, str) or _NAME.fullmatch(name) is None:
        raise ValueError(f"invalid scheduling algorithm name: {name!r}")
    if not isinstance(factory, str) or _FACTORY.fullmatch(factory) is None:
        raise ValueError(f"scheduling factory must be a 'module.path:attribute' reference: {factory!r}")
    if isinstance(options, str | bytes) or not isinstance(options, Sequence):
        raise ValueError(f"scheduling options must be a sequence of option names: {options!r}")
    for option in options:
        if not isinstance(option, str) or _NAME.fullmatch(option) is None:
            raise ValueError(f"scheduling algorithm {name!r} option must match [a-z][a-z0-9_]*: {option!r}")
    support = SchedulingAlgorithmSupport(name=name, factory=factory, options=tuple(sorted(set(options))))
    existing = _algorithms.setdefault(name, support)
    if existing != support:
        raise ValueError(f"scheduling algorithm is already registered with different values: {name!r}")


def scheduling_algorithm(name: str) -> SchedulingAlgorithmSupport:
    """Return scheduling-algorithm metadata without importing its implementation.

    :param name: The algorithm name to look up.
    :return: The registered metadata.
    :raises KeyError: If ``name`` is not registered.
    """

    try:
        return _algorithms[name]
    except KeyError:
        known = ", ".join(known_scheduling_algorithms()) or "(none)"
        raise KeyError(f"no scheduling algorithm registered for {name!r}; known: {known}") from None


def known_scheduling_algorithms() -> tuple[str, ...]:
    """Return registered scheduling-algorithm names without resolving anything.

    :return: Registered names in sorted order.
    """

    return tuple(sorted(_algorithms))
