#!/usr/bin/env python3
"""Tests for the committed holdout report (42-day baseline / 7-day holdout split)
and for holdout_validate.py's Markdown renderer.

Run:  python3 -m unittest -v test_holdout
"""
from __future__ import annotations

import json
import re
import sys
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

import holdout_validate as hv  # noqa: E402

HANGUL = re.compile(r"[\uAC00-\uD7A3\u1100-\u11FF\u3130-\u318F]")
REPORT_JSON = HERE / "holdout" / "holdout-report.json"
REPORT_MD = HERE / "holdout" / "holdout-report.md"


class HoldoutReportTests(unittest.TestCase):
    """Validate the committed anonymized holdout report."""

    @classmethod
    def setUpClass(cls):
        cls.report = json.loads(REPORT_JSON.read_text(encoding="utf-8"))
        cls.md = REPORT_MD.read_text(encoding="utf-8")

    def test_split_is_disjoint_and_complete(self):
        s = self.report["source"]
        self.assertEqual(s["baseline_records"] + s["holdout_records"], s["records"])
        self.assertAlmostEqual(s["baseline_days_nominal"], 42.0)
        self.assertGreater(s["holdout_days_actual"], 6.5)
        self.assertLess(s["holdout_days_actual"], 7.5)

    def test_window_metrics_present(self):
        for key in ("baseline_42d", "holdout_7d"):
            w = self.report[key]
            for section in ("period", "runs", "tokens", "tool_calls", "potential_savings", "gates", "top_noop_tasks"):
                self.assertIn(section, w)
            self.assertIn("potential savings", w["potential_savings"]["label"].lower())
            self.assertFalse(w["potential_savings"]["meets_10pct_threshold"] is None)

    def test_no_op_counts_consistent(self):
        for key in ("baseline_42d", "holdout_7d"):
            r = self.report[key]["runs"]
            self.assertEqual(r["scheduled_no_op"] + r["scheduled_substantive"] + r["scheduled_delegated_parent"],
                             r["scheduled"])

    def test_latency_and_risk_checklist(self):
        L = self.report["detection_latency_limits"]
        self.assertIn("p95_min", L["holdout_all_scheduled"])
        self.assertEqual(set(L["top_tasks"].keys()), {"task-e2db3451", "task-fb115ff3", "task-9ba47583"})
        self.assertGreaterEqual(len(self.report["missed_event_risk_checklist"]), 5)

    def test_public_outputs_have_no_hangul(self):
        md = hv.render_md(self.report)
        js = json.dumps(self.report, ensure_ascii=False)
        self.assertIsNone(HANGUL.search(md))
        self.assertIsNone(HANGUL.search(js))
        self.assertIsNone(HANGUL.search(self.md))

    def test_markdown_is_rendered_from_report(self):
        self.assertEqual(hv.render_md(self.report).strip(), self.md.strip())

    def test_savings_are_labelled_as_estimates(self):
        self.assertIn("estimates, not guarantees", self.md)
        for key in ("baseline_42d", "holdout_7d"):
            w = self.report[key]
            self.assertIn("potential savings", w["potential_savings"]["label"].lower())


if __name__ == "__main__":
    unittest.main(verbosity=2)
