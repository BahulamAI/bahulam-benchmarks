#!/usr/bin/env python3
"""
SWE-bench Harness — run Kepler against SWE-bench instances and score results.

Usage:
    python harness.py --dataset lite --model deepseek/deepseek-chat-v3-0324
    python harness.py --dataset verified --model anthropic/claude-sonnet-4-20250514 --limit 10
    python harness.py --instance django__django-16527

Flow per instance:
    1. Clone repo at base_commit
    2. Keep evaluator test and reference patches hidden
    3. Run: kepler --headless -p "Fix: {problem_statement}"
    4. Collect file changes (git diff)
    5. Keep official tests on VM1
    6. Report patch generation, not official resolution
    7. Record results to benchmark/results/

Requires: pip install swebench datasets
"""

import argparse
import hashlib
import tempfile
import json
import os
import re
import secrets
import shutil
import stat
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path

RESULTS_DIR = Path(__file__).parent.parent / "results"
WORKDIR = Path("/tmp/kepler-swe-bench")
VOLUME_ROOT = Path("/data")


def numbered_shard():
    return os.environ.get("SHARD_ID") in {"1", "2", "3", "4", "5"}


def prepare_shard_identity(repo_dir, private_dir):
    """Keep the publisher privileged; give each attempt a non-reused UID."""
    volume = VOLUME_ROOT.lstat()
    if (os.geteuid() != 0 or not stat.S_ISDIR(volume.st_mode)
            or volume.st_uid != 0 or stat.S_IMODE(volume.st_mode) != 0o700):
        raise RuntimeError("Shard requires root and a private root-owned /data")
    setpriv = shutil.which("setpriv")
    if not setpriv:
        raise RuntimeError("Shard requires setpriv")

    # Retain the claims for this container's lifetime; surviving subprocesses
    # must not inherit access to the next attempt's private files.
    claims = WORKDIR / "identity-claims"
    claims.mkdir(mode=0o700, exist_ok=True)
    while True:
        uid = 100000 + secrets.randbelow(1000000)
        try:
            (claims / str(uid)).mkdir()
            break
        except FileExistsError:
            continue

    private_dir.chmod(0o711)
    env = {key: os.environ[key] for key in (
        "PATH", "LANG", "LC_ALL", "B0_TOKEN", "BAHULAM_GATEWAY_URL",
        "BAHULAM_RUNTIME_MODE", "BAHULAM_SEARCH_ENGINE", "LLM_GATEWAY",
        "TARANG_ENV",
    ) if key in os.environ}
    env.update(HOME=str(private_dir / "home"), BAHULAM_HOME=str(private_dir / "bahulam"),
               TMPDIR=str(private_dir / "tmp"), USER="benchmark", LOGNAME="benchmark",
               GIT_AUTHOR_NAME="Screening", GIT_AUTHOR_EMAIL="screening@bahulam.ai",
               GIT_COMMITTER_NAME="Screening", GIT_COMMITTER_EMAIL="screening@bahulam.ai")
    for name in ("home", "bahulam", "tmp", "receipt"):
        directory = private_dir / name
        directory.mkdir(mode=0o700)
        os.chown(directory, uid, uid)
    for root, dirs, files in os.walk(repo_dir):
        for name in dirs + files:
            os.chown(Path(root) / name, uid, uid, follow_symlinks=False)
    repo_dir.chmod(0o700)
    os.chown(repo_dir, uid, uid)
    prefix = [setpriv, "--no-new-privs", "--"]
    return prefix, env, {"user": uid, "group": uid, "extra_groups": [], "umask": 0o077}


INFERENCE_FIELDS = ("instance_id", "repo", "base_commit", "problem_statement")
TEST_POLICY = "held-out-tests-v1"

def inference_row(row):
    """Only issue and base revision data may cross the inference boundary."""
    return {key: row[key] for key in INFERENCE_FIELDS}

def load_dataset(dataset_name: str, limit: int = None):
    """Download gold-bearing dataset in a disposable cache, then discard it."""
    names = {"lite": "princeton-nlp/SWE-bench_Lite",
             "verified": "princeton-nlp/SWE-bench_Verified",
             "full": "princeton-nlp/SWE-bench"}
    with tempfile.TemporaryDirectory(prefix="benchmark-dataset-") as cache:
        keys = {"HF_HOME": cache, "HF_DATASETS_CACHE": cache + "/datasets",
                "HF_HUB_CACHE": cache + "/hub", "HUGGINGFACE_HUB_CACHE": cache + "/hub",
                "HF_ASSETS_CACHE": cache + "/assets", "HF_XET_CACHE": cache + "/xet"}
        old = {k: os.environ.get(k) for k in keys}
        try:
            os.environ.update(keys)
            from datasets import load_dataset
            ds = load_dataset(names[dataset_name], split="test", cache_dir=cache + "/datasets")
            safe = ds.select_columns(list(INFERENCE_FIELDS))
            instances = [inference_row(row) for row in safe]
            del safe, ds
        finally:
            for key, value in old.items():
                if value is None:
                    os.environ.pop(key, None)
                else:
                    os.environ[key] = value
    if limit:
        instances = instances[:limit]
    print(f"Loaded {len(instances)} sanitized instances from SWE-bench {dataset_name}", file=sys.stderr)
    return instances


def _git(repo_dir, *args, input=None, env=None, timeout=120):
    return subprocess.run(["git", *args], cwd=repo_dir, input=input,
                          capture_output=True, check=True, env=env, timeout=timeout)


def setup_repo(instance: dict) -> Path:
    """Each attempt gets an isolated checkout; fail closed on wrong revision."""
    repo, base = instance["repo"], instance["base_commit"]
    WORKDIR.mkdir(parents=True, exist_ok=True)
    repo_dir = Path(tempfile.mkdtemp(prefix="instance-", dir=WORKDIR))
    try:
        # No target fix or future history in the local object database.
        _git(repo_dir, "init")
        _git(repo_dir, "remote", "add", "origin", f"https://github.com/{repo}.git")
        _git(repo_dir, "fetch", "--depth=1", "--no-tags", "origin", base, timeout=300)
        _git(repo_dir, "checkout", "--detach", "FETCH_HEAD", timeout=120)
        _git(repo_dir, "remote", "remove", "origin")
        actual = _git(repo_dir, "rev-parse", "HEAD").stdout.decode().strip()
        if actual != base.lower():
            raise RuntimeError(f"checkout did not resolve to requested base {base}")
        return repo_dir
    except BaseException:
        shutil.rmtree(repo_dir, ignore_errors=True)
        raise



KEPLER_MAIN = Path(__file__).parent.parent.parent / "src" / "terminal" / "main.mjs"
RETRIEVAL_OBSERVER = Path(__file__).with_name("retrieval-observer.mjs").resolve()


def extract_telemetry(stdout, returncode=None, timed_out=False):
    """Capture safe JSONL metadata only; never publish tool arguments/output or prompts."""
    if isinstance(stdout, bytes):
        stdout = stdout.decode("utf-8", errors="replace")
    events = []
    invalid = 0
    for line in (stdout or "").splitlines():
        if not line.strip():
            continue
        try:
            event = json.loads(line)
            if not isinstance(event, dict):
                raise ValueError("not an event object")
            events.append(event)
        except (ValueError, TypeError):
            invalid += 1
    completed = [e for e in events if e.get("type") == "complete"]
    errors = [e for e in events if e.get("type") in ("error", "timeout", "cost_exceeded")]
    complete = completed[-1] if completed else {}
    usage = complete.get("usage") or {}
    if not isinstance(usage, dict):
        usage = {}
    def metric(obj, key):
        v = obj.get(key)
        return v if type(v) in (int, float) and v >= 0 and v < float("inf") else None
    tools = ("search_code", "search_project_context")
    calls, results = {}, {}
    uncorrelated = 0
    for e in events:
        if e.get("tool") not in tools:
            continue
        if e.get("type") not in ("tool_call", "tool_result"):
            continue
        cid = e.get("call_id")
        if not isinstance(cid, str) or not cid:
            uncorrelated += 1
            continue
        key = (e["tool"], cid)
        if e["type"] == "tool_call":
            args = e.get("args") or {}
            engine = args.get("engine") if isinstance(args, dict) else None
            calls[key] = engine if engine in ("v1", "v2") else None
        else:
            results[key] = {"duration_ms": metric(e, "duration_ms"),
                            "success": e.get("success") if type(e.get("success")) is bool else None}
    retrieval = []
    for key in sorted(calls.keys() | results.keys()):
        retrieval.append({"tool": key[0], "call_observed": key in calls,
                          "result_observed": key in results,
                          "engine_argument": calls.get(key),
                          **results.get(key, {"duration_ms": None, "success": None})})
    return {
        "terminal_state": "timeout" if timed_out else "error_event" if errors else
                          "complete" if len(completed) == 1 and returncode == 0 else "incomplete",
        "process_exit_code": returncode,
        "complete_events": len(completed),
        "error_events": len(errors),
        "invalid_jsonl_lines": invalid,
        "tools_emitted": metric(complete, "tools"),
        "turns": metric(complete, "turns"),
        "cli_reported_cost_usd": metric(complete, "cost_usd"),
        "usage": {k: metric(usage, k) for k in ("input_tokens", "output_tokens",
                    "cache_read", "cache_write", "reasoning_tokens")},
        "retrieval": retrieval,
        "uncorrelated_retrieval_events": uncorrelated,
        "text_context_receipts": sum(e.get("type") == "text_context_receipt" for e in events),
        "session_hashes": sorted({hashlib.sha256(e["session_id"].encode()).hexdigest()
             for e in events if e.get("type") == "session_info" and isinstance(e.get("session_id"), str)}),
        # Headless omits tool result content, actual provider and V2 route proof.
        "actual_provider": None, "actual_engine": None,
        "index_duration_ms": None, "retrieved_context_tokens": None,
    }


def read_retrieval_receipts(path: Path, telemetry: dict) -> dict:
    """Allowlist the child observer's output; never persist raw receipt text."""
    records = []
    status = "observation_incomplete"
    try:
        flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
        with os.fdopen(os.open(path, flags), "rb") as receipt:
            if not stat.S_ISREG(os.fstat(receipt.fileno()).st_mode):
                raise ValueError("Invalid receipt file")
            payload = receipt.read(256 * 1024 + 1)
        if len(payload) <= 256 * 1024:
            rows = json.loads(payload)
            for row in rows:
                if "call" not in row:
                    if row["status"] in ("v2_observed", "not_invoked", "retrieval_unverified"):
                        status = row["status"]
                    continue
                call = row["call"]
                snapshot = row["snapshot"]
                tokens = row["evidenceTokens"]
                if (type(call) is not int or call != len(records) + 1
                        or row["tool"] not in ("search_code", "search_project_context")
                        or row["engine"] not in (None, "v1", "v2")
                        or row["route"] not in (None, "code", "text")
                        or (snapshot is not None and not re.fullmatch(r"[a-f0-9]{40}|[a-f0-9]{64}", snapshot))
                        or row["status"] not in ("complete", "delivered", "partial", "empty", "budget_limited",
                                                 "unverified", "receipt_missing", "explicit_v1", "process_v1")
                        or (tokens is not None and (type(tokens) is not int or not 0 <= tokens <= 4096))):
                    raise ValueError("Invalid observer row")
                records.append({key: row[key] for key in
                                ("call", "tool", "engine", "route", "snapshot", "status", "evidenceTokens")})
    except (OSError, ValueError, KeyError, TypeError):
        records = []
        status = "observation_incomplete"

    calls = telemetry["retrieval"]
    if (any(call["engine_argument"] == "v1" for call in calls)
            or any(row["engine"] == "v1" for row in records)):
        status = "v1_override_or_default"
    elif (telemetry["terminal_state"] != "complete" or telemetry["uncorrelated_retrieval_events"]
          or len(calls) != len(records) or any(not call["call_observed"] or not call["result_observed"]
                                               or call["success"] is not True for call in calls)):
        status = "observation_incomplete"
    return {"status": status, "records": records}


def run_kepler(repo_dir: Path, instance: dict, model: str, timeout: int = 600, debug: bool = False,
               *, isolation=None) -> dict:
    """Run Kepler in headless mode on the instance."""
    if numbered_shard() and isolation is None:
        raise RuntimeError("Numbered shard inference requires OS isolation")
    problem = instance["problem_statement"]
    repo_abs = str(repo_dir.resolve())
    test_cmd = instance.get("test_cmd", "")
    test_hint = f"\n\nTest command for this repo: {test_cmd}" if test_cmd else ""
    instruction = (
        f"Fix the following issue in the code at {repo_abs}. "
        f"Use search_code to find the relevant file, read_file to understand the code, "
        f"then edit_file with ABSOLUTE paths to fix it. You MUST call edit_file.\n\n"
        f"After editing, run existing repository tests to verify your fix. "
        f"If tests fail, read the error, fix your code, and re-test.{test_hint}\n\n"
        f"{problem}"
    )

    # --local: run the agent loop in this container and call Bahulam Gateway
    # directly. Without it the CLI posts /api/execute to the cloud backend and
    # every parallel instance becomes an agent loop on prod.
    cmd = [
        "node", str(KEPLER_MAIN), "--headless", "--verbose", "--local",
        "--timeout", str(timeout),
        "-p", instruction,
    ]
    if model and model != "profile":
        cmd.extend(["-m", model])

    observe = os.environ.get("BENCHMARK_PILOT") == "1" or isolation is not None
    env = {**os.environ, "TARANG_ENV": os.environ.get("TARANG_ENV", "local")}
    receipt_dir = tempfile.TemporaryDirectory(prefix="benchmark-retrieval-") if observe and not isolation else None
    if observe:
        receipt_path = (Path(isolation[1]["TMPDIR"]).parent / "receipt" if isolation
                        else Path(receipt_dir.name)) / "metadata.json"
        if isolation:
            env = isolation[1].copy()
        env["BENCHMARK_RETRIEVAL_RECEIPT"] = str(receipt_path)
        cmd[1:1] = ["--import", RETRIEVAL_OBSERVER.as_uri()]
        if isolation:
            cmd = isolation[0] + cmd

    start = time.time()

    try:
        result = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            cwd=str(repo_dir),
            timeout=timeout,
            env=env,
            **(isolation[2] if isolation else {}),
        )
        duration = time.time() - start

        # Parse JSONL output
        events = []
        for line in result.stdout.strip().split("\n"):
            if line.strip():
                try:
                    event = json.loads(line)
                    if isinstance(event, dict):
                        events.append(event)
                except json.JSONDecodeError:
                    pass

        # Extract metrics from events
        complete_event = next((e for e in events if e.get("type") == "complete"), {})

        # Save debug output
        if debug and not observe:
            debug_dir = RESULTS_DIR / "debug"
            debug_dir.mkdir(parents=True, exist_ok=True)
            instance_id = instance["instance_id"].replace("/", "__")
            (debug_dir / f"{instance_id}_stdout.txt").write_text(result.stdout or "")
            (debug_dir / f"{instance_id}_stderr.txt").write_text(result.stderr or "")
            print(f"  [DEBUG] Saved to {debug_dir / instance_id}_*.txt", file=sys.stderr)

        evidence = extract_telemetry(result.stdout, result.returncode)
        if observe:
            evidence["retrieval_observer"] = read_retrieval_receipts(receipt_path, evidence)
        return {
            "success": evidence["terminal_state"] == "complete",
            "telemetry": evidence,
            "duration_s": round(duration, 1),
            "cost_usd": complete_event.get("cost_usd", 0),
            "tools": complete_event.get("tools", 0),
            "tool_breakdown": complete_event.get("tool_breakdown", {}),
            "sub_agents": complete_event.get("sub_agents", []),
            "stagnation_triggers": complete_event.get("stagnation_triggers", 0),
            "usage": complete_event.get("usage", {}),
            "events": events,
            "stderr": result.stderr[-500:] if result.stderr else "",
        }
    except subprocess.TimeoutExpired as exc:
        evidence = extract_telemetry(exc.stdout, timed_out=True)
        if observe:
            evidence["retrieval_observer"] = read_retrieval_receipts(receipt_path, evidence)
        return {
            "telemetry": evidence,
            "success": False,
            "duration_s": timeout,
            "cost_usd": 0,
            "tools": 0,
            "events": [],
            "stderr": "Timeout",
        }
    except Exception as e:
        return {
            "telemetry": extract_telemetry(None),
            "success": False,
            "duration_s": time.time() - start,
            "cost_usd": 0,
            "tools": 0,
            "events": [],
            "stderr": str(e),
        }
    finally:
        if receipt_dir:
            receipt_dir.cleanup()


def collect_patch(repo_dir: Path, baseline: str) -> str:
    """Snapshot final working tree using a temporary index; include staged/new/committed edits."""
    with tempfile.TemporaryDirectory(prefix="bahulam-index-") as tmp:
        index = Path(tmp) / "index"
        # Seed from actual index, so already-staged files ignored by repo rules survive.
        actual = Path(_git(repo_dir, "rev-parse", "--git-path", "index").stdout.decode().strip())
        if not actual.is_absolute():
            actual = repo_dir / actual
        if actual.exists():
            shutil.copyfile(actual, index)
        env = dict(os.environ, GIT_INDEX_FILE=str(index))
        if not index.exists():
            _git(repo_dir, "read-tree", "HEAD", env=env)
        _git(repo_dir, "add", "-A", env=env)
        return _git(repo_dir, "diff", "--cached", "--binary", "--no-ext-diff",
                    baseline, "--", env=env).stdout.decode("utf-8")


def collect_shard_patch(repo_dir, baseline, isolation):
    # The agent can change Git config, attributes, or the index. Never run Git
    # against that working tree as the privileged publisher after inference.
    prefix, env, identity = isolation
    script = ("import pathlib, runpy, sys; "
              "collect = runpy.run_path(sys.argv[1])['collect_patch']; "
              "sys.stdout.buffer.write(collect(pathlib.Path(sys.argv[2]), sys.argv[3]).encode('utf-8'))")
    return subprocess.run(
        prefix + [sys.executable, "-I", "-c", script, str(Path(__file__).resolve()), str(repo_dir), baseline],
        env={key: value for key, value in env.items() if key != "B0_TOKEN"},
        cwd=repo_dir, capture_output=True, check=True, timeout=300, **identity,
    ).stdout.decode("utf-8")


def run_tests(repo_dir: Path, instance: dict) -> dict:
    """Run the test suite to verify the fix."""
    # Use FAIL_TO_PASS tests from SWE-bench — these are the tests that should pass after fix
    fail_to_pass = instance.get("FAIL_TO_PASS", "")
    if isinstance(fail_to_pass, str):
        try:
            import json as _json
            fail_to_pass = _json.loads(fail_to_pass)
        except Exception:
            fail_to_pass = []

    repo = instance.get("repo", "")

    # Django uses its own test runner
    if "django" in repo:
        if fail_to_pass:
            # Extract specific test labels from "test_name (module.path.TestClass)"
            test_labels = []
            for t in fail_to_pass:
                if "(" in t:
                    # "test_foo (bar.tests.BazTests)" → "bar.tests.BazTests.test_foo"
                    test_name = t.split("(")[0].strip()
                    module = t.split("(")[1].rstrip(")").strip()
                    test_labels.append(f"{module}.{test_name}")
                else:
                    test_labels.append(t)
            test_cmd = f"python tests/runtests.py {' '.join(test_labels)}"
        else:
            test_cmd = "python tests/runtests.py"
    else:
        test_cmd = instance.get("test_cmd", "")
        if not test_cmd:
            if (repo_dir / "setup.py").exists():
                test_cmd = "python -m pytest -x --timeout=60"
            elif (repo_dir / "package.json").exists():
                test_cmd = "npm test"
            else:
                test_cmd = "python -m pytest -x --timeout=60"

    print(f"  Test cmd: {test_cmd[:80]}", file=sys.stderr)

    try:
        # Ensure the repo's code is used, not system-installed packages
        test_env = {**os.environ, "PYTHONPATH": str(repo_dir)}
        result = subprocess.run(
            test_cmd,
            shell=True,
            capture_output=True,
            text=True,
            cwd=str(repo_dir),
            timeout=120,
            env=test_env,
        )

        passed = result.returncode == 0
        test_out = (result.stderr or result.stdout or "")[-1000:]
        if not passed:
            print(f"  Test output: {test_out[-200:]}", file=sys.stderr)
        return {
            "passed": passed,
            "exit_code": result.returncode,
            "stdout": result.stdout[-1000:] if result.stdout else "",
            "stderr": result.stderr[-1000:] if result.stderr else "",
        }
    except subprocess.TimeoutExpired:
        return {"passed": False, "exit_code": -1, "stdout": "", "stderr": "Test timeout"}
    except Exception as e:
        return {"passed": False, "exit_code": -1, "stdout": "", "stderr": str(e)}


def run_instance(instance: dict, model: str, timeout: int = 600, debug: bool = False) -> dict:
    """Run a single SWE-bench instance end-to-end."""
    instance_id = instance["instance_id"]
    print(f"\n{'='*60}", file=sys.stderr)
    print(f"Instance: {instance_id}", file=sys.stderr)
    print(f"{'='*60}", file=sys.stderr)

    result = {
        "instance_id": instance_id,
        "repo": instance["repo"],
        "model": model,
        "timestamp": datetime.now().isoformat(),
    }

    repo_dir = None
    runtime_dir = None
    dispatched = False
    try:
        repo_dir = setup_repo(instance)
        baseline = _git(repo_dir, "rev-parse", "HEAD").stdout.decode().strip()
        if baseline != instance["base_commit"].lower():
            raise RuntimeError("Inference checkout does not match base")
        isolation = None
        if numbered_shard():
            runtime_dir = tempfile.TemporaryDirectory(prefix="runtime-", dir=WORKDIR)
            isolation = prepare_shard_identity(repo_dir, Path(runtime_dir.name))
        dispatched = True
        options = {"isolation": isolation} if isolation else {}
        kepler_result = run_kepler(repo_dir, inference_row(instance), model, timeout, debug=debug, **options)
        result["kepler"] = {k: kepler_result.get(k, default) for k, default in {
            "success": False, "duration_s": 0, "cost_usd": 0, "tools": 0,
            "tool_breakdown": {}, "sub_agents": [], "stagnation_triggers": 0, "usage": {},
            "telemetry": None
        }.items()}
        if not kepler_result["success"]:
            result.update(status="bahulam_failed", error=kepler_result.get("stderr", "")[:200],
                          retryable=False)
            return result
        model_patch = (collect_shard_patch(repo_dir, baseline, isolation) if isolation
                       else collect_patch(repo_dir, baseline))
        result.update(model_patch=model_patch, patch_lines=len(model_patch.splitlines()),
                      status="patched" if model_patch.strip() else "no_changes", retryable=False)
        return result
    except Exception as exc:
        # Only pre-dispatch infrastructure failures are automatically eligible for retry.
        result.update(status="error", error=str(exc)[:500], retryable=not dispatched)
        return result
    finally:
        if repo_dir:
            shutil.rmtree(repo_dir, ignore_errors=True)
        if runtime_dir:
            runtime_dir.cleanup()


def normalize_result(result: dict) -> dict:
    """Migrate pre-Kepler result entries when resuming an existing output file."""
    if "kepler" not in result and "orca" in result:
        result["kepler"] = result.pop("orca")
    if result.get("status") in ("orca_failed", "kepler_failed"):
        result["status"] = "bahulam_failed"
    if result.get("error") == "Orca made no file changes":
        result["error"] = "Kepler made no file changes"
    return result


def summarize_results(results: list[dict]) -> tuple[int, int, int]:
    passed = sum(result.get("status") == "patched" for result in results)
    errors = sum(
        result.get("status") in ("error", "bahulam_failed", "kepler_failed", "no_changes")
        for result in results
    )
    failed = len(results) - passed - errors
    return passed, failed, errors


def result_cost(result: dict) -> float:
    return result.get("kepler", {}).get("cost_usd", 0)


def atomic_json(path, payload):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    try:
        with os.fdopen(fd, "w") as f:
            json.dump(payload, f, indent=2)
            f.flush()
            os.fsync(f.fileno())
        os.replace(temporary, path)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def provenance(args, instances):
    cli_path = KEPLER_MAIN.parents[2] / "package.json"
    cli_version = json.loads(cli_path.read_text())["version"] if cli_path.is_file() else "unavailable"
    dataset_identity = [(i["instance_id"], i.get("base_commit")) for i in instances]
    return {
        "run_id": os.environ.get("BENCHMARK_RUN_ID", ""),
        "shard_id": os.environ.get("SHARD_ID", ""),
        "dataset": args.dataset,
        "model": args.model,
        "provider": os.environ.get("BENCHMARK_PROVIDER", ""),
        "cli_version": cli_version,
        "harness_sha256": hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),
        "retrieval_observer_sha256": hashlib.sha256(RETRIEVAL_OBSERVER.read_bytes()).hexdigest(),
        "manifest_sha256": hashlib.sha256(json.dumps(sorted(dataset_identity)).encode()).hexdigest(),
        "timeout_s": args.timeout,
        "search_engine": os.environ.get("BAHULAM_SEARCH_ENGINE", "v2"),
        "test_policy": TEST_POLICY,
    }


def main():
    parser = argparse.ArgumentParser(description="Kepler SWE-bench Harness")
    parser.add_argument("--dataset", default="lite", choices=["lite", "verified", "full"])
    parser.add_argument("--model", default="deepseek/deepseek-chat-v3-0324")
    parser.add_argument("--limit", type=int)
    parser.add_argument("--instance")
    parser.add_argument("--instance-file")
    parser.add_argument("--timeout", type=int, default=600)
    parser.add_argument("--output")
    parser.add_argument("--parallel", type=int, default=1)
    parser.add_argument("--debug", action="store_true")
    parser.add_argument("--skip-done", action="store_true")
    args = parser.parse_args()
    if args.parallel < 1 or args.timeout < 1:
        parser.error("parallel and timeout must be positive")
    instances = load_dataset(args.dataset, args.limit)
    if args.instance:
        instances = [i for i in instances if i["instance_id"] == args.instance]
        if not instances:
            parser.error("instance not found")
    if args.instance_file:
        requested = [line.strip() for line in Path(args.instance_file).read_text().splitlines() if line.strip()]
        if len(requested) != len(set(requested)):
            parser.error("duplicate instance IDs in manifest")
        instances = [i for i in instances if i["instance_id"] in set(requested)]
        if {i["instance_id"] for i in instances} != set(requested):
            parser.error("manifest does not match dataset")
    ids = [i["instance_id"] for i in instances]
    if not ids or len(ids) != len(set(ids)):
        parser.error("empty or duplicate dataset selection")
    identity = provenance(args, instances)
    if identity["shard_id"] and not all(identity[k] for k in ("run_id", "provider")):
        parser.error("sharded runs require BENCHMARK_RUN_ID and BENCHMARK_PROVIDER")
    if identity["shard_id"] and (identity["cli_version"] != "0.2.13"
                                 or identity["search_engine"] != "v2"):
        parser.error("sharded runs require CLI 0.2.13 and V2")
    output = Path(args.output or RESULTS_DIR / f"{args.model.replace('/', '_')}_{args.dataset}.json")
    results = {}
    attempts = []
    if output.exists():
        if not args.skip_done:
            parser.error("output already exists; use a new run or validated --skip-done")
        try:
            existing = json.loads(output.read_text())
            if existing.get("provenance") != identity:
                raise ValueError("checkpoint provenance mismatch")
            old = existing["results"]
            old_ids = [r["instance_id"] for r in old]
            if len(old_ids) != len(set(old_ids)) or not set(old_ids) <= set(ids):
                raise ValueError("checkpoint scope mismatch")
            attempts = existing.get("prior_attempts", [])
            for row in old:
                row = normalize_result(row)
                if row.get("status") == "error" and row.get("retryable") is True:
                    attempts.append(row)
                else:
                    results[row["instance_id"]] = row
        except (ValueError, KeyError, TypeError, OSError) as exc:
            parser.error(f"checkpoint rejected without overwrite: {exc}")
    def save():
        rows = [results[i] for i in ids if i in results]
        passed, failed, errors = summarize_results(rows)
        total = len(rows)
        # Retain prior retry attempts for accounting; never silently discard them.
        cost = sum(result_cost(r) for r in rows + attempts)
        atomic_json(output, {
            "benchmark": f"swe-bench-{args.dataset}", "model": args.model,
            "timestamp": datetime.now().isoformat(), "provenance": identity,
            "total": total, "passed": passed, "failed": failed, "errors": errors,
            "pass_rate": round(100 * passed / total, 1) if total else 0,
            "total_cost_usd": round(cost, 6), "avg_cost_usd": round(cost / total, 6) if total else 0,
            "prior_attempts": attempts, "results": rows,
        })
    pending = [i for i in instances if i["instance_id"] not in results]
    def receive(instance, row):
        if row.get("instance_id") != instance["instance_id"]:
            raise RuntimeError("worker returned wrong instance ID")
        results[row["instance_id"]] = row
        save()
        print(f"[{len(results)}/{len(ids)}] {row['instance_id']} ({row.get('status')})", file=sys.stderr)
    if args.parallel > 1:
        from concurrent.futures import ProcessPoolExecutor, as_completed
        with ProcessPoolExecutor(max_workers=args.parallel) as executor:
            futures = {executor.submit(run_instance, inst, args.model, args.timeout, args.debug): inst for inst in pending}
            for future in as_completed(futures):
                inst = futures[future]
                # A process failure may have dispatched inference: never automatically retry.
                try:
                    row = future.result()
                except Exception as exc:
                    row = {"instance_id": inst["instance_id"], "status": "error", "error": str(exc)[:500], "retryable": False}
                receive(inst, row)
    else:
        for inst in pending:
            receive(inst, run_instance(inst, args.model, args.timeout, args.debug))
    save()
    print(f"Results saved to {output}", file=sys.stderr)


if __name__ == "__main__":
    main()
