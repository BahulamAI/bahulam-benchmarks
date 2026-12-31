#!/usr/bin/env python3
"""Fail closed before merging a complete, homogeneous 300-instance run."""
import json
import sys
from pathlib import Path

def require(condition, message):
    if not condition:
        raise ValueError(message)

def read(path):
    return json.loads(path.read_text())

def manifest(path):
    ids = [s.strip() for s in path.read_text().splitlines() if s.strip()]
    require(len(ids) == len(set(ids)), f"duplicate manifest IDs in {path}")
    return set(ids)

def validate(run, configs):
    full = manifest(configs / "screening-300.txt")
    require(len(full) == 300, "full manifest must contain 300 IDs")
    require({p.name for p in run.glob("shard-*") if p.is_dir() and p.name != "shard-partial"}
            == {f"shard-{n}" for n in range(1, 6)}, "expected five numbered shards")
    union = set()
    shared = None
    for n in range(1, 6):
        path = run / f"shard-{n}"
        expected = manifest(configs / f"screening-300-shard{n}.txt")
        require(len(expected) == 60 and not union & expected, f"invalid shard {n} manifest")
        union |= expected
        raw = read(path / "predictions-raw.json")
        canon = read(path / "predictions.json")
        report = read(path / "screening-report.json")
        p = raw["provenance"]
        require(p["shard_id"] == str(n) and p["run_id"] == run.name, f"shard {n} identity mismatch")
        require(p["dataset"] == "lite" and p["cli_version"] == "0.2.13" and p["search_engine"] == "v2",
                f"shard {n} release mismatch")
        require(p.get("test_policy") == "held-out-tests-v1", "non-blind shard")
        require(all(p.get(k) for k in ("provider", "model", "harness_sha256", "manifest_sha256", "test_policy")),
                f"shard {n} missing provenance")
        common = {k: v for k, v in p.items() if k not in ("shard_id", "manifest_sha256")}
        require(shared is None or common == shared, f"shard {n} inconsistent provenance")
        shared = common
        require(raw["model"] == p["model"] and raw["total"] == 60, f"shard {n} raw summary mismatch")
        require(report["run_id"] == p["run_id"] and report["model"]["slug"] == p["model"]
                and report["metrics"]["instances_submitted"] == 60, f"shard {n} report mismatch")
        rows = raw["results"]
        for entries in (rows, canon):
            ids = [r["instance_id"] for r in entries]
            require(len(ids) == 60 and set(ids) == expected, f"shard {n} coverage mismatch")
        require(not any(r.get("retryable") is True for r in rows), f"shard {n} unresolved setup errors")
        patches = {r["instance_id"]: r.get("model_patch") or "" for r in rows}
        require(all(r["model_name_or_path"] == p["model"] and r["model_patch"] == patches[r["instance_id"]]
                    for r in canon), f"shard {n} canonical/raw mismatch")
    require(union == full, "manifest union differs from full set")

if __name__ == "__main__":
    try:
        validate(Path(sys.argv[1]), Path(__file__).resolve().parent.parent / "configs")
    except (OSError, ValueError, KeyError, TypeError) as exc:
        sys.exit(f"[merge] validation failed: {exc}")
    print("[merge] validated all 300 instances across five shards")
