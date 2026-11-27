"""The helper of Aurelia games tells the core when the game itself has ended while `play` is still finishing (cloud sync)."""
import importlib.machinery
import importlib.util
import os
import unittest

HERE = os.path.dirname(__file__)


def helper():
    path = os.path.join(HERE, "..", "app", "bin", "couch-aurelia-game")
    loader = importlib.machinery.SourceFileLoader("couch_aurelia_game", path)
    module = importlib.util.module_from_spec(importlib.util.spec_from_loader("couch_aurelia_game", loader))
    loader.exec_module(module)
    return module


class Clock:
    def __init__(self):
        self.now = 0.0

    def __call__(self):
        return self.now


class EndWatchTest(unittest.TestCase):
    def setUp(self):
        self.clock = Clock()
        self.alive = False
        self.watch = helper().EndWatch(lambda: self.alive, self.clock)

    def step(self, seconds, alive):
        self.clock.now += seconds
        self.alive = alive
        return self.watch.poll()

    def test_nothing_reported_before_a_game_process_was_seen(self):
        for _ in range(10):
            self.assertFalse(self.step(1, False))

    def test_reported_once_after_the_processes_are_gone_for_a_while(self):
        self.assertFalse(self.step(1, True))
        self.assertFalse(self.step(1, False))
        self.assertFalse(self.step(2, False))
        self.assertTrue(self.step(1.5, False))
        self.assertFalse(self.step(5, False))

    def test_a_launcher_handing_over_does_not_trip_it(self):
        self.assertFalse(self.step(1, True))
        for _ in range(20):
            self.assertFalse(self.step(1, True))

    def test_a_short_gap_does_not_trip_it(self):
        self.step(1, True)
        self.assertFalse(self.step(1, False))
        self.assertFalse(self.step(1, True))
        self.assertFalse(self.step(1, False))
        self.assertFalse(self.step(2, False))


if __name__ == "__main__":
    unittest.main()
