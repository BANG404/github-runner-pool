"""Placement primitives shared by the controller and deployment adapters."""

import math
from collections.abc import Callable, Iterable, Mapping, MutableMapping, Set
from dataclasses import dataclass


@dataclass(frozen=True)
class Placement:
    idle_runner: str | None
    host: str | None
    blocked: dict[str, str]


def place_job(
    required: Set[str],
    idle_slots: MutableMapping[str, Set[str]],
    choices: Iterable[str],
    check_capacity: Callable[[str], str | None],
) -> Placement:
    """Consume a matching idle slot or select the first admissible host."""
    idle_runner = next((name for name, labels in idle_slots.items() if required <= labels), None)
    if idle_runner is not None:
        del idle_slots[idle_runner]
        return Placement(idle_runner, None, {})

    blocked = {}
    for host in choices:
        reason = check_capacity(host)
        if reason is None:
            return Placement(None, host, blocked)
        blocked[host] = reason
    return Placement(None, None, blocked)


def resources_blocked(
    *,
    reserved_memory_mib: int,
    memory_budget_mib: int,
    available_mib: int | float,
    required_available_mib: int,
    pressure: Mapping[str, float],
    pressure_limits: Mapping[str, float],
    disk_free_mib: int | float,
    required_disk_mib: int,
) -> str | None:
    """Return the first failed resource gate using deployment-normalized measurements."""
    if reserved_memory_mib > memory_budget_mib:
        return "runner memory budget"
    if available_mib < required_available_mib:
        return "available memory"
    for key, limit in pressure_limits.items():
        observed = pressure.get(key)
        if observed is None or not math.isfinite(observed) or not 0 <= observed <= limit:
            return "host pressure"
    if disk_free_mib < required_disk_mib:
        return "disk budget"
    return None
