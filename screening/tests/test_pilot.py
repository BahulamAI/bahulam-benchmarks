"""Offline validation of the ten-instance pilot guard."""
import importlib.util
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("screen", ROOT / "screen.py")
screen = importlib.util.module_from_spec(spec)
spec.loader.exec_module(screen)
class Pilot(unittest.TestCase):
    def test_frozen_manifest_two_from_each_shard(self):
        ids = (ROOT / "configs/screening-v2-pilot10.txt").read_text().split()
        self.assertEqual(len(set(ids)), 10)
        self.assertEqual(len({i.split("__",1)[0] for i in ids}), 10)
        for n in range(1,6):
            shard = set((ROOT / "configs" / f"screening-300-shard{n}.txt").read_text().split())
            self.assertEqual(len(shard.intersection(ids)), 2)
    def test_pilot_guard(self):
        env = {"BENCHMARK_PILOT":"1","BENCHMARK_RUN_ID":"v2-pilot10","BENCHMARK_PROVIDER":"test","BAHULAM_SEARCH_ENGINE":"v2"}
        manifest = ROOT / "configs/screening-v2-pilot10.txt"
        with patch.dict(os.environ, env, clear=True), patch.object(screen,"INSTANCES_FILE",manifest), patch.object(screen,"_cli_version",return_value="0.2.13"), patch.object(screen,"HARNESS_PARALLEL",1):
            screen.validate_pilot()
            with patch.object(screen,"INSTANCES_FILE",ROOT/"configs/screening-300.txt"):
                with self.assertRaises(SystemExit): screen.validate_pilot()
            with patch.object(screen,"HARNESS_PARALLEL", 2):
                with self.assertRaises(SystemExit): screen.validate_pilot()
            with patch.dict(os.environ,{"SHARD_ID":"1"}):
                with self.assertRaises(SystemExit): screen.validate_pilot()
            with patch.dict(os.environ,{"BAHULAM_SEARCH_ENGINE":"v1"}):
                with self.assertRaises(SystemExit): screen.validate_pilot()
            with patch.object(screen,"_cli_version",return_value="0.2.12"):
                with self.assertRaises(SystemExit): screen.validate_pilot()
if __name__ == "__main__":
    unittest.main(verbosity=2)
