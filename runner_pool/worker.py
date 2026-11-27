"""Restricted stdio worker for Linux hosts running systemd and cgroup v2."""

import fcntl
import json
import os
import pwd
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import tomllib
from dataclasses import dataclass
from pathlib import Path


MIB = 1024 * 1024
REQUEST_LIMIT = 256 * 1024
TAG = re.compile(r"[0-9a-f]{24}")
SLUG = re.compile(r"[a-z][a-z0-9-]{0,62}")
USER = re.compile(r"[a-z_][a-z0-9_-]{0,31}")
SLICE = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9_.-]*\.slice")
JIT = re.compile(r"[A-Za-z0-9_+/=-]{32,131072}")
LAUNCH_SCRIPT = """#!/bin/sh
set -eu
IFS= read -r ACTIONS_RUNNER_INPUT_JITCONFIG < "$CREDENTIALS_DIRECTORY/jit"
export ACTIONS_RUNNER_INPUT_JITCONFIG
exec ./run.sh
"""


@dataclass(frozen=True)
class Profile:
    memory_mib: int
    cpu_weight: int = 100
    tasks_max: int = 2048


@dataclass(frozen=True)
class WorkerConfig:
    state_dir: Path
    runner_source: Path
    runner_user: str
    slice_name: str
    profiles: dict[str, Profile]


def bounded_int(value, minimum, maximum, field):
    if type(value) is not int or not minimum <= value <= maximum:
        raise ValueError(f"Invalid value for {field}.")
    return value


def valid_string(value, pattern):
    return isinstance(value, str) and pattern.fullmatch(value) is not None


def read_config(path):
    with path.open("rb") as stream:
        config = tomllib.load(stream)
    if config.keys() != {"state_dir", "runner_source", "runner_user", "slice", "profiles"}:
        raise ValueError("Invalid worker configuration keys.")
    paths = []
    for key in ("state_dir", "runner_source"):
        value = config[key]
        if not isinstance(value, str) or not Path(value).is_absolute() or value == "/":
            raise ValueError(f"{key} must be an absolute path below the filesystem root.")
        paths.append(Path(value))
    if paths[0].is_relative_to(paths[1]) or paths[1].is_relative_to(paths[0]):
        raise ValueError("Worker state and the Runner distribution must use separate directories.")
    if not valid_string(config["runner_user"], USER) or not valid_string(config["slice"], SLICE):
        raise ValueError("Invalid runner_user or slice.")
    if not isinstance(config["profiles"], dict) or not config["profiles"]:
        raise ValueError("Configure at least one worker profile.")
    profiles = {}
    for name, profile in config["profiles"].items():
        if (not valid_string(name, SLUG) or not isinstance(profile, dict)
                or "memory_mib" not in profile
                or profile.keys() - {"memory_mib", "cpu_weight", "tasks_max"}):
            raise ValueError("Invalid worker profile.")
        profiles[name] = Profile(
            bounded_int(profile["memory_mib"], 128, 1048576, "memory_mib"),
            bounded_int(profile.get("cpu_weight", 100), 1, 10000, "cpu_weight"),
            bounded_int(profile.get("tasks_max", 2048), 1, 1048576, "tasks_max"),
        )
    return WorkerConfig(*paths, config["runner_user"], config["slice"], profiles)


def require_root_path(path, *, directory):
    if not path.is_absolute() or path.resolve() != path:
        raise ValueError("Worker paths must be absolute and use canonical paths.")
    for item in (path, *path.parents):
        info = item.lstat()
        expected = stat.S_ISDIR if directory or item != path else stat.S_ISREG
        if (not expected(info.st_mode) or info.st_uid != 0 or info.st_mode & 0o022):
            raise ValueError("Worker paths and their parents must be protected and root-owned.")


def validate_request(request):
    if not isinstance(request, dict):
        raise ValueError("Invalid worker request.")
    operation = request.get("op")
    keys = {"op"}
    if operation in ("start", "finish", "retire"):
        keys.add("tag")
        if not valid_string(request.get("tag"), TAG):
            raise ValueError("Invalid lease tag.")
    if operation == "start":
        keys |= {"profile", "jit"}
        if not valid_string(request.get("profile"), SLUG):
            raise ValueError("Invalid profile name.")
        if not valid_string(request.get("jit"), JIT):
            raise ValueError("Invalid JIT credential encoding.")
    elif operation not in ("status", "finish", "retire"):
        raise ValueError("Invalid worker operation.")
    if request.keys() != keys:
        raise ValueError("Invalid keys for worker operation.")


def psi(path, field):
    for line in path.read_text().splitlines():
        name, *values = line.split()
        if name == field:
            return float(dict(value.split("=", 1) for value in values)["avg10"])
    raise ValueError("Linux pressure metrics are unavailable.")


class Systemd:
    def call(self, *args):
        return subprocess.run(args, check=False, capture_output=True, text=True, timeout=30)

    def show(self, unit):
        result = self.call("systemctl", "show", "-p", "LoadState", "-p", "ActiveState",
                           "-p", "ControlGroup", "--", unit)
        fields = dict(line.split("=", 1) for line in result.stdout.splitlines() if "=" in line)
        if fields.get("LoadState") == "not-found":
            return "finished", ""
        if result.returncode or fields.get("LoadState") != "loaded" or not fields.get("ActiveState"):
            raise RuntimeError("Could not determine the Runner unit state.")
        state = "finished" if fields["ActiveState"] in {"inactive", "failed"} else "active"
        return state, fields.get("ControlGroup", "")

    def start(self, config, profile, unit, runner, launch, credential):
        settings = {
            "Slice": config.slice_name,
            "User": config.runner_user,
            "WorkingDirectory": str(runner),
            "Type": "exec",
            "Restart": "no",
            "KillMode": "control-group",
            "NoNewPrivileges": "yes",
            "StandardOutput": "journal",
            "StandardError": "journal",
            "LoadCredential": f"jit:{credential}",
            "MemoryMax": f"{profile.memory_mib}M",
            "MemoryHigh": f"{profile.memory_mib * 9 // 10}M",
            "MemorySwapMax": "0",
            "CPUWeight": str(profile.cpu_weight),
            "TasksMax": str(profile.tasks_max),
        }
        result = self.call(
            "systemd-run", "--quiet", "--collect", f"--unit={unit}",
            *(f"--property={key}={value}" for key, value in settings.items()),
            f"--setenv=HOME={runner / 'home'}", f"--setenv=RUNNER_TOOL_CACHE={runner / '_tool'}",
            "--", "/bin/sh", str(launch),
        )
        if result.returncode:
            raise RuntimeError("systemd could not start the Runner unit.")

    def stop(self, unit):
        if self.call("systemctl", "stop", "--", unit).returncode:
            raise RuntimeError("systemd could not stop the Runner unit.")

    def cgroup_path(self, group):
        root = Path("/sys/fs/cgroup")
        cgroup = (root / group.lstrip("/")).resolve()
        if not group.startswith("/") or not cgroup.is_relative_to(root) or cgroup == root:
            raise RuntimeError("Could not determine the Runner cgroup.")
        return cgroup

    def memory_mib(self, group):
        try:
            used = int((self.cgroup_path(group) / "memory.current").read_text())
        except (OSError, RuntimeError, ValueError):
            return None
        return used // MIB

    def has_job(self, group):
        cgroup = self.cgroup_path(group)
        # Check the unit and delegated subgroups. A vanished PID has already exited.
        member_files = {cgroup / "cgroup.procs", *cgroup.glob("**/cgroup.procs")}
        for members in member_files:
            for pid in members.read_text().splitlines():
                try:
                    if Path(f"/proc/{pid}/comm").read_text().strip() == "Runner.Worker":
                        return True
                except FileNotFoundError:
                    continue
        return False


class Worker:
    def __init__(self, config, systemd, user):
        self.config = config
        self.systemd = systemd
        self.user = user

    def unit(self, tag):
        return f"runner-pool-{tag}.service"

    def status(self):
        meminfo = Path("/proc/meminfo").read_text()
        available = re.search(r"^MemAvailable:\s+(\d+)\s+kB$", meminfo, re.MULTILINE)
        if available is None:
            raise ValueError("Linux available memory is unavailable.")
        leases = {}
        lease_memory = {}
        for path in sorted(self.config.state_dir.iterdir()):
            if not TAG.fullmatch(path.name):
                continue
            state, group = self.systemd.show(self.unit(path.name))
            leases[path.name] = state
            if state == "active" and (used := self.systemd.memory_mib(group)) is not None:
                lease_memory[path.name] = used
        return {
            "available_mib": int(available[1]) // 1024,
            "disk_free_mib": shutil.disk_usage(self.config.state_dir).free // MIB,
            "cpu_some": psi(Path("/proc/pressure/cpu"), "some"),
            "memory_full": psi(Path("/proc/pressure/memory"), "full"),
            "io_some": psi(Path("/proc/pressure/io"), "some"),
            "leases": leases,
            "lease_memory_mib": lease_memory,
            "profile_memory_mib": {name: profile.memory_mib for name, profile in self.config.profiles.items()},
        }

    def start(self, tag, profile_name, jit):
        profile = self.config.profiles.get(profile_name)
        if profile is None:
            raise ValueError("The worker does not support the requested profile.")
        stale_runner_files = (".runner", ".credentials", ".credentials_rsaparams", "_work", "_diag")
        if any(os.path.lexists(self.config.runner_source / name) for name in stale_runner_files):
            raise ValueError("Use a clean, unregistered Runner distribution as runner_source.")
        lease = self.config.state_dir / tag
        # The lease stays visible after a partial launch so a later reconcile can clean it.
        lease.mkdir(mode=0o700)
        runner = lease / "runner"
        shutil.copytree(self.config.runner_source, runner, symlinks=True)
        for name in ("_work", "_tool", "home"):
            (runner / name).mkdir(mode=0o700)
        for directory, subdirs, files in os.walk(runner, topdown=False):
            for name in (*subdirs, *files):
                os.chown(Path(directory) / name, self.user.pw_uid, self.user.pw_gid, follow_symlinks=False)
        os.chown(runner, self.user.pw_uid, self.user.pw_gid)
        runner.chmod(0o700)
        launch = lease / "launch.sh"
        launch.write_text(LAUNCH_SCRIPT)
        launch.chmod(0o644)
        lease.chmod(0o711)
        with tempfile.TemporaryDirectory(prefix="runner-pool-jit-", dir="/run") as temp:
            credential = Path(temp) / "jit"
            descriptor = os.open(credential, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(descriptor, "w") as stream:
                stream.write(jit + "\n")
            self.systemd.start(self.config, profile, self.unit(tag), runner, launch, credential)

    def finish(self, tag, *, retire=False):
        path = self.config.state_dir / tag
        if not path.exists():
            return
        unit = self.unit(tag)
        state, group = self.systemd.show(unit)
        if state == "active":
            if not retire or self.systemd.has_job(group):
                raise RuntimeError("The Runner unit is still active.")
            # The controller has already drained the routing label on known registrations.
            # This guard catches an assignment that appeared during retirement checks.
            self.systemd.stop(unit)
            if self.systemd.show(unit)[0] == "active":
                raise RuntimeError("The Runner unit has not stopped.")
        shutil.rmtree(path)

    def handle(self, request):
        operation = request["op"]
        if operation == "status":
            return self.status()
        if operation == "start":
            self.start(request["tag"], request["profile"], request["jit"])
        else:
            self.finish(request["tag"], retire=operation == "retire")
        return {}


def main():
    if len(sys.argv) != 2 or os.geteuid() != 0:
        print("Usage as root: python -m runner_pool.worker /absolute/path/worker.toml", file=sys.stderr)
        return 2
    os.umask(0o077)
    try:
        data = sys.stdin.buffer.read(REQUEST_LIMIT + 1)
        if len(data) > REQUEST_LIMIT:
            raise ValueError("Worker request is too large.")
        request = json.loads(data)
        validate_request(request)
        controllers = Path("/sys/fs/cgroup/cgroup.controllers").read_text().split()
        if not {"cpu", "memory", "pids"} <= set(controllers):
            raise ValueError("The worker requires systemd with the CPU, memory and PID cgroup v2 controllers.")
        path = Path(sys.argv[1])
        require_root_path(path, directory=False)
        config = read_config(path)
        require_root_path(config.state_dir.parent, directory=True)
        try:
            config.state_dir.mkdir(mode=0o700)
        except FileExistsError:
            pass
        else:
            config.state_dir.chmod(0o711)
        require_root_path(config.state_dir, directory=True)
        if config.state_dir.stat().st_mode & 0o011 != 0o011:
            raise ValueError("The worker state directory must allow Runner traversal (mode 0711).")
        require_root_path(config.runner_source, directory=True)
        for relative in ("bin/Runner.Listener", "run.sh"):
            executable = config.runner_source / relative
            if not executable.is_file() or not os.access(executable, os.X_OK):
                raise ValueError(f"runner_source must contain an executable {relative}.")
        user = pwd.getpwnam(config.runner_user)
        if user.pw_uid == 0 or user.pw_gid == 0:
            raise ValueError("The Runner account must be unprivileged.")
        worker = Worker(config, Systemd(), user)
        with (config.state_dir / ".lock").open("a") as lock:
            fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
            response = worker.handle(request)
    except (ValueError, OSError, RuntimeError, KeyError, subprocess.SubprocessError) as error:
        # Exception details from subprocesses or a malformed request may contain input.
        print(f"Worker operation failed ({type(error).__name__}).", file=sys.stderr)
        return 1
    print(json.dumps(response, allow_nan=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
