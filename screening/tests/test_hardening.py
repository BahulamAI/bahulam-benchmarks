import importlib.util
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
import types
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("harness", ROOT / "vendor/benchmark/swe-bench/harness.py")
h = importlib.util.module_from_spec(spec)
spec.loader.exec_module(h)

def git(path, *args):
    return h._git(path, *args).stdout.decode().strip()

class Hardening(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name)
        self.repo = self.path / "repo"
        self.repo.mkdir()
        git(self.repo, "init")
        git(self.repo, "config", "user.name", "Fixture")
        git(self.repo, "config", "user.email", "fixture@example.invalid")
        for name in ("a", "b", "c", "test"):
            (self.repo / name).write_text("old\n")
        git(self.repo, "add", "-A")
        git(self.repo, "commit", "-m", "base")
        self.base = git(self.repo, "rev-parse", "HEAD")

    def test_cli_routes_local_with_selected_model(self):
        with patch.object(h.subprocess, "run", return_value=subprocess.CompletedProcess([], 0, stdout='{"type":"complete"}', stderr="")) as mock:
            row = h.run_kepler(self.repo, {"problem_statement": "test", "instance_id": "x"}, "model")
            self.assertTrue(row["success"])
            cmd = mock.call_args.args[0]
            self.assertIn("--local", cmd)
            self.assertEqual(cmd[cmd.index("-m") + 1], "model")

    def test_manifest_rejects_unknown_or_duplicate(self):
        manifest = self.path / "manifest.txt"
        rows = [{"instance_id": "a", "base_commit": self.base}]
        out = self.path / "out.json"
        argv = ["harness", "--instance-file", str(manifest), "--output", str(out)]
        for content in ("a\na\n", "unknown\n"):
            manifest.write_text(content)
            with patch.object(h, "load_dataset", return_value=rows), patch.object(sys, "argv", argv), patch.object(h, "run_instance") as mock:
                with self.assertRaises(SystemExit):
                    h.main()
                mock.assert_not_called()
            self.assertFalse(out.exists())

    def test_collect_all_edit_types(self):
        (self.repo / "a").write_text("committed\n")
        git(self.repo, "add", "a")
        git(self.repo, "commit", "-m", "agent commit")
        (self.repo / "b").write_text("staged\n")
        git(self.repo, "add", "b")
        (self.repo / "c").write_text("unstaged\n")
        (self.repo / "new").write_text("untracked\n")
        index = git(self.repo, "diff", "--cached")
        result = h.collect_patch(self.repo, self.base)
        for word in ("+committed", "+staged", "+unstaged", "+untracked"):
            self.assertIn(word, result)
        self.assertEqual(index, git(self.repo, "diff", "--cached"))

    def test_dataset_cache_removed_before_inference(self):
        raw = {"instance_id":"x", "repo":"a/b", "base_commit":self.base,
               "problem_statement":"issue", "patch":"gold", "test_patch":"hidden"}
        caches = []
        class FakeDataset:
            def select_columns(self, fields):
                return [{k: raw[k] for k in fields}]
        def load(*args, **kwargs):
            cache = Path(os.environ["HF_HOME"])
            self.assertTrue(cache.exists())
            caches.append(cache)
            (cache / "gold").write_text(raw["patch"])
            self.assertEqual(kwargs["cache_dir"], str(cache / "datasets"))
            return FakeDataset()
        with patch.dict(sys.modules, {"datasets":types.SimpleNamespace(load_dataset=load)}):
            rows = h.load_dataset("lite")
        self.assertEqual(set(rows[0]), set(h.INFERENCE_FIELDS))
        self.assertFalse(caches[0].exists())

    def test_held_out_patches_not_visible_to_inference(self):
        inst = {"instance_id": "demo", "repo": "a/b", "base_commit": self.base,
                "problem_statement": "issue", "test_patch": "secret tests",
                "patch": "gold solution", "FAIL_TO_PASS": ["hidden"], "test_cmd": "hidden"}
        def agent(repo, clean, *args, **kwargs):
            self.assertEqual(set(clean), set(h.INFERENCE_FIELDS))
            self.assertEqual((repo / "test").read_text(), "old\n")
            self.assertEqual(git(repo, "rev-parse", "HEAD"), self.base)
            (repo / "a").write_text("fixed\n")
            return {"success": True}
        with patch.object(h, "setup_repo", return_value=self.repo), patch.object(h, "run_kepler", side_effect=agent):
            row = h.run_instance(inst, "model")
        self.assertEqual(row["status"], "patched")
        self.assertNotIn("secret", row["model_patch"])
        self.assertIn("+fixed", row["model_patch"])

    def test_unique_checkout_and_failed_checkout_cleanup(self):
        actual = h._git
        def local_git(repo, *args, **kwargs):
            if args[:3] == ("remote", "add", "origin"):
                args = (*args[:3], self.repo.as_uri())
            return actual(repo, *args, **kwargs)
        (self.repo / "future-fix").write_text("future solution")
        git(self.repo, "add", "-A")
        git(self.repo, "commit", "-m", "future fix")
        future = git(self.repo, "rev-parse", "HEAD")
        with patch.object(h, "_git", side_effect=local_git), patch.object(h, "WORKDIR", self.path / "work"):
            inst = {"repo": "a/b", "base_commit": self.base}
            a, b = h.setup_repo(inst), h.setup_repo(inst)
            self.assertNotEqual(a, b)
            self.assertTrue(a.exists())
            self.assertFalse((a / "future-fix").exists())
            with self.assertRaises(subprocess.CalledProcessError): git(a, "cat-file", "-e", future)
            with self.assertRaises(subprocess.CalledProcessError):
                h.setup_repo(dict(inst, base_commit="0" * 40))
            self.assertEqual(set((self.path / "work").iterdir()), {a, b})

    def test_run_instance_cleanup_and_retry_boundary(self):
        inst = {"instance_id": "demo", "repo": "a/b", "base_commit": self.base, "problem_statement": "issue"}
        with patch.object(h, "setup_repo", side_effect=RuntimeError("checkout")):
            self.assertTrue(h.run_instance(inst, "model")["retryable"])
        with patch.object(h, "setup_repo", return_value=self.repo), patch.object(h, "run_kepler", side_effect=RuntimeError("dispatch")):
            self.assertFalse(h.run_instance(inst, "model")["retryable"])
        self.assertFalse(self.repo.exists())

    def test_atomic_failure_keeps_previous(self):
        out = self.path / "out.json"
        h.atomic_json(out, {"old": 1})
        with patch.object(h.os, "replace", side_effect=OSError("disk")):
            with self.assertRaises(OSError):
                h.atomic_json(out, {"new": 1})
        self.assertEqual(json.loads(out.read_text()), {"old": 1})
        self.assertEqual(list(self.path.glob(".out.json.*")), [])

    def test_resume_only_pre_dispatch_and_reject_mismatch(self):
        out = self.path / "out.json"
        rows = [{"instance_id": i, "base_commit": self.base} for i in ("a", "b", "c")]
        argv = ["harness", "--model", "m", "--output", str(out), "--skip-done"]
        def run(inst, *args):
            i = inst["instance_id"]
            return {"instance_id": i, "status": "error" if i != "c" else "patched", "retryable": i == "a"}
        with patch.object(h, "load_dataset", return_value=rows), patch.object(sys, "argv", argv), patch.object(h, "run_instance", side_effect=run):
            h.main()
        with patch.object(h, "load_dataset", return_value=rows), patch.object(sys, "argv", argv), patch.object(h, "run_instance", return_value={"instance_id": "a", "status": "patched"}) as mock:
            h.main()
            self.assertEqual(mock.call_count, 1)
        self.assertEqual(len(json.loads(out.read_text())["prior_attempts"]), 1)
        for kind in ("model", "scope", "duplicate"):
            d = json.loads(out.read_text())
            if kind == "model": d["provenance"]["model"] = "wrong"
            elif kind == "scope": d["results"][0]["instance_id"] = "outside"
            else: d["results"].append(d["results"][0])
            out.write_text(json.dumps(d))
            before = out.read_bytes()
            with patch.object(h, "load_dataset", return_value=rows), patch.object(sys, "argv", argv), patch.object(h, "run_instance") as mock:
                with self.assertRaises(SystemExit):
                    h.main()
                mock.assert_not_called()
            self.assertEqual(out.read_bytes(), before)
            # Reset valid fixture
            if kind == "model": d["provenance"]["model"] = "m"
            elif kind == "scope": d["results"][0]["instance_id"] = "a"
            else: d["results"].pop()
            out.write_text(json.dumps(d))

    def test_merge_complete_and_fail_closed(self):
        run = self.path / "test-run"
        for n in range(1, 6):
            shard = run / f"shard-{n}"
            shard.mkdir(parents=True)
            ids = (ROOT / "configs" / f"screening-300-shard{n}.txt").read_text().split()
            rows = [{"instance_id": i, "status": "no_changes", "model_patch": ""} for i in ids]
            prov = {"run_id": run.name, "shard_id": str(n), "model": "m", "provider": "label", "dataset": "lite", "cli_version": "0.2.13", "search_engine": "v2", "harness_sha256": "h", "manifest_sha256": str(n), "test_policy": "held-out-tests-v1"}
            for name, obj in (("predictions-raw.json", {"provenance": prov, "total": 60, "model": "m", "results": rows}), ("predictions.json", [{"instance_id": i, "model_patch": "", "model_name_or_path": "m"} for i in ids]), ("screening-report.json", {"run_id": run.name, "model": {"slug": "m"}, "metrics": {"instances_submitted": 60}})):
                (shard / name).write_text(json.dumps(obj))
        cmd = ["bash", str(ROOT / "scripts/merge-shards.sh"), str(run)]
        success = subprocess.run(cmd, capture_output=True, text=True)
        self.assertEqual(success.returncode, 0, success.stderr)
        merged = run / "predictions.json"
        self.assertEqual(len(json.loads(merged.read_text())), 300)
        before = merged.read_bytes()
        p = run / "shard-5/predictions.json"
        original = p.read_text()
        for rows in (json.loads(original)[:-1], [json.loads(original)[0]] * 60):
            p.write_text(json.dumps(rows))
            self.assertNotEqual(subprocess.run(cmd, capture_output=True).returncode, 0)
            self.assertEqual(merged.read_bytes(), before)
        p.write_text(original)
        raw = run / "shard-5/predictions-raw.json"
        d = json.loads(raw.read_text())
        d["provenance"]["provider"] = "different"
        raw.write_text(json.dumps(d))
        self.assertNotEqual(subprocess.run(cmd, capture_output=True).returncode, 0)
        self.assertEqual(merged.read_bytes(), before)

if __name__ == "__main__":
    unittest.main(verbosity=2)
