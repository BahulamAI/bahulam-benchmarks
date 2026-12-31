import importlib.util
import json
from pathlib import Path
import unittest
import tempfile
ROOT = Path(__file__).resolve().parents[1]
def module(name, path):
    spec = importlib.util.spec_from_file_location(name, ROOT / path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod
h = module("harness", "vendor/benchmark/swe-bench/harness.py")
e = module("evaluator", "scripts/pilot-eval-check.py")
screen = module("screen", "screen.py")

class Evidence(unittest.TestCase):
    def test_retrieval_metadata_without_prompt_or_session_id(self):
        events = [{"type":"tool_call","tool":"search_code","call_id":"s","args":{"query":"SECRET"}},
                  {"type":"tool_result","tool":"search_code","call_id":"s","duration_ms":17,"success":True,"output":"SECRET"},
                  {"type":"tool_result","tool":"search_code","call_id":"s","duration_ms":17,"success":True},
                  {"type":"session_info","session_id":"SECRET"},
                  {"type":"complete","tools":1,"usage":{"input_tokens":20,"output_tokens":2},"cost_usd":0.002}]
        t = h.extract_telemetry("\n".join(map(json.dumps,events)),0)
        self.assertEqual(t["terminal_state"],"complete")
        self.assertEqual(t["retrieval"],[{"tool":"search_code","call_observed":True,"result_observed":True,"engine_argument":None,"duration_ms":17,"success":True}])
        self.assertIsNone(t["usage"]["reasoning_tokens"])
        self.assertIsNone(t["actual_engine"])
        self.assertNotIn("SECRET",json.dumps(t))
    def test_partial_timeout_and_error_complete(self):
        t = h.extract_telemetry(b'{"type":"tool_call","tool":"search_project_context","call_id":"x"}\n{',timed_out=True)
        self.assertEqual(t["terminal_state"],"timeout")
        self.assertEqual(t["invalid_jsonl_lines"],1)
        self.assertEqual(t["retrieval"][0]["result_observed"],False)
        self.assertIsNone(t["tools_emitted"])
        self.assertEqual(h.extract_telemetry('{"type":"error"}\n{"type":"complete"}',0)["terminal_state"],"error_event")
        self.assertEqual(h.extract_telemetry('',0)["terminal_state"],"incomplete")
    def test_report_missing_cache_and_zero_tool_rate(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp)/"raw.json"
            rows = [{"instance_id":"a","kepler":{"tools":1,"telemetry":{"tools_emitted":1,"terminal_state":"complete"}}},
                    {"instance_id":"b","kepler":{"tools":0,"telemetry":{"tools_emitted":0,"terminal_state":"complete"}}}]
            path.write_text(json.dumps({"results":rows}))
            r = screen.build_partial_report("model",Path(tmp),{}, {},path,"2026-12-31T00:00:00Z","2026-12-31T00:01:00Z")
            self.assertEqual(r["metrics"]["tool_call_emission_rate"],0.5)
            self.assertIsNone(r["metrics"]["cache_hit_pct"])
            self.assertIsNone(r["metrics"]["reasoning_token_ratio"])
            rows[1]["kepler"]["telemetry"]["tools_emitted"]=None
            path.write_text(json.dumps({"results":rows}))
            r=screen.build_partial_report("model",Path(tmp),{}, {},path,"2026-12-31T00:00:00Z","2026-12-31T00:01:00Z")
            self.assertIsNone(r["metrics"]["tool_call_emission_rate"])

    def test_evaluator_denominator_and_cost(self):
        patches = {str(i): "diff" if i<6 else "" for i in range(10)}
        groups = {"submitted":list(patches),"resolved":["0","1","2","3"],"unresolved":["4","5"],"empty_patch":["6","7","8","9"],"error":[]}
        report = {k+"_ids":v for k,v in groups.items()} | {k+"_instances":len(v) for k,v in groups.items()}
        r=e.score(patches,report,0.5)
        self.assertEqual(r["resolve_rate"],0.4)
        self.assertAlmostEqual(r["resolve_per_patch"],4/6)
        self.assertEqual(r["linear_full_300_cost_usd"],15)
        for bad in (None,-1,float("nan")):
            with self.assertRaises(ValueError): e.score(patches,report,bad)
        for bad in (dict(report,resolved_ids=["0","1","2","9"]), dict(report,submitted_ids=list(patches)[:-1]+["outside"]),dict(report,infra_failure_ids=["4"])):
            with self.assertRaises(ValueError): e.score(patches,bad,0.5)
if __name__ == "__main__":
    unittest.main(verbosity=2)
