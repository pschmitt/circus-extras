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
