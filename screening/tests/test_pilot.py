"""Offline validation of the ten-instance pilot guard."""
import importlib.util
import json
import os
from pathlib import Path
import sys
import tempfile
import time
import unittest
from unittest.mock import patch
ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("screen", ROOT / "screen.py")
screen = importlib.util.module_from_spec(spec)
spec.loader.exec_module(screen)


def synthetic_instance(instance, *_):
    marker = Path(os.environ["PILOT_TEST_MARKERS"]) / instance["instance_id"]
    marker.write_text(str(os.getpid()))
    if not os.environ.get("PILOT_TEST_RESUME"):
        peer = marker.with_name("b" if marker.name == "a" else "a")
        deadline = time.monotonic() + 8
        while not peer.exists():
            if time.monotonic() >= deadline:
                raise RuntimeError("Second pilot process did not start")
            time.sleep(0.02)
    retryable = marker.name == "a" and not os.environ.get("PILOT_TEST_RESUME")
    return {"instance_id": marker.name, "status": "error" if retryable else "no_changes",
            "retryable": bool(retryable)}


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
                screen.validate_pilot()
            for parallel in (0, 3, 6):
                with self.subTest(parallel=parallel), patch.object(screen, "HARNESS_PARALLEL", parallel):
                    with self.assertRaisesRegex(SystemExit, "Pilot concurrency must be 1 or 2"):
                        screen.validate_pilot()
            with patch.dict(os.environ,{"SHARD_ID":"1"}):
                with self.assertRaises(SystemExit): screen.validate_pilot()
            with patch.dict(os.environ,{"BAHULAM_SEARCH_ENGINE":"v1"}):
                with self.assertRaises(SystemExit): screen.validate_pilot()
            with patch.object(screen,"_cli_version",return_value="0.2.12"):
                with self.assertRaises(SystemExit): screen.validate_pilot()

    def test_two_processes_preserve_checkpoint_and_retry_only_setup_failure(self):
        spec = importlib.util.spec_from_file_location(
            "pilot_harness", ROOT / "vendor/benchmark/swe-bench/harness.py")
        harness = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(harness)
        instances = [{"instance_id": i, "base_commit": "a" * 40} for i in ("a", "b")]
        with tempfile.TemporaryDirectory() as tmp:
            output = Path(tmp) / "checkpoint.json"
            args = ["harness", "--output", str(output), "--parallel", "2", "--skip-done"]
            env = {"PILOT_TEST_MARKERS": tmp, "BENCHMARK_PILOT": "1", "BAHULAM_SEARCH_ENGINE": "v2"}
            with (patch.dict(os.environ, env, clear=True), patch.object(sys, "argv", args),
                  patch.object(harness, "load_dataset", return_value=instances),
                  patch.object(harness, "run_instance", synthetic_instance)):
                harness.main()
                first = json.loads(output.read_text())
                a, b = (Path(tmp) / name for name in ("a", "b"))
                self.assertNotEqual(a.read_text(), b.read_text())
                self.assertEqual([(r["instance_id"], r["retryable"]) for r in first["results"]],
                                 [("a", True), ("b", False)])
                b.unlink()
                with patch.dict(os.environ, {"PILOT_TEST_RESUME": "1"}):
                    harness.main()
                self.assertFalse(b.exists(), "Terminal result was dispatched again")
                resumed = json.loads(output.read_text())
                self.assertEqual(resumed["provenance"], first["provenance"])
                self.assertEqual(resumed["prior_attempts"], [first["results"][0]])
                self.assertEqual(resumed["results"][1], first["results"][1])
                self.assertEqual([(r["instance_id"], r["retryable"]) for r in resumed["results"]],
                                 [("a", False), ("b", False)])
if __name__ == "__main__":
    unittest.main(verbosity=2)
