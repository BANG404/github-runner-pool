import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock

from runner_pool.config import parse
from runner_pool.controller import Controller, Lease, blocked_reason
from runner_pool.github import GitHub


TAG = "a" * 24


def test_config(directory):
    return parse({
        "repository": "example/private-ci", "state_dir": str(directory),
        "allowed_workflows": [".github/workflows/example.yml"],
        "hosts": {
            name: {"command": [name], "memory_budget_mib": 4096,
                   "memory_floor_mib": 1024, "disk_floor_mib": 2048}
            for name in ("first", "second")
        },
        "profiles": {"build": {"label": "pool-build", "memory_mib": 2048,
                               "disk_mib": 2048, "hosts": ["first", "second"]}},
    })


def snapshot(**overrides):
    return {
        "available_mib": 8192, "disk_free_mib": 8192,
        "cpu_some": 0, "memory_full": 0, "io_some": 0, "leases": {},
        "profile_memory_mib": {"build": 2048}, **overrides,
    }


def jobs(count):
    return [{"id": number, "labels": ["self-hosted", "linux", "X64", "pool-build"]}
            for number in range(1, count + 1)]


def runner(*, busy=False, status="online", profile_label=True):
    labels = ["self-hosted", "linux", "x64"] + (["pool-build"] if profile_label else [])
    return {"id": 99, "status": status, "busy": busy, "labels": [{"name": label} for label in labels]}


class ControllerTest(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.config = test_config(Path(temporary.name) / "controller")
        self.github = Mock()
        self.github.queue.return_value = jobs(1)
        self.github.runners.return_value = {}
        self.github.register.return_value = "fake-jit"
        self.hosts = {name: snapshot() for name in self.config.hosts}
        self.worker = Mock(side_effect=self.work)
        self.now = 1000
        self.controller = Controller(
            self.config, self.github, apply=True, worker=self.worker, clock=lambda: self.now,
        )

    def work(self, host, op, **kwargs):
        if op == "status":
            return self.hosts[host.command[0]]
        return {}

    def tick(self):
        with self.controller.store.lock():
            self.controller.tick()

    def add_lease(self, **overrides):
        info = {
            "host": "first", "profile": "build", "job_id": 1, "created_at": 950,
            "label": "pool-build", "memory_mib": 2048, "disk_mib": 2048, **overrides,
        }
        with self.controller.store.lock():
            self.controller.store.save({TAG: Lease(**info)})

    def starts(self):
        return [call.args[0].command[0] for call in self.worker.call_args_list if call.args[1] == "start"]

    def test_pressure_falls_back_and_immediately_reserves_memory(self):
        self.hosts["first"]["cpu_some"] = 56
        self.github.queue.return_value = jobs(3)
        self.tick()
        self.assertEqual(self.starts(), ["second", "second"])
        self.assertEqual(self.github.register.call_count, 2)
        self.assertNotIn("fake-jit", self.controller.store.file.read_text())

    def test_only_compatible_hosts_are_candidates(self):
        self.github.queue.return_value[0]["labels"].append("arm64")
        self.tick()
        self.github.register.assert_not_called()

    def test_worker_profile_mismatch_falls_back(self):
        self.hosts["first"]["profile_memory_mib"]["build"] = 8192
        self.tick()
        self.assertEqual(self.starts(), ["second"])

    def test_untracked_worker_lease_blocks_new_capacity(self):
        self.hosts["first"]["leases"][TAG] = "active"
        self.tick()
        self.assertEqual(self.starts(), ["second"])

    def test_unavailable_worker_fails_closed(self):
        self.worker.side_effect = lambda host, op, **kw: (
            None if host.command[0] == "first" else self.work(host, op, **kw)
        )
        with self.assertLogs("runner_pool.controller", level="WARNING"):
            self.tick()
        self.assertEqual(self.starts(), ["second"])

    def test_running_reservation_only_accounts_for_outstanding_memory(self):
        self.add_lease()
        leases = self.controller.store.load()
        row = snapshot(available_mib=4100, lease_memory_mib={TAG: 1024})
        self.assertIsNone(blocked_reason(self.config, "first", "build", row, leases))
        del row["lease_memory_mib"]
        self.assertEqual(blocked_reason(self.config, "first", "build", row, leases), "available memory")

    def test_idle_capacity_covers_only_one_job(self):
        self.github.runners.return_value = {"parked": runner()}
        self.github.queue.return_value = jobs(2)
        self.tick()
        self.assertEqual(self.starts(), ["first"])

    def test_pending_launch_covers_next_tick_and_does_not_retry_jit(self):
        self.github.register.side_effect = RuntimeError("ambiguous response")
        with self.assertRaisesRegex(RuntimeError, "ambiguous"):
            self.tick()
        self.github.register.side_effect = None
        self.tick()
        self.github.register.assert_called_once()
        self.assertEqual(len(self.controller.store.load()), 1)

    def test_expired_idle_lease_drains_before_removal(self):
        self.add_lease(created_at=300)
        self.github.queue.return_value = []
        name = self.controller.runner_name(TAG)
        self.github.runners.side_effect = [{name: runner()}, {name: runner(profile_label=False)}]
        self.hosts["first"]["leases"][TAG] = "active"
        self.tick()
        self.github.remove_label.assert_called_once_with(99, "pool-build")
        self.github.remove_runner.assert_not_called()
        self.now += 121
        self.tick()
        self.github.remove_runner.assert_called_once_with(99)
        self.worker.assert_any_call(self.config.hosts["first"], "retire", tag=TAG)
        self.assertEqual(self.controller.store.load(), {})

    def test_worker_retirement_guard_preserves_github_registration(self):
        self.add_lease(created_at=300, retired_at=800)
        self.github.queue.return_value = []
        name = self.controller.runner_name(TAG)
        self.github.runners.return_value = {name: runner(profile_label=False)}
        self.hosts["first"]["leases"][TAG] = "active"

        def running_job(host, op, **kwargs):
            if op == "retire":
                raise RuntimeError("Runner.Worker is active")
            return self.work(host, op, **kwargs)

        self.worker.side_effect = running_job
        with self.assertLogs("runner_pool.controller", level="WARNING"):
            self.tick()
        self.github.remove_runner.assert_not_called()
        self.assertIn(TAG, self.controller.store.load())

    def test_cleanup_state_persists_when_github_delete_fails(self):
        self.add_lease()
        self.github.queue.return_value = []
        name = self.controller.runner_name(TAG)
        self.github.runners.return_value = {name: runner()}
        self.hosts["first"]["leases"][TAG] = "finished"
        self.github.remove_runner.side_effect = RuntimeError("connection failure")
        with self.assertRaisesRegex(RuntimeError, "connection failure"):
            self.tick()
        self.assertTrue(self.controller.store.load()[TAG].worker_cleaned)
        self.hosts["first"]["leases"].clear()
        self.github.remove_runner.side_effect = None
        self.tick()
        self.assertEqual(self.controller.store.load(), {})

    def test_finished_lease_reaps_exact_managed_registration(self):
        self.add_lease()
        self.github.queue.return_value = []
        self.github.runners.return_value = {self.controller.runner_name(TAG): runner(), "unmanaged": runner()}
        self.hosts["first"]["leases"][TAG] = "finished"
        self.tick()
        self.github.remove_runner.assert_called_once_with(99)
        self.worker.assert_any_call(self.config.hosts["first"], "finish", tag=TAG)

    def test_dry_run_has_no_effect_on_host_github_or_disk(self):
        self.controller.apply = False
        with self.assertLogs("runner_pool.controller", level="INFO") as logs:
            self.controller.tick()
        self.assertIn("would_start host=first", " ".join(logs.output))
        self.assertFalse(self.config.state_dir.exists())
        self.github.register.assert_not_called()
        self.github.remove_runner.assert_not_called()
        self.assertEqual(self.starts(), [])

    def test_public_target_check_stops_tick_before_worker_contact(self):
        self.github.verify_repository.side_effect = RuntimeError("private")
        with self.assertRaisesRegex(RuntimeError, "private"):
            self.controller.tick()
        self.github.queue.assert_not_called()
        self.worker.assert_not_called()

    def test_state_lock_excludes_second_controller(self):
        with self.controller.store.lock():
            with self.assertRaisesRegex(RuntimeError, "Another controller"):
                self.controller.store.lock()

    def test_state_file_is_private(self):
        self.add_lease()
        self.assertEqual(os.stat(self.controller.store.file).st_mode & 0o777, 0o600)


class GitHubTest(unittest.TestCase):
    def setUp(self):
        self.client = GitHub(test_config(Path("/unused")), "fake-token")
        self.run = {
            "id": 5, "run_attempt": 2, "event": "workflow_dispatch",
            "path": ".github/workflows/example.yml@main", "head_branch": "main",
            "head_repository": {"full_name": "example/private-ci"},
        }

    def test_queue_reads_current_attempt_and_sorts_jobs(self):
        def paged(endpoint, key, **params):
            if endpoint == "actions/runs":
                return [self.run] if params["status"] == "in_progress" else []
            self.assertEqual(endpoint, "actions/runs/5/attempts/2/jobs")
            return [
                {"id": 9, "status": "queued", "created_at": "02"},
                {"id": 1, "status": "queued", "created_at": "01"},
                {"id": 6, "status": "queued", "runner_name": "assigned"},
                {"id": 7, "status": "completed"},
            ]
        self.client.paged = paged
        self.assertEqual([job["id"] for job in self.client.queue()], [1, 9])

    def test_only_allowlisted_run_sources_can_create_capacity(self):
        self.assertTrue(self.client.trusted_run(self.run))
        for change in (
            {"event": "pull_request"}, {"head_branch": "feature"},
            {"head_repository": {"full_name": "fork/private-ci"}}, {"path": ".github/workflows/other.yml"},
        ):
            with self.subTest(change=change):
                self.assertFalse(self.client.trusted_run({**self.run, **change}))

    def test_pagination_preserves_filters(self):
        self.client.request = Mock(side_effect=[{"jobs": list(range(100))}, {"jobs": [100]}])
        self.assertEqual(list(self.client.paged("endpoint", "jobs", status="queued")), list(range(101)))
        self.client.request.assert_called_with("GET", "endpoint", per_page=100, page=2, status="queued")
