import unittest
from unittest.mock import Mock, call

from runner_pool.placement import Placement, place_job, resources_blocked


class PlacementTest(unittest.TestCase):
    def test_matching_idle_runner_is_consumed_before_hosts_are_checked(self):
        required = {"linux", "pool-build"}
        idle = {"small": {"linux", "pool-light"}, "build": required | {"x64"}}
        check = Mock(return_value=None)

        self.assertEqual(place_job(required, idle, ["host"], check), Placement("build", None, {}))
        self.assertEqual(idle, {"small": {"linux", "pool-light"}})
        check.assert_not_called()
        self.assertEqual(place_job(required, idle, ["host"], check), Placement(None, "host", {}))

    def test_first_fit_preserves_order_and_reports_hosts_that_were_blocked(self):
        check = Mock(side_effect=["available memory", None])
        result = place_job({"linux"}, {}, ["first", "second", "third"], check)
        self.assertEqual(result, Placement(None, "second", {"first": "available memory"}))
        self.assertEqual(check.call_args_list, [call("first"), call("second")])

    def test_all_candidates_may_be_blocked(self):
        check = Mock(side_effect=["host pressure", "disk budget"])
        result = place_job({"linux"}, {}, ["first", "second"], check)
        self.assertEqual(result, Placement(None, None, {"first": "host pressure", "second": "disk budget"}))


class ResourceGatesTest(unittest.TestCase):
    def setUp(self):
        self.metrics = {
            "reserved_memory_mib": 4096,
            "memory_budget_mib": 4096,
            "available_mib": 6144,
            "required_available_mib": 6144,
            "pressure": {"cpu_some": 55, "io_some": 35, "memory_full": 3},
            "pressure_limits": {"cpu_some": 55, "io_some": 35, "memory_full": 3},
            "disk_free_mib": 8192,
            "required_disk_mib": 8192,
        }

    def test_equal_limits_are_admissible(self):
        self.assertIsNone(resources_blocked(**self.metrics))

    def test_reports_first_failed_gate_in_documented_order(self):
        over_limit = {
            "reserved_memory_mib": 4097,
            "available_mib": 6143,
            "pressure": {"cpu_some": 56},
            "disk_free_mib": 8191,
        }
        for key, reason in (
            ("reserved_memory_mib", "runner memory budget"),
            ("available_mib", "available memory"),
            ("pressure", "host pressure"),
            ("disk_free_mib", "disk budget"),
        ):
            with self.subTest(key=key):
                self.assertEqual(resources_blocked(**(self.metrics | over_limit)), reason)
                del over_limit[key]

    def test_missing_or_nonfinite_required_pressure_blocks_admission(self):
        for cpu in ({}, {"cpu_some": float("nan")}, {"cpu_some": -1}):
            with self.subTest(cpu=cpu):
                pressure = {"io_some": 35, "memory_full": 3} | cpu
                self.assertEqual(resources_blocked(**(self.metrics | {"pressure": pressure})), "host pressure")
