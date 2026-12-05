import unittest

from circus_extras.native_capacity import calculate


class NativeCapacityTest(unittest.TestCase):
    def test_counts_work_in_flight_and_two_slots_per_worker(self):
        workers = {"connected": 1}
        active = {"connected": 0, "launching": 950}
        self.assertEqual(calculate(5, workers, active, 1000, 4, 2), (1, 1))

    def test_slow_launch_still_counts_against_the_worker_cap(self):
        active = {"stalled-one": 0, "stalled-two": 0}
        self.assertEqual(calculate(8, {}, active, 1000, 2, 2), (0, 0))

    def test_bumped_builds_may_exceed_the_cap(self):
        # At the cap with every slot busy: only the bump starts a worker.
        workers = {"a": 0, "b": 0}
        active = {"a": 0, "b": 0}
        self.assertEqual(calculate(6, workers, active, 1000, 2, 2), (0, 0))
        self.assertEqual(calculate(6, workers, active, 1000, 2, 2, boosted=1), (0, 1))
        # Never more than BOOST_WORKERS beyond the cap.
        self.assertEqual(calculate(6, workers, active, 1000, 2, 2, boosted=9), (0, 2))
        active.update({"c": 0, "d": 0})
        self.assertEqual(calculate(6, workers, active, 1000, 2, 2, boosted=9), (0, 0))

    def test_a_free_slot_serves_the_bump_without_a_launch(self):
        self.assertEqual(calculate(1, {"a": 1}, {"a": 0}, 1000, 1, 2, boosted=1), (0, 0))
