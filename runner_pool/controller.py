"""Reconcile GitHub and worker state, then calculate additional capacity."""

import fcntl
import json
import logging
import math
import os
import re
import secrets
import subprocess
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, dataclass
from pathlib import Path
from tempfile import NamedTemporaryFile

from .config import STANDARD
from .placement import place_job, resources_blocked

LOG = logging.getLogger(__name__)
TAG = re.compile(r"[a-f0-9]{24}")
RETIRE_GRACE = 120


@dataclass
class Lease:
    host: str
    profile: str
    job_id: int
    created_at: float
    label: str
    memory_mib: int
    disk_mib: int
    retired_at: float | None = None
    seen_busy: bool = False
    worker_cleaned: bool = False


class Store:
    def __init__(self, config):
        self.directory = config.state_dir
        self.file = self.directory / "leases.json"
        self.identity = [config.repository.lower(), config.runner_prefix]
        self.config = config

    def lock(self):
        self.directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        stream = (self.directory / "controller.lock").open("a")
        try:
            fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            stream.close()
            raise RuntimeError("Another controller is using this state directory") from None
        return stream

    def load(self):
        try:
            with self.file.open() as stream:
                state = json.load(stream)
        except FileNotFoundError:
            return {}
        if state.get("identity") != self.identity or state.get("version") != 1:
            raise RuntimeError("Lease state belongs to a different controller or schema")
        leases = {}
        for tag, row in state["leases"].items():
            if not TAG.fullmatch(tag) or row["host"] not in self.config.hosts:
                raise RuntimeError("Lease has an invalid tag or a removed host. Drain hosts before removing them.")
            leases[tag] = Lease(**row)
        return leases

    def save(self, leases):
        path = None
        try:
            with NamedTemporaryFile(mode="w", prefix=".leases-", dir=self.directory, delete=False) as stream:
                path = Path(stream.name)
                json.dump({
                    "version": 1, "identity": self.identity,
                    "leases": {tag: asdict(lease) for tag, lease in leases.items()},
                }, stream)
                stream.flush()
                os.fsync(stream.fileno())
            path.replace(self.file)
            fd = os.open(self.directory, os.O_RDONLY | os.O_DIRECTORY)
            try:
                os.fsync(fd)
            finally:
                os.close(fd)
        finally:
            if path is not None:
                path.unlink(missing_ok=True)


def call_worker(host, op, **parameters):
    try:
        result = subprocess.run(
            host.command, input=json.dumps({"op": op, **parameters}), text=True,
            capture_output=True, timeout=120 if op == "start" else 30, check=True,
        )
        response = json.loads(result.stdout)
    except (OSError, subprocess.SubprocessError, ValueError):
        # Transport errors can include the request body or the JIT credential.
        raise RuntimeError(f"Worker {op} failed") from None
    if not isinstance(response, dict):
        raise RuntimeError(f"Invalid worker {op} response")
    return response


def validate_snapshot(snapshot, pressure):
    if not isinstance(snapshot, dict):
        raise RuntimeError("Invalid worker status response")
    for key in ("available_mib", "disk_free_mib", *pressure):
        value = snapshot.get(key)
        if type(value) not in (int, float) or not math.isfinite(value) or value < 0:
            raise RuntimeError("Invalid worker resource measurement")
    states = snapshot.get("leases")
    if not isinstance(states, dict) or any(
        not TAG.fullmatch(tag) or state not in ("active", "finished") for tag, state in states.items()
    ):
        raise RuntimeError("Invalid worker lease state")
    for key in ("lease_memory_mib", "profile_memory_mib"):
        row = snapshot.get(key, {})
        if not isinstance(row, dict) or any(type(value) is not int or value < 0 for value in row.values()):
            raise RuntimeError("Invalid worker memory measurements")
    return snapshot


def labels_for(config, profile, host):
    return STANDARD | {config.profiles[profile].label} | config.hosts[host].labels


def runner_labels(runner):
    return {row["name"].lower() for row in runner["labels"]}


def blocked_reason(config, host_name, profile_name, snapshot, leases):
    host, profile = config.hosts[host_name], config.profiles[profile_name]
    if host.drain:
        return "draining"
    if snapshot is None:
        return "worker unavailable"
    resident = {tag: lease for tag, lease in leases.items() if lease.host == host_name}
    if snapshot["leases"].keys() - resident.keys():
        return "untracked worker lease"
    reported_profiles = snapshot.get("profile_memory_mib")
    if reported_profiles is not None and reported_profiles.get(profile_name) != profile.memory_mib:
        return "worker profile mismatch"
    if host.max_runners is not None and len(resident) >= host.max_runners:
        return "Runner count limit"
    charged = snapshot.get("lease_memory_mib", {})
    outstanding = sum(max(0, lease.memory_mib - charged.get(tag, 0)) for tag, lease in resident.items())
    return resources_blocked(
        reserved_memory_mib=sum(lease.memory_mib for lease in resident.values()) + profile.memory_mib,
        memory_budget_mib=host.memory_budget_mib,
        available_mib=snapshot["available_mib"],
        required_available_mib=host.memory_floor_mib + outstanding + profile.memory_mib,
        pressure=snapshot,
        pressure_limits=config.pressure,
        disk_free_mib=snapshot["disk_free_mib"],
        required_disk_mib=host.disk_floor_mib + sum(lease.disk_mib for lease in resident.values()) + profile.disk_mib,
    )


class Controller:
    def __init__(self, config, github, *, apply=False, worker=call_worker, clock=time.time):
        self.config = config
        self.github = github
        self.apply = apply
        self.worker = worker
        self.clock = clock
        self.store = Store(config)

    def runner_name(self, tag):
        return f"{self.config.runner_prefix}-{tag}"

    def snapshots(self):
        def read(item):
            name, host = item
            try:
                return name, validate_snapshot(self.worker(host, "status"), self.config.pressure)
            except RuntimeError:
                LOG.warning("worker_unavailable host=%s", name)
                return name, None

        with ThreadPoolExecutor(max_workers=8) as pool:
            return dict(pool.map(read, self.config.hosts.items()))

    def reconcile(self, leases, runners, snapshots, now):
        for tag, lease in list(leases.items()):
            snapshot = snapshots[lease.host]
            if snapshot is None:
                continue
            name = self.runner_name(tag)
            runner = runners.get(name)
            state = snapshot["leases"].get(tag)
            host = self.config.hosts[lease.host]
            if runner and runner["busy"]:
                if not lease.seen_busy:
                    lease.seen_busy = True
                    self.store.save(leases)
                continue
            cleanup = None
            if lease.worker_cleaned:
                pass
            elif state == "finished":
                cleanup = "finish"
            elif now - lease.created_at < self.config.idle_seconds:
                continue
            elif lease.seen_busy and state == "active":
                continue
            elif lease.retired_at is None and runner:
                if lease.label in runner_labels(runner):
                    self.github.remove_label(runner["id"], lease.label)
                lease.retired_at = now
                self.store.save(leases)
                continue
            elif lease.retired_at is not None and now - lease.retired_at < RETIRE_GRACE:
                continue
            elif state == "active":
                cleanup = "retire"
            if cleanup:
                try:
                    self.worker(host, cleanup, tag=tag)
                except RuntimeError:
                    LOG.warning("worker_cleanup_deferred host=%s runner=%s", lease.host, name)
                    continue
                lease.worker_cleaned = True
                self.store.save(leases)
            if runner:
                self.github.remove_runner(runner["id"])
                runners.pop(name, None)
            del leases[tag]
            self.store.save(leases)
            snapshot["leases"].pop(tag, None)
            LOG.info("lease_reaped host=%s runner=%s", lease.host, name)

    def idle_slots(self, leases, runners, snapshots, now):
        managed = {self.runner_name(tag): lease for tag, lease in leases.items()}
        slots = {}
        for name, runner in runners.items():
            lease = managed.get(name)
            if (
                runner["status"] == "online" and not runner["busy"]
                and (lease is None or (lease.retired_at is None and not lease.seen_busy and not lease.worker_cleaned))
            ):
                slots[name] = runner_labels(runner)
        for tag, lease in leases.items():
            name = self.runner_name(tag)
            runner = runners.get(name)
            profile = self.config.profiles.get(lease.profile)
            snapshot = snapshots[lease.host]
            if (
                (runner is None or runner["status"] != "online") and not (runner and runner["busy"])
                and snapshot is not None and snapshot["leases"].get(tag) != "finished"
                and not lease.seen_busy and lease.retired_at is None and not lease.worker_cleaned
                and profile is not None and profile.label == lease.label
                and now - lease.created_at < self.config.idle_seconds
            ):
                slots[name] = labels_for(self.config, lease.profile, lease.host)
        return slots

    def tick(self):
        self.github.verify_repository()
        leases = self.store.load()
        queue = self.github.queue()
        if not leases and not queue:
            return
        runners = self.github.runners()
        snapshots = self.snapshots()
        now = self.clock()
        if self.apply:
            self.reconcile(leases, runners, snapshots, now)
        slots = self.idle_slots(leases, runners, snapshots, now)
        for job in queue:
            required = {label.lower() for label in job["labels"]}
            matches = [key for key, value in self.config.profiles.items() if value.label in required]
            if not STANDARD <= required or len(matches) != 1:
                continue
            profile_name = matches[0]
            profile = self.config.profiles[profile_name]
            choices = (
                host_name for host_name in profile.hosts
                if required <= labels_for(self.config, profile_name, host_name)
            )
            placement = place_job(
                required, slots, choices,
                lambda host_name: blocked_reason(self.config, host_name, profile_name, snapshots[host_name], leases),
            )
            if placement.idle_runner is not None:
                continue
            host_name = placement.host
            if host_name is None:
                reasons = [f"{host}: {reason}" for host, reason in placement.blocked.items()]
                LOG.info("queued job=%s profile=%s reasons=%s", job["id"], profile_name, ", ".join(reasons) or "no matching host labels")
                continue

            tag = secrets.token_hex(12)
            name = self.runner_name(tag)
            leases[tag] = Lease(host_name, profile_name, job["id"], self.clock(), profile.label, profile.memory_mib, profile.disk_mib)
            if self.apply:
                self.store.save(leases)
                jit = self.github.register(name, labels_for(self.config, profile_name, host_name))
                try:
                    self.worker(self.config.hosts[host_name], "start", tag=tag, profile=profile_name, jit=jit)
                except RuntimeError:
                    LOG.warning("worker_start_uncertain host=%s runner=%s", host_name, name)
                    snapshots[host_name] = None
                    continue
            LOG.info("%s host=%s profile=%s queued_job=%s runner=%s", "lease_started" if self.apply else "would_start", host_name, profile_name, job["id"], name)
