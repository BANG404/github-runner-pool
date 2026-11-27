import os
import tempfile
import unittest
from pathlib import Path
from subprocess import CompletedProcess
from types import SimpleNamespace
from unittest.mock import Mock, patch

from runner_pool.worker import Profile, Systemd, Worker, WorkerConfig, psi, read_config, validate_request


TAG = "a" * 24
JIT = "A" * 32
WORKER_CONFIG = """
state_dir = "/var/lib/runner-pool-worker"
runner_source = "/opt/actions-runner"
runner_user = "actions-runner"
slice = "runner-pool.slice"

[profiles.build]
memory_mib = 4096
cpu_weight = 200
"""


class WorkerRequestTests(unittest.TestCase):
    def test_only_accepts_known_operations_and_valid_fields(self):
        validate_request({"op": "start", "tag": TAG, "profile": "build", "jit": JIT})
        validate_request({"op": "status"})
        for invalid in (
            {"op": "exec", "command": "whoami"},
            {"op": "finish", "tag": "../x"},
            {"op": "start", "tag": TAG, "profile": "-arbitrary-flag", "jit": JIT},
            {"op": "start", "tag": TAG, "profile": "build", "jit": JIT + "\n"},
            {"op": "status", "unexpected": True},
        ):
            with self.subTest(operation=invalid["op"]), self.assertRaises(ValueError):
                validate_request(invalid)

    def test_frontload_strict_config_validation(self):
        with tempfile.TemporaryDirectory() as temp:
            file = Path(temp) / "worker.toml"
            file.write_text(WORKER_CONFIG)
            self.assertEqual(read_config(file).profiles, {"build": Profile(4096, 200, 2048)})
            for value in ("true", "-1", '"4096"'):
                file.write_text(WORKER_CONFIG.replace("4096", value))
                with self.subTest(value=value), self.assertRaises(ValueError):
                    read_config(file)

    def test_psi_uses_ten_second_sample(self):
        with tempfile.TemporaryDirectory() as temp:
            file = Path(temp) / "cpu"
            file.write_text("some avg10=35.25 avg60=4.25 avg300=1.20 total=1000\n")
            self.assertEqual(psi(file, "some"), 35.25)


class SystemdTests(unittest.TestCase):
    def test_unknown_manager_failure_is_distinct_from_a_collected_unit(self):
        systemd = Systemd()
        with patch.object(systemd, "call") as call:
            call.return_value = CompletedProcess([], 1, "LoadState=not-found\nActiveState=inactive\n", "")
            self.assertEqual(systemd.show("runner.service"), ("finished", ""))
            call.return_value = CompletedProcess([], 1, "", "Manager is unavailable")
            with self.assertRaises(RuntimeError):
                systemd.show("runner.service")

    def test_transitional_state_is_active(self):
        systemd = Systemd()
        result = CompletedProcess([], 0, "LoadState=loaded\nActiveState=activating\nControlGroup=/agent\n", "")
        with patch.object(systemd, "call", return_value=result):
            self.assertEqual(systemd.show("runner.service"), ("active", "/agent"))

    def test_transient_unit_uses_resource_limits_and_systemd_credential(self):
        systemd = Systemd()
        config = WorkerConfig(Path("/state"), Path("/runner"), "actions-runner", "runner-pool.slice", {})
        with patch.object(systemd, "call", return_value=CompletedProcess([], 0, "", "")) as call:
            systemd.start(config, Profile(4096, 200), "runner.service", Path("/state/runner"),
                          Path("/state/launch.sh"), Path("/run/credentials/jit"))
        for option in (
            "--property=User=actions-runner", "--property=MemoryMax=4096M", "--property=MemoryHigh=3686M",
            "--property=MemorySwapMax=0", "--property=CPUWeight=200", "--property=TasksMax=2048",
            "--property=Type=exec", "--property=LoadCredential=jit:/run/credentials/jit",
        ):
            self.assertIn(option, call.call_args.args)
        self.assertNotIn(JIT, " ".join(call.call_args.args))


class WorkerLeaseTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        root = Path(self.temp.name)
        source = root / "distribution"
        source.mkdir()
        (source / "runner-file").write_text("runner")
        state = root / "state"
        state.mkdir()
        self.config = WorkerConfig(state, source, "actions-runner", "runner-pool.slice", {"build": Profile(512)})
        self.systemd = Mock(spec=Systemd)
        self.worker = Worker(self.config, self.systemd, SimpleNamespace(pw_uid=os.getuid(), pw_gid=os.getgid()))
        self.lease = state / TAG

    def test_launch_isolated_workspace_and_unlinks_credential_after_start(self):
        mktemp = tempfile.TemporaryDirectory

        def checked_start(config, profile, unit, runner, launch, credential):
            self.assertTrue((runner / "_work").is_dir())
            self.assertEqual((runner / "runner-file").read_text(), "runner")
            self.assertIn("$CREDENTIALS_DIRECTORY/jit", launch.read_text())
            self.assertEqual(credential.read_text(), JIT + "\n")
            self.assertEqual(credential.stat().st_mode & 0o777, 0o600)

        self.systemd.start.side_effect = checked_start
        with patch("runner_pool.worker.tempfile.TemporaryDirectory",
                   side_effect=lambda **kwargs: mktemp(prefix=kwargs["prefix"], dir=self.temp.name)):
            self.assertEqual(self.worker.handle({"op": "start", "tag": TAG, "profile": "build", "jit": JIT}), {})
        credential = self.systemd.start.call_args.args[-1]
        self.assertFalse(credential.exists())
        self.assertTrue(self.lease.exists())

    def test_completion_refuses_to_remove_a_running_unit(self):
        self.lease.mkdir()
        self.systemd.show.return_value = ("active", "/agent")
        with self.assertRaises(RuntimeError):
            self.worker.finish(TAG)
        self.systemd.stop.assert_not_called()
        self.assertTrue(self.lease.exists())

    def test_retirement_preserves_a_runner_that_picked_up_a_job(self):
        self.lease.mkdir()
        self.systemd.show.return_value = ("active", "/agent")
        self.systemd.has_job.return_value = True
        with self.assertRaises(RuntimeError):
            self.worker.finish(TAG, retire=True)
        self.systemd.stop.assert_not_called()
        self.assertTrue(self.lease.exists())

    def test_idle_retirement_stops_the_unit_before_workspace_cleanup(self):
        self.lease.mkdir()
        self.systemd.show.side_effect = [("active", "/agent"), ("finished", "")]
        self.systemd.has_job.return_value = False
        self.systemd.stop.side_effect = lambda unit: self.assertTrue(self.lease.exists())
        self.worker.finish(TAG, retire=True)
        self.assertFalse(self.lease.exists())
        self.systemd.stop.assert_called_once_with(self.worker.unit(TAG))

    def test_reports_measured_memory_for_active_leases(self):
        self.lease.mkdir()
        self.systemd.show.return_value = ("active", "/agent")
        self.systemd.memory_mib.return_value = 256
        with patch("runner_pool.worker.Path.read_text", return_value="MemAvailable: 16384 kB\n"), \
                patch("runner_pool.worker.psi", return_value=0.0):
            snapshot = self.worker.status()
        self.assertEqual(snapshot["available_mib"], 16)
        self.assertEqual(snapshot["leases"], {TAG: "active"})
        self.assertEqual(snapshot["lease_memory_mib"], {TAG: 256})
        self.assertEqual(snapshot["profile_memory_mib"], {"build": 512})
