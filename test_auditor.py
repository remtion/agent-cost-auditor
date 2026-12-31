#!/usr/bin/env python3
"""Unit tests for Agent Cost Auditor (stdlib unittest only).

Run:  python3 -m unittest -v test_auditor
"""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

import auditor  # noqa: E402

FIX = os.path.join(HERE, "fixtures")


def analyze_fixture(name, **kwargs):
    pricing = auditor.load_pricing(None)
    raw, stats, warns = auditor.load_jsonl(os.path.join(FIX, name))
    return auditor.analyze(raw, pricing, input_stats=stats, warnings=warns, **kwargs)


class TestSyntheticFixture(unittest.TestCase):
    """Synthetic 18-run fixture covering all five waste categories."""

    @classmethod
    def setUpClass(cls):
        cls.report = analyze_fixture("sample_runs.jsonl")

    def test_summary_totals(self):
        s = self.report["summary"]
        self.assertEqual(s["runs"], 18)
        self.assertEqual(s["success_runs"], 13)
        self.assertEqual(s["failure_runs"], 3)
        self.assertEqual(s["canceled_runs"], 1)
        self.assertEqual(s["running_runs"], 1)
        self.assertAlmostEqual(s["total_cost_usd"], 16.815, places=4)
        self.assertAlmostEqual(s["total_input_tokens"], 1_300_000.0, places=1)
        self.assertAlmostEqual(s["total_output_tokens"], 121_000.0, places=1)
        self.assertEqual(s["total_tool_calls"], 29)
        self.assertEqual(s["total_duplicate_tool_calls"], 3)

    def test_period_and_monthly_projection(self):
        p = self.report["period"]
        self.assertEqual(p["start"], "2026-01-01T00:00:00Z")
        self.assertEqual(p["end"], "2026-01-31T00:00:00Z")
        self.assertAlmostEqual(p["days"], 30.0, places=3)
        self.assertAlmostEqual(p["monthly_factor"], 1.0, places=6)
        self.assertAlmostEqual(self.report["summary"]["monthly_projected_cost_usd"], 16.815, places=4)

    def test_cost_computed_from_pricing_and_given_cost(self):
        raw, stats, warns = auditor.load_jsonl(os.path.join(FIX, "sample_runs.jsonl"))
        pricing = auditor.load_pricing(None)
        rep = auditor.analyze(raw, pricing)
        # r14: 1,000,000 in * $3/M + 100,000 out * $15/M = $3.0 + $1.5 = $4.50
        # r15: unknown model falls back to default price: 200k*3/M + 20k*15/M = $0.60 + $0.30 = $0.90
        # r16: deterministic_eligible: 100k*3/M + 1k*15/M = $0.30 + $0.015 = $0.315
        self.assertAlmostEqual(rep["summary"]["total_cost_usd"], 16.815, places=6)
        # explicit cost_usd must win over token math (r01 has cost 1.0, no tokens)
        self.assertAlmostEqual(rep["categories"]["deterministic_script"]["no_op_cost_usd"], 3.315, places=6)

    def test_duplicate_output_detection(self):
        dw = self.report["categories"]["duplicate_work"]
        self.assertEqual(dw["duplicate_output_group_count"], 1)
        self.assertEqual(dw["duplicate_output_runs"], 2)
        self.assertAlmostEqual(dw["duplicate_output_cost_usd"], 2.0, places=6)
        g = dw["duplicate_output_groups"][0]
        self.assertEqual(g["task"], "t-scan")
        self.assertEqual(g["runs"], 3)
        self.assertEqual(g["duplicate_runs"], 2)
        # same fingerprint on a different task must NOT be grouped
        self.assertNotIn("t-other", [x["task"] for x in dw["duplicate_output_groups"]])

    def test_duplicate_tool_calls(self):
        dw = self.report["categories"]["duplicate_work"]
        self.assertEqual(dw["duplicate_tool_calls"], 3)
        self.assertEqual(dw["total_tool_calls"], 29)
        self.assertAlmostEqual(dw["duplicate_tool_call_share"], 3 / 29, places=5)
        avg = 16.815 / 29
        self.assertAlmostEqual(dw["avg_cost_per_priced_tool_call_usd"], avg, places=5)
        self.assertAlmostEqual(dw["estimated_call_dedupe_savings_usd"], 3 * avg * 0.5, places=5)

    def test_failures(self):
        fl = self.report["categories"]["failures"]
        self.assertEqual(fl["failure_runs"], 3)
        self.assertEqual(fl["by_status"]["failed"]["runs"], 1)
        self.assertEqual(fl["by_status"]["error"]["runs"], 1)
        self.assertEqual(fl["by_status"]["timeout"]["runs"], 1)
        self.assertAlmostEqual(fl["failure_cost_usd"], 1.5, places=6)
        self.assertAlmostEqual(fl["savings_usd"], 1.5, places=6)
        # canceled run is reported separately, never counted as failure savings
        self.assertEqual(fl["canceled_runs"], 1)
        self.assertAlmostEqual(fl["canceled_cost_usd"], 0.5, places=6)

    def test_deterministic_script(self):
        dt = self.report["categories"]["deterministic_script"]
        self.assertEqual(dt["no_op_runs"], 5)
        self.assertAlmostEqual(dt["no_op_cost_usd"], 3.315, places=6)
        self.assertAlmostEqual(dt["savings_usd"], 3.315, places=6)
        gates = {g["gate"]: g for g in dt["by_gate"]}
        self.assertEqual(gates["check.sh"]["runs"], 2)
        self.assertEqual(gates["check.sh"]["no_op_runs"], 2)
        self.assertEqual(gates["none"]["no_op_runs"], 3)
        self.assertAlmostEqual(gates["none"]["no_op_cost_usd"], 1.515, places=6)
        # top no-op task is the check.sh-gated one (0.9 + 0.9)
        self.assertEqual(dt["top_noop_tasks"][0]["task"], "t-watch")
        self.assertAlmostEqual(dt["top_noop_tasks"][0]["no_op_cost_usd"], 1.8, places=6)

    def test_breakdown_by_agent_and_model(self):
        agents = {a["key"]: a for a in self.report["categories"]["breakdown_by_agent"]}
        self.assertEqual(set(agents), {"scanner", "other", "reporter", "coder", "poller", "watcher", "researcher"})
        self.assertEqual(agents["scanner"]["runs"], 3)
        self.assertEqual(agents["scanner"]["no_op_runs"], 0)
        self.assertEqual(agents["poller"]["no_op_runs"], 3)  # 2 no_op + 1 deterministic_eligible
        self.assertEqual(agents["coder"]["failed_runs"], 3)
        self.assertEqual(agents["coder"]["canceled_runs"], 1)
        self.assertEqual(agents["researcher"]["runs_with_measured_tokens"], 3)
        models = {m["key"]: m for m in self.report["categories"]["breakdown_by_model"]}
        self.assertIn("model-a", models)
        self.assertIn("model-b", models)
        self.assertIn("unknown-model", models)
        self.assertAlmostEqual(models["model-a"]["input_tokens"], 1_100_000.0, places=1)

    def test_top_fixes_ranked_and_well_formed(self):
        fixes = self.report["top_fixes"]
        self.assertGreaterEqual(len(fixes), 5)
        vals = [f["monthly_savings_usd"] for f in fixes]
        self.assertEqual(vals, sorted(vals, reverse=True))
        self.assertEqual([f["rank"] for f in fixes], list(range(1, len(fixes) + 1)))
        cats = {f["category"] for f in fixes}
        self.assertEqual(cats, {"duplicate_work", "failures", "deterministic_script"})
        # highest single fix = duplicate output cache for t-scan ($2.0)
        self.assertIn("t-scan", fixes[0]["title"])
        self.assertAlmostEqual(fixes[0]["monthly_savings_usd"], 2.0, places=6)
        # every fix carries evidence, confidence, an action and a target
        for f in fixes:
            for k in ("category", "title", "target", "action", "evidence", "confidence"):
                self.assertIn(k, f)
                self.assertTrue(f[k] not in (None, "", {}), msg=f"fix field {k} empty")

    def test_criterion_threshold_met(self):
        c = self.report["criterion"]
        self.assertTrue(c["meets_threshold"])
        self.assertEqual(c["threshold"], 0.10)
        expected_total = self.report["summary"]["monthly_projected_savings_by_category_usd"]
        expected = min(sum(expected_total.values()), 16.815)
        self.assertAlmostEqual(c["monthly_savings_usd"], expected, places=5)
        self.assertAlmostEqual(c["value"], expected / 16.815, places=5)
        self.assertGreater(c["value"], 0.10)

    def test_assumptions_recorded(self):
        a = self.report["assumptions"]
        self.assertEqual(a["currency"], "USD")
        self.assertIn("default", a["models"])
        self.assertEqual(a["assumptions"]["threshold_savings_pct"], 0.10)
        self.assertEqual(a["assumptions"]["duplicate_call_recoverable_fraction"], 0.5)

    def test_markdown_and_terminal_render(self):
        md = auditor.render_markdown(self.report)
        self.assertIn("# Agent Cost Audit Report", md)
        self.assertIn("Top fixes to run first", md)
        self.assertIn("Duplicate work", md)
        term = auditor.render_terminal(self.report)
        self.assertIn("AGENT COST AUDITOR", term)
        self.assertIn("MET", term)

    def test_report_is_strict_json(self):
        json.dumps(self.report, allow_nan=False)


class TestEdgeCases(unittest.TestCase):
    def test_empty_log(self):
        r = analyze_fixture("edge_empty.jsonl")
        self.assertEqual(r["summary"]["runs"], 0)
        self.assertEqual(r["summary"]["total_cost_usd"], 0.0)
        self.assertEqual(r["summary"]["monthly_projected_savings_usd"], 0.0)
        self.assertFalse(r["criterion"]["meets_threshold"])
        self.assertTrue(r["data_quality"]["warnings"])
        self.assertEqual(r["top_fixes"], [])
        json.dumps(r, allow_nan=False)

    def test_malformed_lines_skipped(self):
        r = analyze_fixture("edge_malformed.jsonl")
        self.assertEqual(r["data_quality"]["malformed_lines"], 2)
        self.assertEqual(r["data_quality"]["valid_runs"], 2)
        self.assertEqual(r["summary"]["runs"], 2)
        self.assertTrue(any("malformed" in w for w in r["data_quality"]["warnings"]))
        self.assertAlmostEqual(r["categories"]["failures"]["failure_cost_usd"], 0.5, places=6)

    def test_zero_failures(self):
        r = analyze_fixture("edge_no_failures.jsonl")
        fl = r["categories"]["failures"]
        self.assertEqual(fl["failure_runs"], 0)
        self.assertEqual(fl["failure_cost_usd"], 0.0)
        self.assertEqual(fl["savings_usd"], 0.0)
        for s in ("failed", "error", "timeout"):
            self.assertEqual(fl["by_status"][s]["runs"], 0)
        self.assertEqual(r["summary"]["failure_runs"], 0)

    def test_clean_expensive_log_below_threshold(self):
        r = analyze_fixture("edge_clean_expensive.jsonl")
        self.assertEqual(r["summary"]["runs"], 2)
        self.assertAlmostEqual(r["summary"]["total_cost_usd"], 20.0, places=6)
        self.assertEqual(r["summary"]["monthly_projected_savings_usd"], 0.0)
        self.assertFalse(r["criterion"]["meets_threshold"])
        self.assertEqual(r["top_fixes"], [])

    def test_threshold_boundary_exactly_10pct(self):
        pricing = auditor.load_pricing(None)
        records = [
            {"run_id": "a", "timestamp": "2026-01-01T00:00:00Z", "agent": "x", "task": "t1",
             "model": "m", "status": "success", "cost_usd": 9.0},
            {"run_id": "b", "timestamp": "2026-01-30T00:00:00Z", "agent": "x", "task": "t2",
             "model": "m", "status": "success", "cost_usd": 1.0, "no_op": True},
        ]
        rep = auditor.analyze(records, pricing)
        self.assertAlmostEqual(rep["summary"]["savings_pct"], 0.10, places=6)
        self.assertTrue(rep["criterion"]["meets_threshold"])

        records[1]["cost_usd"] = 0.9
        rep2 = auditor.analyze(records, pricing)
        self.assertLess(rep2["summary"]["savings_pct"], 0.10)
        self.assertFalse(rep2["criterion"]["meets_threshold"])

    def test_missing_fields_defaults(self):
        pricing = auditor.load_pricing(None)
        rep = auditor.analyze([{"run_id": "bare"}], pricing)
        self.assertEqual(rep["summary"]["runs"], 1)
        self.assertEqual(rep["summary"]["status_counts"].get("unknown"), 1)
        self.assertEqual(rep["data_quality"]["runs_unknown_status"], 1)
        self.assertEqual(rep["summary"]["total_cost_usd"], 0.0)
        self.assertEqual(rep["period"]["source"], "default_1d")
        row = rep["categories"]["top_tasks_by_cost"][0]
        self.assertEqual(row["key"], "unknown")
        self.assertEqual(row["runs_with_measured_tokens"], 0)

    def test_total_savings_capped_at_total_cost(self):
        pricing = auditor.load_pricing(None)
        records = [
            {"run_id": "a", "timestamp": "2026-01-01T00:00:00Z", "agent": "x", "task": "t1",
             "model": "m", "status": "failed", "cost_usd": 5.0, "no_op": True},
        ]
        rep = auditor.analyze(records, pricing)
        self.assertLessEqual(rep["criterion"]["monthly_savings_usd"],
                             rep["summary"]["monthly_projected_cost_usd"] + 1e-9)
        self.assertAlmostEqual(rep["summary"]["savings_pct"], 1.0, places=6)

    def test_period_days_and_threshold_overrides(self):
        pricing = auditor.load_pricing(None)
        records = [
            {"run_id": "a", "timestamp": "2026-01-01T00:00:00Z", "agent": "x", "task": "t1",
             "model": "m", "status": "success", "cost_usd": 10.0, "no_op": True},
        ]
        rep = auditor.analyze(records, pricing, period_days=10, threshold=0.5)
        self.assertEqual(rep["period"]["days"], 10.0)
        self.assertEqual(rep["period"]["source"], "option")
        self.assertAlmostEqual(rep["summary"]["monthly_projected_cost_usd"], 30.0, places=6)
        self.assertEqual(rep["criterion"]["threshold"], 0.5)
        self.assertTrue(rep["criterion"]["meets_threshold"])

    def test_json_array_and_stdin_loading(self):
        with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False) as fh:
            json.dump([{"run_id": "j1", "timestamp": "2026-01-01T00:00:00Z", "status": "success",
                        "cost_usd": 1.0}], fh)
            tmp = fh.name
        try:
            raw, stats, warns = auditor.load_jsonl(tmp)
            self.assertEqual(len(raw), 1)
            self.assertEqual(stats["malformed_lines"], 0)
        finally:
            os.unlink(tmp)


class TestCLI(unittest.TestCase):
    def test_analyze_cli_writes_reports(self):
        out = tempfile.mkdtemp(prefix="auditor-cli-")
        try:
            proc = subprocess.run(
                [sys.executable, os.path.join(HERE, "auditor.py"), "analyze",
                 os.path.join(FIX, "sample_runs.jsonl"), "--out-dir", out, "--quiet"],
                capture_output=True, text=True, cwd=HERE,
            )
            self.assertEqual(proc.returncode, 0, msg=proc.stderr)
            jp = os.path.join(out, "audit-report.json")
            mp = os.path.join(out, "audit-report.md")
            self.assertTrue(os.path.isfile(jp))
            self.assertTrue(os.path.isfile(mp))
            with open(jp, encoding="utf-8") as fh:
                rep = json.load(fh)
            self.assertEqual(rep["summary"]["runs"], 18)
            self.assertTrue(rep["criterion"]["meets_threshold"])
            with open(mp, encoding="utf-8") as fh:
                self.assertIn("Top fixes to run first", fh.read())
        finally:
            shutil.rmtree(out, ignore_errors=True)

    def test_analyze_cli_prints_terminal_summary(self):
        proc = subprocess.run(
            [sys.executable, os.path.join(HERE, "auditor.py"), "analyze",
             os.path.join(FIX, "sample_runs.jsonl")],
            capture_output=True, text=True, cwd=HERE,
        )
        self.assertEqual(proc.returncode, 0, msg=proc.stderr)
        self.assertIn("AGENT COST AUDITOR", proc.stdout)
        self.assertIn("TOP FIXES", proc.stdout)


if __name__ == "__main__":
    unittest.main(verbosity=2)
