"""Parking a smoke compositor must not move another nested desktop."""

import json
import subprocess
import unittest
from unittest.mock import patch

from smoke_nested_hyprland import Smoke


class ParkIsolationTests(unittest.TestCase):
    def park(self, pid):
        smoke = object.__new__(Smoke)
        smoke.host_env = {}
        smoke.compositor_pid = pid
        smoke._return_host_focus = lambda: None
        clients = [
            {"class": "aquamarine", "pid": 101, "address": "0xours"},
            {"class": "aquamarine", "pid": 202, "address": "0xother"},
            {"class": "editor", "pid": 101, "address": "0xeditor"},
        ]
        calls = []

        def run(args, **kwargs):
            calls.append(args)
            return subprocess.CompletedProcess(args, 0, json.dumps(clients), "")

        with patch("smoke_nested_hyprland.subprocess.run", side_effect=run):
            smoke._park()
        return [args[-1] for args in calls if "dispatch" in args]

    def test_only_the_owned_compositor_moves(self):
        dispatches = self.park(101)
        self.assertEqual(len(dispatches), 1)
        self.assertIn("address:0xours", dispatches[0])
        self.assertNotIn("0xother", dispatches[0])

    def test_unknown_pid_moves_nothing(self):
        self.assertEqual(self.park(None), [])

    def test_missing_owned_window_moves_nothing(self):
        self.assertEqual(self.park(303), [])


if __name__ == "__main__":
    unittest.main(verbosity=2)
