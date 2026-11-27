"""Read controller settings from TOML."""

import math
import re
import tomllib
from dataclasses import dataclass
from pathlib import Path

SLUG = re.compile(r"[a-z][a-z0-9-]{0,39}")
LABEL = re.compile(r"[a-z0-9][a-z0-9_.-]{0,62}")
STANDARD = {"self-hosted", "linux"}


def strings(value, key, *, empty=False):
    if (
        not isinstance(value, list)
        or (not value and not empty)
        or any(not isinstance(item, str) or not item or "\0" in item for item in value)
    ):
        raise ValueError(f"{key} must be a list of nonempty strings")
    return tuple(value)


def integer(value, key, minimum=1):
    if type(value) is not int or value < minimum:
        raise ValueError(f"{key} must be an integer >= {minimum}")
    return value


def check_keys(table, allowed, key):
    if not isinstance(table, dict):
        raise ValueError(f"{key} must be a table")
    if extra := table.keys() - set(allowed.split()):
        raise ValueError(f"Unknown {key} keys: {', '.join(sorted(extra))}")


@dataclass(frozen=True)
class Profile:
    label: str
    memory_mib: int
    disk_mib: int
    hosts: tuple


@dataclass(frozen=True)
class Host:
    command: tuple
    memory_budget_mib: int
    memory_floor_mib: int
    disk_floor_mib: int
    max_runners: int | None
    drain: bool
    labels: frozenset


@dataclass(frozen=True)
class Config:
    repository: str
    state_dir: Path
    runner_group_id: int
    runner_prefix: str
    poll_seconds: int
    idle_seconds: int
    allowed_workflows: frozenset
    allowed_branches: frozenset
    profiles: dict
    hosts: dict
    pressure: dict


def parse(data):
    check_keys(
        data,
        "repository state_dir runner_group_id runner_prefix poll_seconds idle_seconds "
        "allowed_workflows allowed_branches profiles hosts pressure",
        "controller",
    )
    repository = data.get("repository", "")
    if not isinstance(repository, str) or not re.fullmatch(r"[a-zA-Z0-9-]+/[a-zA-Z0-9_.-]+", repository):
        raise ValueError("repository must be OWNER/REPO")
    state_dir = Path(data["state_dir"])
    if not state_dir.is_absolute() or state_dir == Path("/"):
        raise ValueError("state_dir must be a dedicated absolute path")
    prefix = data.get("runner_prefix", "ghrp")
    if not isinstance(prefix, str) or not SLUG.fullmatch(prefix) or len(prefix) > 30:
        raise ValueError("runner_prefix must be a lowercase slug of at most 30 characters")
    workflows = strings(data.get("allowed_workflows"), "allowed_workflows")
    if any(not re.fullmatch(r"\.github/workflows/[a-zA-Z0-9_.-]+\.ya?ml", path) for path in workflows):
        raise ValueError("allowed_workflows must contain exact .github/workflows/*.yml paths")
    branches = strings(data.get("allowed_branches", ["main"]), "allowed_branches")
    hosts = {}
    host_tables = data.get("hosts")
    if not isinstance(host_tables, dict) or not host_tables:
        raise ValueError("Set at least one host")
    for name, row in host_tables.items():
        if not SLUG.fullmatch(name):
            raise ValueError("Host names must be lowercase slugs")
        check_keys(row, "command memory_budget_mib memory_floor_mib disk_floor_mib max_runners drain labels", name)
        labels = strings(row.get("labels", ["x64"]), f"{name}.labels", empty=True)
        if any(not LABEL.fullmatch(label) or label in STANDARD for label in labels):
            raise ValueError(f"Invalid host label in {name}")
        drain = row.get("drain", False)
        if type(drain) is not bool:
            raise ValueError(f"{name}.drain must be a boolean")
        hosts[name] = Host(
            strings(row.get("command"), f"{name}.command"),
            integer(row.get("memory_budget_mib"), f"{name}.memory_budget_mib"),
            integer(row.get("memory_floor_mib"), f"{name}.memory_floor_mib", 0),
            integer(row.get("disk_floor_mib"), f"{name}.disk_floor_mib", 0),
            integer(row["max_runners"], f"{name}.max_runners") if "max_runners" in row else None,
            drain,
            frozenset(labels),
        )

    profiles = {}
    labels = STANDARD | {"x64", "arm64", "arm"}
    labels.update(label for host in hosts.values() for label in host.labels)
    profile_tables = data.get("profiles")
    if not isinstance(profile_tables, dict) or not profile_tables:
        raise ValueError("Set at least one profile")
    for name, row in profile_tables.items():
        if not SLUG.fullmatch(name):
            raise ValueError("Profile names must be lowercase slugs")
        check_keys(row, "label memory_mib disk_mib hosts", name)
        label = row.get("label", "")
        if not isinstance(label, str) or not LABEL.fullmatch(label) or label in labels:
            raise ValueError(f"Invalid or duplicate profile label in {name}")
        labels.add(label)
        order = strings(row.get("hosts"), f"{name}.hosts")
        if len(set(order)) != len(order) or not set(order) <= hosts.keys():
            raise ValueError(f"{name}.hosts must be unique configured hosts")
        profiles[name] = Profile(
            label,
            integer(row.get("memory_mib"), f"{name}.memory_mib"),
            integer(row.get("disk_mib"), f"{name}.disk_mib", 0),
            order,
        )

    pressure = {"cpu_some": 55, "memory_full": 3, "io_some": 35}
    values = data.get("pressure", {})
    check_keys(values, "cpu_some memory_full io_some", "pressure")
    for key, value in values.items():
        if type(value) not in (int, float) or not math.isfinite(value) or not 0 <= value <= 100:
            raise ValueError(f"pressure.{key} must be a percentage between 0 and 100")
    pressure.update(values)
    return Config(
        repository, state_dir, integer(data.get("runner_group_id", 1), "runner_group_id"),
        prefix, integer(data.get("poll_seconds", 60), "poll_seconds", 60),
        integer(data.get("idle_seconds", 600), "idle_seconds", 120),
        frozenset(workflows), frozenset(branches), profiles, hosts, pressure,
    )


def load(path):
    with Path(path).open("rb") as stream:
        return parse(tomllib.load(stream))
