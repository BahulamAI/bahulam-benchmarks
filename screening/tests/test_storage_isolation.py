import importlib.util
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch


ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location(
    "storage_harness", ROOT / "vendor/benchmark/swe-bench/harness.py")
harness = importlib.util.module_from_spec(spec)
spec.loader.exec_module(harness)


@unittest.skipUnless(sys.platform == "linux" and os.geteuid() == 0 and shutil.which("setpriv"),
                     "requires Linux root on an isolated runner and setpriv")
class StorageIsolation(unittest.TestCase):
    def test_privilege_drop_blocks_volume_and_preserves_checkout(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            root.chmod(0o755)
            volume, work = root / "data", root / "work"
            volume.mkdir(mode=0o700)
            work.mkdir()
            history = volume / "historical.txt"
            history.write_text("synthetic prior results")
            history.chmod(0o644)
            before = history.stat()
            with patch.object(harness, "VOLUME_ROOT", volume), patch.object(harness, "WORKDIR", work):
                identities = []
                for name in ("a", "b"):
                    repo, runtime = work / name, work / f"runtime-{name}"
                    repo.mkdir(mode=0o700)
                    runtime.mkdir(mode=0o700)
                    (repo / "answer.txt").write_text("original\n")
                    harness._git(repo, "init")
                    harness._git(repo, "add", "answer.txt")
                    harness._git(repo, "-c", "user.name=Fixture", "-c", "user.email=f@invalid",
                                 "-c", "commit.gpgSign=false", "commit", "-m", "base")
                    baseline = harness._git(repo, "rev-parse", "HEAD").stdout.decode().strip()
                    with patch.dict(os.environ, {"B0_TOKEN": "synthetic", "BENCHMARKS_GH_TOKEN": "synthetic-publisher"}):
                        isolation = harness.prepare_shard_identity(repo, runtime)
                    identities.append(isolation[2]["user"])
                    prefix, env, identity = isolation
                    self.assertNotIn("BENCHMARKS_GH_TOKEN", env)
                    command = (
                        'test "$(id -u)" -ne 0 && test "$(id -G)" = "$(id -g)" && '
                        'grep -q "^NoNewPrivs:.*1" /proc/self/status && '
                        'test "$(cat answer.txt)" = original && '
                        'printf "edited\\n" > answer.txt && grep -qx edited answer.txt && '
                        'touch "$HOME/cli-home" "$BAHULAM_HOME/cache" "$TMPDIR/test-temp" "$2" && '
                        '! ls "$1" >/dev/null 2>&1 && ! cat "$1/historical.txt" >/dev/null 2>&1 && '
                        '! (printf modified > "$1/historical.txt") 2>/dev/null'
                    )
                    subprocess.run(prefix + ["sh", "-c", command, "probe", str(volume),
                                             str(runtime / "receipt/marker")],
                                   cwd=repo, env=env, check=True, **identity)
                    self.assertIn("+edited", harness.collect_shard_patch(repo, baseline, isolation))
                self.assertNotEqual(*identities)
            self.assertEqual(history.read_text(), "synthetic prior results")
            self.assertEqual(history.stat().st_mtime_ns, before.st_mtime_ns)
            self.assertEqual(history.stat().st_mode, before.st_mode)
