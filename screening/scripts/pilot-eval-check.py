#!/usr/bin/env python3
"""Strict pilot evaluator admission and scoring; does not launch Docker itself."""
import argparse
import hashlib
import json
import math
from pathlib import Path

def require(ok, msg):
    if not ok:
        raise ValueError(msg)

def read(p):
    return json.loads(p.read_text())

def validate_inputs(run, manifest):
    ids = manifest.read_text().split()
    require(len(ids) == len(set(ids)) == 10, "expected frozen pilot manifest")
    expected = set(ids)
    raw = read(run / "predictions-raw.json")
    canon = read(run / "predictions.json")
    report = read(run / "screening-report.json")
    p = raw["provenance"]
    require(p["cli_version"] == "0.2.13" and p["search_engine"] == "v2" and p["dataset"] == "lite"
            and not p["shard_id"] and p.get("test_policy") == "held-out-tests-v1", "wrong pilot provenance")
    require(report["run_id"] == p["run_id"] and report["metrics"]["instances_submitted"] == 10,
            "report identity mismatch")
    for rows in (canon, raw["results"]):
        require(len(rows) == 10 and {r["instance_id"] for r in rows} == expected, "pilot scope mismatch")
    patches = {r["instance_id"]: r.get("model_patch") or "" for r in raw["results"]}
    require(all(r["model_name_or_path"] == p["model"] and r["model_patch"] == patches[r["instance_id"]]
                for r in canon), "raw/canonical disagreement")
    require(all(isinstance(v, str) for v in patches.values()), "invalid patch type")
    require(not any(r.get("retryable") is True for r in raw["results"]), "setup failure remains")
    return p, patches, hashlib.sha256((run / "predictions.json").read_bytes()).hexdigest()

def score(patches, report, cost):
    require(type(cost) in (float, int) and math.isfinite(cost) and cost >= 0, "explicit settled cost required")
    expected = set(patches)
    groups = {}
    # Official report IDs, not only totals; no-patch rows stay in denominator.
    for name in ("submitted", "resolved", "unresolved", "empty_patch", "error"):
        rows = report[name + "_ids"]
        require(isinstance(rows, list) and len(rows) == len(set(rows)) == report[name + "_instances"],
                f"invalid {name} counts")
        groups[name] = set(rows)
    require(groups["submitted"] == expected, "wrong evaluator scope")
    require(groups["empty_patch"] == {k for k, v in patches.items() if not v}, "empty patch mismatch")
    outcomes = [groups[k] for k in ("resolved","unresolved","empty_patch","error")]
    require(set.union(*outcomes) == expected and sum(map(len,outcomes)) == len(expected),
            "incomplete or overlapping evaluator outcomes")
    require(not groups["error"], "evaluator errors: no quality verdict")
    require(not report.get("infra_failure_ids") and not report.get("ambiguous_failure_ids"),
            "infrastructure/ambiguous failure: no quality verdict")
    resolved = len(groups["resolved"])
    patched = sum(bool(v) for v in patches.values())
    return {"submitted": len(expected), "resolved": resolved, "patched": patched,
            "resolve_rate": resolved / len(expected), "resolve_per_patch": resolved / patched if patched else None,
            "settled_cost_usd": cost, "cost_per_resolved_usd": cost / resolved if resolved else None,
            "linear_full_300_cost_usd": cost * 300 / len(expected),
            "verdict": "REVIEW_REQUIRED"}

if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--run-dir", required=True, type=Path)
    ap.add_argument("--official-report", type=Path)
    ap.add_argument("--settled-cost-usd", type=float)
    ap.add_argument("--prediction-sha256", help="Record before running the evaluator; required for scoring")
    a = ap.parse_args()
    try:
        p, patches, digest = validate_inputs(a.run_dir, Path(__file__).resolve().parent.parent / "configs/screening-v2-pilot10.txt")
        result = {"run_id": p["run_id"], "predictions_sha256": digest, "status": "input_validated"}
        if a.official_report:
            require(a.prediction_sha256 == digest, "prediction digest mismatch")
            result.update(score(patches, read(a.official_report), a.settled_cost_usd))
            result["status"] = "official_report_validated"
        print(json.dumps(result, indent=2))
    except (ValueError, KeyError, TypeError, OSError) as e:
        ap.exit(2, f"pilot evaluation rejected: {e}\n")
