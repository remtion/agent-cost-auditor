#!/usr/bin/env python3
"""42-day baseline / 7-day holdout validation for an anonymized run-metadata log.

Reads ONLY an anonymized run-metadata JSONL (timestamps, statuses, token counts and
hash fingerprints — no names, no prompts, no message text) and pricing.json.
Writes holdout/holdout-report.json and holdout/holdout-report.md.
Deterministic: same inputs -> same numbers.

The committed holdout/holdout-report.* in this repository is the output produced from
an anonymized fleet snapshot (2,746 runs). To reproduce it on your own fleet, export an
anonymized snapshot in the normalized schema and pass it with --data:

    python3 holdout_validate.py --data data/anonymized-baseline.jsonl

Definitions
-----------
* Baseline window: the first 42 days from the earliest record timestamp.
* Holdout window : everything after that (the last ~7 days of the snapshot).
* Scheduled run   : agent == "main-agent" (source scheduled_action).
* Handoff run     : agent == "worker-agent" (subagent; token usage NOT recorded).
* no-op           : structural label from the anonymizer (no substantive [report]
                    line and no spawned handoff child). It does NOT by itself prove
                    the run did nothing: silent-but-productive runs are counted here.
* Potential savings: estimated, never guaranteed. Prompt tokens are priced at the
                    list price in pricing.json because the logs record no model name.
"""
from __future__ import annotations

import argparse
import json
import statistics
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

import auditor  # noqa: E402

DEFAULT_DATA = HERE / "data" / "anonymized-baseline.jsonl"
DEFAULT_PRICING = HERE / "pricing.json"
DEFAULT_OUT = HERE / "holdout"

SAVINGS_LABEL = "potential savings (estimate, not guaranteed)"


def _parse(ts: str) -> datetime:
    return datetime.fromisoformat(str(ts).replace("Z", "+00:00")).astimezone(timezone.utc)


def _iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _pct(x: float) -> float:
    return round(100.0 * x, 2)


def _status_counts(records: list[dict]) -> dict:
    counts: dict = {}
    for r in records:
        k = str(r.get("status") or "unknown")
        counts[k] = counts.get(k, 0) + 1
    return counts


def _gap_stats(timestamps: list[datetime]) -> dict | None:
    """Inter-run gap distribution in minutes (p50 / p95 / max)."""
    if len(timestamps) < 2:
        return None
    ts = sorted(timestamps)
    g = sorted((ts[i + 1] - ts[i]).total_seconds() / 60.0 for i in range(len(ts) - 1))
    n = len(g)
    p95 = g[min(n - 1, max(0, int(round(0.95 * (n - 1)))))]

    def pct(p):
        return g[min(n - 1, max(0, int(round(p * (n - 1)))))]

    return {
        "gaps": n,
        "p50_min": round(statistics.median(g), 1),
        "p90_min": round(pct(0.90), 1),
        "p95_min": round(p95, 1),
        "max_min": round(max(g), 1),
    }


def _window_metrics(records: list[dict], pricing: dict) -> dict:
    """Metrics for one window: raw counts + auditor.analyze() cross-check."""
    sched = [r for r in records if r.get("agent") == "main-agent"]
    hand = [r for r in records if r.get("agent") == "worker-agent"]
    report = auditor.analyze(records, pricing)  # derives period from timestamps
    s = report["summary"]
    days = report["period"]["days"]

    def _num(x):
        return float(x or 0.0)

    in_tok = sum(_num(r.get("input_tokens")) for r in sched)
    out_tok = sum(_num(r.get("output_tokens")) for r in sched)
    noop = [r for r in sched if r.get("no_op")]
    noop_in = sum(_num(r.get("input_tokens")) for r in noop)
    noop_out = sum(_num(r.get("output_tokens")) for r in noop)
    substantive = [r for r in sched if not r.get("no_op") and not (r.get("meta") or {}).get("delegated_to_handoff")]
    delegated = [r for r in sched if (r.get("meta") or {}).get("delegated_to_handoff")]
    measured = [r for r in sched if (r.get("meta") or {}).get("token_measured")]
    zero_tok = [r for r in sched if _num(r.get("input_tokens")) == 0 and _num(r.get("output_tokens")) == 0]

    ds = report["categories"]["deterministic_script"]
    dup = report["categories"]["duplicate_work"]
    fails = report["categories"]["failures"]

    return {
        "period": {
            "start": report["period"]["start"],
            "end": report["period"]["end"],
            "days": round(days, 4),
            "monthly_factor": round(30.0 / days, 4) if days else 0.0,
        },
        "runs": {
            "total": len(records),
            "scheduled": len(sched),
            "handoff": len(hand),
            "scheduled_measured_tokens": len(measured),
            "scheduled_zero_token": len(zero_tok),
            "scheduled_no_op": len(noop),
            "scheduled_substantive": len(substantive),
            "scheduled_delegated_parent": len(delegated),
            "scheduled_no_op_rate_pct": _pct(len(noop) / len(sched)) if sched else 0.0,
            "all_runs_no_op_rate_pct": _pct(s["no_op_rate"]),
            "handoff_status": _status_counts(hand),
        },
        "tokens": {
            "scheduled_prompt_tokens": round(in_tok, 1),
            "scheduled_reasoning_tokens": round(out_tok, 1),
            "no_op_prompt_tokens": round(noop_in, 1),
            "no_op_reasoning_tokens": round(noop_out, 1),
            "no_op_share_of_scheduled_prompt_pct": _pct(noop_in / in_tok) if in_tok else 0.0,
        },
        "tool_calls": {
            "total": s["total_tool_calls"],
            "duplicate": s["total_duplicate_tool_calls"],
            "duplicate_share_pct": _pct(s["duplicate_tool_call_share"]),
        },
        "potential_savings": {
            "label": SAVINGS_LABEL,
            "deterministic_script_usd_period": round(ds["savings_usd"], 2),
            "deterministic_script_usd_monthly": round(ds["monthly_savings_usd"], 2),
            "duplicate_work_usd_monthly": round(dup["monthly_savings_usd"], 2),
            "failures_usd_monthly": round(fails["monthly_savings_usd"], 2),
            "total_usd_monthly": round(s["monthly_projected_savings_usd"], 2),
            "modeled_scheduled_cost_usd_period": round(s["total_cost_usd"], 2),
            "modeled_scheduled_cost_usd_monthly": round(s["monthly_projected_cost_usd"], 2),
            "savings_share_of_modeled_scheduled_cost_pct": _pct(s["savings_pct"]),
            "meets_10pct_threshold": bool(report["criterion"]["meets_threshold"]),
            "assumption_deterministic_capture_rate": report["assumptions"]["assumptions"].get("deterministic_capture_rate"),
            "assumption_duplicate_call_recoverable_fraction": report["assumptions"]["assumptions"].get("duplicate_call_recoverable_fraction"),
        },
        "gates": [
            {
                "gate": g["gate"],
                "runs": g["runs"],
                "no_op_runs": g["no_op_runs"],
                "no_op_rate_pct": _pct(g["no_op_share_of_runs"]),
                "no_op_cost_share_pct": _pct(g["no_op_share_of_cost"]),
            }
            for g in report["categories"]["deterministic_script"]["by_gate"]
        ],
        "top_noop_tasks": [
            {
                "task": t["task"],
                "runs": t["runs"],
                "no_op_runs": t["no_op_runs"],
                "no_op_rate_pct": _pct(t["no_op_rate"]),
                "no_op_tokens_in": round(t["no_op_tokens_in"], 1),
                "gate": (t.get("gates") or ["?"])[0],
            }
            for t in report["categories"]["deterministic_script"]["top_noop_tasks"][:5]
        ],
        "top_fixes": [
            {
                "rank": f.get("rank"),
                "category": f.get("category"),
                "target": f.get("target"),
                "title": f.get("title"),
                "action": f.get("action"),
                "monthly_savings_usd": round(f.get("monthly_savings_usd", 0.0), 2),
                "share_of_cost_pct": _pct(f.get("share_of_total_cost", 0.0) or 0.0),
                "confidence": f.get("confidence"),
            }
            for f in report["top_fixes"][:5]
        ],
        "_report": report,
    }


def _task_gaps(records: list[dict], task: str) -> dict | None:
    stamps = [_parse(r["timestamp"]) for r in records
              if r.get("agent") == "main-agent" and r.get("task") == task and r.get("timestamp")]
    return _gap_stats(stamps)


def build(data_path: Path, pricing_path: Path, baseline_days: float = 42.0,
          top_tasks: list[str] | None = None) -> dict:
    records, stats, warnings = auditor.load_jsonl(str(data_path))
    pricing = auditor.load_pricing(str(pricing_path))
    ts = [_parse(r["timestamp"]) for r in records if r.get("timestamp")]
    start, end = min(ts), max(ts)
    split = start + timedelta(days=baseline_days)
    baseline = [r for r in records if _parse(r["timestamp"]) < split]
    holdout = [r for r in records if _parse(r["timestamp"]) >= split]

    b = _window_metrics(baseline, pricing)
    h = _window_metrics(holdout, pricing)
    b.pop("_report")
    h.pop("_report")

    # ---- comparison / holdout validation -----------------------------------
    comparison = {
        "baseline_no_op_rate_pct": b["runs"]["scheduled_no_op_rate_pct"],
        "holdout_no_op_rate_pct": h["runs"]["scheduled_no_op_rate_pct"],
        "no_op_rate_delta_pp": round(h["runs"]["scheduled_no_op_rate_pct"] - b["runs"]["scheduled_no_op_rate_pct"], 2),
        "baseline_no_op_token_share_pct": b["tokens"]["no_op_share_of_scheduled_prompt_pct"],
        "holdout_no_op_token_share_pct": h["tokens"]["no_op_share_of_scheduled_prompt_pct"],
        "no_op_token_share_delta_pp": round(
            h["tokens"]["no_op_share_of_scheduled_prompt_pct"] - b["tokens"]["no_op_share_of_scheduled_prompt_pct"], 2),
        "baseline_savings_share_pct": b["potential_savings"]["savings_share_of_modeled_scheduled_cost_pct"],
        "holdout_savings_share_pct": h["potential_savings"]["savings_share_of_modeled_scheduled_cost_pct"],
        "holdout_meets_10pct_threshold": h["potential_savings"]["meets_10pct_threshold"],
        "holdout_confirms_baseline_signal": bool(
            h["potential_savings"]["meets_10pct_threshold"]
            and h["runs"]["scheduled_no_op_rate_pct"] >= 40.0),
    }

    # ---- detection latency limits -----------------------------------------
    def _sched_stamps(rs):
        return [_parse(r["timestamp"]) for r in rs if r.get("agent") == "main-agent" and r.get("timestamp")]

    latency = {
        "definition": (
            "Observed wake-to-wake interval of scheduled runs (minutes). An event that arrives "
            "just after a wake is seen at the next wake/check, so the p95 inter-run gap is the "
            "p95 detection-latency limit of the current cadence."),
        "baseline_all_scheduled": _gap_stats(_sched_stamps(baseline)),
        "holdout_all_scheduled": _gap_stats(_sched_stamps(holdout)),
    }
    task_latency = {}
    for t in (top_tasks or []):
        task_latency[t] = {
            "baseline": _task_gaps(baseline, t),
            "holdout": _task_gaps(holdout, t),
        }
    latency["top_tasks"] = task_latency

    # ---- estimated missed-event risk checklist ----------------------------
    # Data-driven exposure numbers from the holdout window only.
    sched_h = [r for r in holdout if r.get("agent") == "main-agent"]
    noop_h = [r for r in sched_h if r.get("no_op")]
    noop_check_h = [r for r in noop_h if r.get("gate") == "check.sh"]
    noop_none_h = [r for r in noop_h if r.get("gate") == "none"]
    hand_h = [r for r in holdout if r.get("agent") == "worker-agent"]
    hand_canceled = sum(1 for r in hand_h if r.get("status") == "canceled")
    hand_failed = sum(1 for r in hand_h if r.get("status") in ("failed", "error", "timeout"))
    substantive_h = [r for r in sched_h if not r.get("no_op") and not (r.get("meta") or {}).get("delegated_to_handoff")]
    risk_checklist = [
        {
            "id": "R1_silent_but_productive_runs",
            "risk": "The no-op label is structural (no substantive report line, no spawned handoff). A run that silently did real work (e.g. posted a reply, edited notes) is still labelled no-op; gating it away would miss that work.",
            "holdout_exposure": {
                "scheduled_no_op_runs": len(noop_h),
                "of_which_gate_check_sh": len(noop_check_h),
                "of_which_gate_none": len(noop_none_h),
                "share_of_holdout_scheduled_runs_pct": h["runs"]["scheduled_no_op_rate_pct"],
            },
            "mitigation": "Tighten only gates whose wake condition provably re-fires on unchanged state (content-aware checks). Leave tasks with semantic silent runs (research loops, supervision replies) unchanged.",
            "residual": "Medium for any blanket tightening; low when only state-diffing gates are tightened.",
        },
        {
            "id": "R2_delayed_human_or_direct_request",
            "risk": "Batching routine agent chatter delays a message that actually needs a person's decision.",
            "holdout_exposure": {
                "substantive_scheduled_runs_that_must_keep_waking": len(substantive_h),
                "share_of_holdout_scheduled_runs_pct": _pct(len(substantive_h) / len(sched_h)) if sched_h else 0.0,
            },
            "mitigation": "Immediate path (no batching) for human-typed messages and for explicit approval/decision/urgent wording; batching only for routine agent-to-agent reports; nothing is marked read while batched, so no message is lost.",
            "residual": "Low; worst-case latency for a non-matching routine report equals the batch window (2h) plus the check cadence (15m).",
        },
        {
            "id": "R3_unmeasured_handoff_cost",
            "risk": "Handoff (subagent) runs carry no recorded token usage, so savings exclude that layer and its share of total spend is unknown.",
            "holdout_exposure": {
                "handoff_runs": len(hand_h),
                "handoff_canceled": hand_canceled,
                "handoff_failed": hand_failed,
            },
            "mitigation": "Report savings only on the measured scheduled layer; state the unmeasured layer explicitly.",
            "residual": "Absolute total savings could be understated.",
        },
        {
            "id": "R4_zero_token_and_unpriced_runs",
            "risk": "Zero-token and unmeasured runs are counted but never priced, so capture-rate assumptions can overstate savings.",
            "holdout_exposure": {
                "scheduled_zero_token_runs": h["runs"]["scheduled_zero_token"],
                "scheduled_measured_tokens_runs": h["runs"]["scheduled_measured_tokens"],
            },
            "mitigation": "Expose the capture-rate assumption in the report (default 1.0) and show a conservative sensitivity (0.5) alongside.",
            "residual": "Directly proportional to the capture-rate assumption.",
        },
        {
            "id": "R5_model_price_assumption",
            "risk": "No model name is recorded in the logs; all tokens are priced at one list price, so USD figures are modeled, not invoiced.",
            "holdout_exposure": {"priced_models": 1, "list_price_input_per_mtok": pricing["models"]["default"]["input_per_mtok"]},
            "mitigation": "Lead with price-independent ratios (no-op share of runs / tokens); label USD as potential.",
            "residual": "USD magnitude varies with the real model; ratios do not.",
        },
        {
            "id": "R6_short_window_extrapolation",
            "risk": "Holdout is ~7 days; monthly projections multiply the observed window linearly.",
            "holdout_exposure": {"holdout_days": h["period"]["days"], "monthly_factor": h["period"]["monthly_factor"]},
            "mitigation": "Validate on a disjoint window and report both windows; quote the holdout window's own monthly factor.",
            "residual": "Seasonality or a policy change can move the rate.",
        },
    ]

    out = {
        "schema_version": "1.0",
        "kind": "holdout_validation_42d_7d",
        "generated_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "source": {
            "input": data_path.name,
            "records": len(records),
            "input_stats": stats,
            "warnings": warnings,
            "snapshot_start": _iso(start),
            "snapshot_end": _iso(end),
            "snapshot_days": round((end - start).total_seconds() / 86400.0, 4),
            "split_at": _iso(split),
            "baseline_days_nominal": baseline_days,
            "holdout_days_actual": round((end - split).total_seconds() / 86400.0, 4),
            "baseline_records": len(baseline),
            "holdout_records": len(holdout),
        },
        "baseline_42d": b,
        "holdout_7d": h,
        "comparison": comparison,
        "detection_latency_limits": latency,
        "missed_event_risk_checklist": risk_checklist,
        "pricing_assumptions": {
            "currency": "USD",
            "note": "Logs record no model name; all prompt tokens priced at one list price. USD = modeled estimate; ratios are price-independent.",
            "models": {k: {kk: vv for kk, vv in v.items() if not kk.startswith("_")}
                       for k, v in pricing.get("models", {}).items()},
            "assumptions": pricing.get("assumptions", {}),
            "savings_label": SAVINGS_LABEL,
        },
    }
    return out


def render_md(r: dict) -> str:
    b, h = r["baseline_42d"], r["holdout_7d"]
    c = r["comparison"]
    L = r["detection_latency_limits"]
    lines = []
    lines.append("# Agent Cost Auditor - 42-day baseline vs 7-day holdout validation")
    lines.append("")
    lines.append(f"- Source: `{r['source']['input']}` (anonymized; {r['source']['records']:,} records)")
    lines.append(f"- Snapshot: {r['source']['snapshot_start']} -> {r['source']['snapshot_end']} ({r['source']['snapshot_days']} days)")
    lines.append(f"- Split at: {r['source']['split_at']}  (baseline nominal {r['source']['baseline_days_nominal']} days, holdout actual {r['source']['holdout_days_actual']} days)")
    lines.append("")
    lines.append("> Potential savings are estimates, not guarantees. Prompt tokens are priced at a list price because logs record no model name.")
    lines.append("")
    lines.append("## Headline metrics")
    lines.append("")
    lines.append("| Metric | Baseline (42d) | Holdout (7d) |")
    lines.append("|---|---:|---:|")
    rows = [
        ("Window days", b["period"]["days"], h["period"]["days"]),
        ("Total runs", b["runs"]["total"], h["runs"]["total"]),
        ("Scheduled runs", b["runs"]["scheduled"], h["runs"]["scheduled"]),
        ("Handoff runs", b["runs"]["handoff"], h["runs"]["handoff"]),
        ("Scheduled no-op runs", b["runs"]["scheduled_no_op"], h["runs"]["scheduled_no_op"]),
        ("Scheduled no-op rate %", b["runs"]["scheduled_no_op_rate_pct"], h["runs"]["scheduled_no_op_rate_pct"]),
        ("Scheduled prompt tokens", f"{b['tokens']['scheduled_prompt_tokens']:,.0f}", f"{h['tokens']['scheduled_prompt_tokens']:,.0f}"),
        ("No-op prompt tokens", f"{b['tokens']['no_op_prompt_tokens']:,.0f}", f"{h['tokens']['no_op_prompt_tokens']:,.0f}"),
        ("No-op share of scheduled prompt tokens %", b["tokens"]["no_op_share_of_scheduled_prompt_pct"], h["tokens"]["no_op_share_of_scheduled_prompt_pct"]),
        ("Potential deterministic-script savings USD/month (estimate)", b["potential_savings"]["deterministic_script_usd_monthly"], h["potential_savings"]["deterministic_script_usd_monthly"]),
        ("Potential total savings USD/month (estimate)", b["potential_savings"]["total_usd_monthly"], h["potential_savings"]["total_usd_monthly"]),
        ("Modeled scheduled cost USD/month", b["potential_savings"]["modeled_scheduled_cost_usd_monthly"], h["potential_savings"]["modeled_scheduled_cost_usd_monthly"]),
        ("Savings share of modeled scheduled cost %", b["potential_savings"]["savings_share_of_modeled_scheduled_cost_pct"], h["potential_savings"]["savings_share_of_modeled_scheduled_cost_pct"]),
        ("Meets >=10% criterion", str(b["potential_savings"]["meets_10pct_threshold"]), str(h["potential_savings"]["meets_10pct_threshold"])),
    ]
    for name, x, y in rows:
        lines.append(f"| {name} | {x} | {y} |")
    lines.append("")
    lines.append("## Holdout validation verdict")
    lines.append("")
    lines.append(f"- No-op rate change (holdout - baseline): **{c['no_op_rate_delta_pp']:+.2f} pp**")
    lines.append(f"- No-op token share change: **{c['no_op_token_share_delta_pp']:+.2f} pp**")
    lines.append(f"- Holdout alone meets the >=10% reproducible-savings criterion: **{c['holdout_meets_10pct_threshold']}**")
    lines.append(f"- Holdout confirms baseline signal: **{c['holdout_confirms_baseline_signal']}**")
    lines.append("")
    lines.append("## Gate comparison (scheduled runs)")
    lines.append("")
    lines.append("| Window | Gate | Runs | No-op runs | No-op rate % |")
    lines.append("|---|---|---:|---:|---:|")
    for wname, w in (("baseline", b), ("holdout", h)):
        for g in w["gates"]:
            if g["gate"] == "n/a":
                continue
            lines.append(f"| {wname} | {g['gate']} | {g['runs']} | {g['no_op_runs']} | {g['no_op_rate_pct']} |")
    lines.append("")
    lines.append("## Top no-op tasks (anonymized ids)")
    lines.append("")
    lines.append("Baseline:")
    lines.append("")
    lines.append("| Task | Runs | No-op runs | No-op rate % | No-op tokens in | Gate |")
    lines.append("|---|---:|---:|---:|---:|---|")
    for t in b["top_noop_tasks"]:
        lines.append(f"| {t['task']} | {t['runs']} | {t['no_op_runs']} | {t['no_op_rate_pct']} | {t['no_op_tokens_in']:,.0f} | {t['gate']} |")
    lines.append("")
    lines.append("Holdout:")
    lines.append("")
    lines.append("| Task | Runs | No-op runs | No-op rate % | No-op tokens in | Gate |")
    lines.append("|---|---:|---:|---:|---:|---|")
    for t in h["top_noop_tasks"]:
        lines.append(f"| {t['task']} | {t['runs']} | {t['no_op_runs']} | {t['no_op_rate_pct']} | {t['no_op_tokens_in']:,.0f} | {t['gate']} |")
    lines.append("")
    lines.append("## Detection latency limits (inter-run gap, minutes)")
    lines.append("")
    lines.append("| Scope | Window | Gaps | p50 | p90 | p95 | Max |")
    lines.append("|---|---|---:|---:|---:|---:|---:|")
    for win in ("baseline_all_scheduled", "holdout_all_scheduled"):
        s = L[win]
        if s:
            lines.append(f"| all scheduled | {win.split('_')[0]} | {s['gaps']} | {s['p50_min']} | {s['p90_min']} | {s['p95_min']} | {s['max_min']} |")
    for t, d in L["top_tasks"].items():
        for win in ("baseline", "holdout"):
            s = d.get(win)
            if s:
                lines.append(f"| {t} | {win} | {s['gaps']} | {s['p50_min']} | {s['p90_min']} | {s['p95_min']} | {s['max_min']} |")
    lines.append("")
    lines.append("## Estimated missed-event risk checklist")
    lines.append("")
    for item in r["missed_event_risk_checklist"]:
        lines.append(f"### {item['id']}")
        lines.append(f"- Risk: {item['risk']}")
        lines.append(f"- Holdout exposure: `{json.dumps(item['holdout_exposure'], ensure_ascii=False)}`")
        lines.append(f"- Mitigation: {item['mitigation']}")
        lines.append(f"- Residual: {item['residual']}")
        lines.append("")
    lines.append("## Assumptions")
    lines.append("")
    pa = r["pricing_assumptions"]
    lines.append(f"- {pa['note']}")
    lines.append(f"- Savings label: {pa['savings_label']}")
    lines.append(f"- Assumptions: `{json.dumps(pa['assumptions'], ensure_ascii=False)}`")
    lines.append("")
    return "\n".join(lines)


def main(argv=None):
    ap = argparse.ArgumentParser(description="42d baseline / 7d holdout validation")
    ap.add_argument("--data", default=str(DEFAULT_DATA))
    ap.add_argument("--pricing", default=str(DEFAULT_PRICING))
    ap.add_argument("--out-dir", default=str(DEFAULT_OUT))
    ap.add_argument("--baseline-days", type=float, default=42.0)
    ap.add_argument("--task", action="append", default=[], help="anonymized task id to include in latency breakdown")
    args = ap.parse_args(argv)
    if not Path(args.data).is_file():
        ap.error(f"--data file not found: {args.data} (pass an anonymized run-metadata JSONL snapshot)")

    out_dir = Path(args.out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    tasks = args.task or ["task-e2db3451", "task-fb115ff3", "task-9ba47583"]
    r = build(Path(args.data), Path(args.pricing), args.baseline_days, tasks)
    (out_dir / "holdout-report.json").write_text(json.dumps(r, ensure_ascii=False, indent=2), encoding="utf-8")
    (out_dir / "holdout-report.md").write_text(render_md(r), encoding="utf-8")

    c = r["comparison"]
    print(f"snapshot {r['source']['snapshot_start']} -> {r['source']['snapshot_end']} ({r['source']['snapshot_days']}d)")
    print(f"split at {r['source']['split_at']} baseline_records={r['source']['baseline_records']} holdout_records={r['source']['holdout_records']}")
    print(f"baseline: runs={r['baseline_42d']['runs']['scheduled']} noop={r['baseline_42d']['runs']['scheduled_no_op']} rate={r['baseline_42d']['runs']['scheduled_no_op_rate_pct']}% tokens_noop_share={r['baseline_42d']['tokens']['no_op_share_of_scheduled_prompt_pct']}% savings_share={r['baseline_42d']['potential_savings']['savings_share_of_modeled_scheduled_cost_pct']}%")
    print(f"holdout : runs={r['holdout_7d']['runs']['scheduled']} noop={r['holdout_7d']['runs']['scheduled_no_op']} rate={r['holdout_7d']['runs']['scheduled_no_op_rate_pct']}% tokens_noop_share={r['holdout_7d']['tokens']['no_op_share_of_scheduled_prompt_pct']}% savings_share={r['holdout_7d']['potential_savings']['savings_share_of_modeled_scheduled_cost_pct']}%")
    print(f"comparison: {json.dumps(c, ensure_ascii=False)}")
    print(f"wrote {out_dir / 'holdout-report.json'} and holdout-report.md")
    return 0


if __name__ == "__main__":
    sys.exit(main())
