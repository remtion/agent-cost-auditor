#!/usr/bin/env python3
"""Agent Cost Auditor — deterministic waste & automation audit for AI agent run logs.

Zero external dependencies (Python 3.9+ standard library only).

Unlike token counters such as `ccusage` (which only show raw usage), this tool
turns a normalized run log into five actionable *waste* categories:

  1. duplicate_work          repeated identical outputs + repeated tool calls
  2. failures                failed / errored / timed-out (and separately canceled) runs
  3. deterministic_script    no-op runs that a deterministic check could have gated
  4. breakdown_by_agent / breakdown_by_model / top_tasks
  5. monthly projection + ranked "top fixes to run first" action plan

Usage:
  python3 auditor.py analyze runs.jsonl [--out-dir DIR] [--pricing pricing.json]
"""
from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import sys
from collections import Counter, defaultdict
from datetime import datetime, timezone

SCHEMA_VERSION = "1.0"

DEFAULT_PRICING = {
    "currency": "USD",
    "models": {
        "default": {
            "input_per_mtok": 3.0,
            "output_per_mtok": 15.0,
            "cache_read_per_mtok": 0.3,
        }
    },
    "assumptions": {
        # Fraction of exact-duplicate tool calls that are genuinely avoidable
        # (e.g. repeated reads / re-runs). Kept below 1.0 because some repeat
        # calls are legitimate polling (browser waits, screenshots, ...).
        "duplicate_call_recoverable_fraction": 0.5,
        # Share of failed/errored/timed-out run cost a preflight guard could prevent.
        "failure_prevention_rate": 1.0,
        # Share of no-op run cost an added/tightened deterministic gate would capture.
        "deterministic_capture_rate": 1.0,
        # Savings share of monthly projected cost needed to call it a reproducible win.
        "threshold_savings_pct": 0.10,
        # None => derive the observation window from timestamps.
        "period_days": None,
    },
}

STATUS_ALIASES = {
    "success": "success",
    "succeeded": "success",
    "ok": "success",
    "done": "success",
    "completed": "success",
    "complete": "success",
    "failed": "failed",
    "failure": "failed",
    "error": "error",
    "errored": "error",
    "timeout": "timeout",
    "timed_out": "timeout",
    "timedout": "timeout",
    "canceled": "canceled",
    "cancelled": "canceled",
    "running": "running",
    "in_progress": "running",
    "started": "running",
}

FAILURE_STATUSES = {"failed", "error", "timeout"}


# --------------------------------------------------------------------------- #
# Loading & normalization
# --------------------------------------------------------------------------- #

def deep_merge(base: dict, override: dict) -> dict:
    out = dict(base)
    for k, v in (override or {}).items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = deep_merge(out[k], v)
        else:
            out[k] = v
    return out


def load_pricing(path: str | None) -> dict:
    if not path:
        return json.loads(json.dumps(DEFAULT_PRICING))
    with open(path, "r", encoding="utf-8") as fh:
        user = json.load(fh)
    return deep_merge(DEFAULT_PRICING, user)


def parse_timestamp(value):
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        try:
            secs = value / 1000.0 if value > 1e11 else float(value)
            return datetime.fromtimestamp(secs, tz=timezone.utc)
        except (OverflowError, OSError, ValueError):
            return None
    if not isinstance(value, str) or not value.strip():
        return None
    t = value.strip()
    if t.endswith("Z") or t.endswith("z"):
        t = t[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(t)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _num(value):
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        f = float(value)
        return f if math.isfinite(f) else None
    if isinstance(value, str):
        try:
            f = float(value.strip())
            return f if math.isfinite(f) else None
        except ValueError:
            return None
    return None


def _first_num(mapping: dict, names):
    for n in names:
        v = _num(mapping.get(n))
        if v is not None:
            return v
    return None


def normalize_record(rec: dict, idx: int, warnings: list) -> dict:
    """Turn one input JSON object into the normalized run dict."""
    usage = rec.get("usage") if isinstance(rec.get("usage"), dict) else None
    tokobj = rec.get("tokens") if isinstance(rec.get("tokens"), dict) else None
    src = usage or tokobj or {}

    input_tokens = _first_num(rec, ("input_tokens", "prompt_tokens"))
    if input_tokens is None:
        input_tokens = _first_num(src, ("input_tokens", "prompt_tokens"))
    output_tokens = _first_num(rec, ("output_tokens", "completion_tokens"))
    if output_tokens is None:
        output_tokens = _first_num(src, ("output_tokens", "completion_tokens"))
    cache_read = _first_num(rec, ("cache_read_tokens", "cache_read_input_tokens"))
    if cache_read is None:
        cache_read = _first_num(src, ("cache_read_tokens", "cache_read_input_tokens", "cached_tokens"))

    fps = rec.get("tool_call_fingerprints")
    if not isinstance(fps, list):
        fps = []
    fps = [str(x) for x in fps]

    tc = _first_num(rec, ("tool_calls", "tool_call_count"))
    if tc is None:
        tc = _first_num(src, ("tool_calls", "tool_call_count"))
    if tc is None:
        tc = float(len(fps))
    tc = max(int(tc), len(fps) if fps else 0)

    dur_ms = _first_num(rec, ("duration_ms", "latency_ms"))
    if dur_ms is None:
        sec = _first_num(rec, ("duration_seconds", "duration_s", "duration"))
        dur_ms = sec * 1000.0 if sec is not None else 0.0

    status_raw = rec.get("status")
    status = STATUS_ALIASES.get(str(status_raw).strip().lower()) if status_raw is not None else "unknown"

    ts = parse_timestamp(
        rec.get("timestamp") or rec.get("ts") or rec.get("started_at") or rec.get("created_at")
    )

    cost_given = _first_num(rec, ("cost_usd", "cost"))
    out_fp = rec.get("output_fingerprint")
    out_fp = str(out_fp).strip() if out_fp else ""

    no_op = bool(rec.get("no_op") is True)
    det_eligible = bool(rec.get("deterministic_eligible") is True)
    gate = rec.get("gate")
    gate = str(gate).strip() if gate not in (None, "") else "none"

    meta = rec.get("meta")
    if not isinstance(meta, dict):
        meta = {}

    run_id = rec.get("run_id")
    run_id = str(run_id) if run_id not in (None, "") else f"line-{idx}"

    agent = rec.get("agent")
    agent = str(agent).strip() if agent not in (None, "") else "unknown"
    task = rec.get("task")
    task = str(task).strip() if task not in (None, "") else "unknown"
    model = rec.get("model")
    model = str(model).strip() if model not in (None, "") else "default"

    return {
        "run_id": run_id,
        "timestamp": ts,
        "agent": agent,
        "task": task,
        "model": model,
        "status": status,
        "duration_ms": float(dur_ms or 0.0),
        "input_tokens": float(input_tokens or 0.0),
        "output_tokens": float(output_tokens or 0.0),
        "cache_read_tokens": float(cache_read or 0.0),
        "cost_given": cost_given,
        "tool_calls": int(tc),
        "tool_call_fingerprints": fps,
        "dup_tool_calls": max(0, len(fps) - len(set(fps))),
        "output_fingerprint": out_fp,
        "no_op": no_op,
        "deterministic_eligible": det_eligible,
        "gate": gate,
        "meta": meta,
    }


def load_jsonl(path: str):
    """Load a JSONL (or a single JSON array) file. Returns (records, stats, warnings)."""
    warnings: list = []
    malformed = 0
    total_lines = 0
    raw_objs = []

    if path == "-":
        fh = sys.stdin
        close = False
    else:
        fh = open(path, "r", encoding="utf-8", errors="replace")
        close = True
    try:
        text = fh.read()
    finally:
        if close:
            fh.close()

    stripped = text.strip()
    if not stripped:
        warnings.append("input is empty (0 bytes of records)")
        return [], {"total_lines": 0, "malformed_lines": 0, "non_object_lines": 0}, warnings

    # A whole-file JSON array is accepted too.
    if stripped.startswith("["):
        try:
            arr = json.loads(stripped)
            if isinstance(arr, list):
                for i, obj in enumerate(arr):
                    total_lines += 1
                    if isinstance(obj, dict):
                        raw_objs.append(obj)
                    else:
                        malformed += 1
                return raw_objs, {"total_lines": total_lines, "malformed_lines": malformed,
                                  "non_object_lines": 0}, warnings
        except json.JSONDecodeError:
            pass  # fall through to JSONL parsing

    for line in text.splitlines():
        s = line.strip()
        if not s:
            continue
        total_lines += 1
        try:
            obj = json.loads(s)
        except json.JSONDecodeError:
            malformed += 1
            continue
        if not isinstance(obj, dict):
            malformed += 1
            continue
        raw_objs.append(obj)

    stats = {"total_lines": total_lines, "malformed_lines": malformed, "non_object_lines": 0}
    if malformed:
        warnings.append(f"skipped {malformed} malformed/non-object line(s)")
    return raw_objs, stats, warnings


def _sort_key(run):
    ts = run["timestamp"]
    return (ts is None, ts.timestamp() if ts else 0.0, run["run_id"])


def _round(obj, nd=6):
    if isinstance(obj, float):
        if not math.isfinite(obj):
            return None
        return round(obj, nd)
    if isinstance(obj, dict):
        return {k: _round(v, nd) for k, v in obj.items()}
    if isinstance(obj, list):
        return [_round(v, nd) for v in obj]
    return obj


# --------------------------------------------------------------------------- #
# Analysis
# --------------------------------------------------------------------------- #

def analyze(raw_records: list, pricing: dict, threshold: float | None = None,
            period_days: float | None = None, top_n: int = 10,
            input_stats: dict | None = None, warnings: list | None = None) -> dict:
    warnings = list(warnings or [])
    assumptions_in = pricing.get("assumptions", {}) or {}
    models = pricing.get("models", {}) or {}
    default_model_price = models.get("default") or DEFAULT_PRICING["models"]["default"]

    dup_call_frac = float(assumptions_in.get("duplicate_call_recoverable_fraction", 0.5))
    failure_rate = float(assumptions_in.get("failure_prevention_rate", 1.0))
    det_capture = float(assumptions_in.get("deterministic_capture_rate", 1.0))
    if threshold is None:
        threshold = float(assumptions_in.get("threshold_savings_pct", 0.10))
    if period_days is None:
        period_days = assumptions_in.get("period_days")

    runs = []
    for i, rec in enumerate(raw_records):
        r = normalize_record(rec, i, warnings)
        # Cost: use explicit cost_usd when supplied, else price the tokens.
        if r["cost_given"] is not None:
            r["cost_usd"] = float(r["cost_given"])
            r["cost_source"] = "given"
        else:
            price = models.get(r["model"]) or default_model_price
            pin = float(price.get("input_per_mtok", 0.0))
            pout = float(price.get("output_per_mtok", 0.0))
            pcache = float(price.get("cache_read_per_mtok", 0.0))
            r["cost_usd"] = (
                r["input_tokens"] * pin
                + r["output_tokens"] * pout
                + r["cache_read_tokens"] * pcache
            ) / 1e6
            r["cost_source"] = "computed"
        runs.append(r)

    runs.sort(key=_sort_key)

    n = len(runs)
    total_cost = sum(r["cost_usd"] for r in runs)
    total_in = sum(r["input_tokens"] for r in runs)
    total_out = sum(r["output_tokens"] for r in runs)
    total_cache = sum(r["cache_read_tokens"] for r in runs)
    total_calls = sum(r["tool_calls"] for r in runs)
    total_dup_calls = sum(r["dup_tool_calls"] for r in runs)
    total_duration_ms = sum(r["duration_ms"] for r in runs)

    status_counts = Counter(r["status"] for r in runs)

    # ---- period -----------------------------------------------------------
    ts_list = [r["timestamp"] for r in runs if r["timestamp"] is not None]
    derived = False
    if period_days is not None and float(period_days) > 0:
        days = float(period_days)
        period_source = "option"
    elif len(ts_list) >= 2:
        span = (max(ts_list) - min(ts_list)).total_seconds() / 86400.0
        days = max(span, 1e-6)
        period_source = "timestamps"
        derived = True
    else:
        days = 1.0
        period_source = "default_1d"
    monthly_factor = 30.0 / days if days > 0 else 0.0

    # ---- 1. duplicate work ------------------------------------------------
    out_groups = defaultdict(list)
    for r in runs:
        if r["output_fingerprint"]:
            out_groups[(r["task"], r["output_fingerprint"])].append(r)

    dup_output_runs = 0
    dup_output_cost = 0.0
    dup_groups = []
    for (task, fp), group in out_groups.items():
        if len(group) < 2:
            continue
        group = sorted(group, key=_sort_key)
        dup = group[1:]
        c = sum(x["cost_usd"] for x in dup)
        dup_output_runs += len(dup)
        dup_output_cost += c
        dup_groups.append({
            "task": task,
            "output_fingerprint": fp,
            "runs": len(group),
            "duplicate_runs": len(dup),
            "duplicate_cost_usd": c,
            "agents": sorted({x["agent"] for x in group}),
        })
    dup_groups.sort(key=lambda g: (-g["duplicate_cost_usd"], -g["duplicate_runs"], g["task"]))
    dup_output_cost = min(dup_output_cost, total_cost)

    # Repeated tool calls inside a run (measured on all runs; priced on priced runs only).
    priced_runs = [r for r in runs if r["cost_usd"] > 0]
    priced_calls = sum(r["tool_calls"] for r in priced_runs)
    priced_cost = sum(r["cost_usd"] for r in priced_runs)
    priced_dup_calls = sum(r["dup_tool_calls"] for r in priced_runs)
    avg_cost_per_call = (priced_cost / priced_calls) if priced_calls else 0.0
    call_dedupe_savings = priced_dup_calls * avg_cost_per_call * dup_call_frac
    dup_work_savings = dup_output_cost + call_dedupe_savings

    # ---- 2. failures ------------------------------------------------------
    failed = [r for r in runs if r["status"] in FAILURE_STATUSES]
    failed_cost = sum(r["cost_usd"] for r in failed)
    failed_by_status = {}
    for s in ("failed", "error", "timeout"):
        g = [r for r in runs if r["status"] == s]
        failed_by_status[s] = {
            "runs": len(g),
            "cost_usd": sum(r["cost_usd"] for r in g),
            "duration_ms": sum(r["duration_ms"] for r in g),
        }
    failure_savings = min(failed_cost * failure_rate, failed_cost if failed_cost else 0.0)
    canceled = [r for r in runs if r["status"] == "canceled"]
    canceled_cost = sum(r["cost_usd"] for r in canceled)
    running = [r for r in runs if r["status"] == "running"]
    unknown = [r for r in runs if r["status"] not in (
        "success", "failed", "error", "timeout", "canceled", "running")]

    # ---- 3. deterministic-script candidates ------------------------------
    det_runs = [r for r in runs if r["no_op"] or r["deterministic_eligible"]]
    det_cost = sum(r["cost_usd"] for r in det_runs)
    det_savings = det_cost * det_capture
    det_by_gate = {}
    for r in det_runs:
        g = det_by_gate.setdefault(r["gate"], {"runs": 0, "cost_usd": 0.0, "tokens_in": 0.0})
        g["runs"] += 1
        g["cost_usd"] += r["cost_usd"]
        g["tokens_in"] += r["input_tokens"] + r["cache_read_tokens"]
    all_by_gate = {}
    for r in runs:
        g = all_by_gate.setdefault(r["gate"], {"runs": 0, "cost_usd": 0.0})
        g["runs"] += 1
        g["cost_usd"] += r["cost_usd"]
    gate_summary = []
    for gate, total in all_by_gate.items():
        cand = det_by_gate.get(gate, {"runs": 0, "cost_usd": 0.0, "tokens_in": 0.0})
        gate_summary.append({
            "gate": gate,
            "runs": total["runs"],
            "cost_usd": total["cost_usd"],
            "no_op_runs": cand["runs"],
            "no_op_cost_usd": cand["cost_usd"],
            "no_op_share_of_runs": (cand["runs"] / total["runs"]) if total["runs"] else 0.0,
            "no_op_share_of_cost": (cand["cost_usd"] / total["cost_usd"]) if total["cost_usd"] else 0.0,
        })
    gate_summary.sort(key=lambda x: -x["no_op_cost_usd"])

    det_tokens_in = sum(r["input_tokens"] + r["cache_read_tokens"] for r in det_runs)
    det_input_tokens = sum(r["input_tokens"] for r in det_runs)

    # ---- 4. breakdowns ----------------------------------------------------
    def aggregate(key_fn):
        groups = defaultdict(list)
        for r in runs:
            groups[key_fn(r)].append(r)
        rows = []
        for key, g in groups.items():
            cost = sum(x["cost_usd"] for x in g)
            succ = sum(1 for x in g if x["status"] == "success")
            fail = sum(1 for x in g if x["status"] in FAILURE_STATUSES)
            canc = sum(1 for x in g if x["status"] == "canceled")
            runn = sum(1 for x in g if x["status"] == "running")
            noops = sum(1 for x in g if x["no_op"] or x["deterministic_eligible"])
            calls = sum(x["tool_calls"] for x in g)
            dcalls = sum(x["dup_tool_calls"] for x in g)
            measured = sum(
                1 for x in g
                if (x["input_tokens"] + x["output_tokens"] + x["cache_read_tokens"]) > 0
                or x["cost_given"] is not None
            )
            rows.append({
                "key": key,
                "runs": len(g),
                "runs_with_measured_tokens": measured,
                "success_runs": succ,
                "failed_runs": fail,
                "canceled_runs": canc,
                "running_runs": runn,
                "no_op_runs": noops,
                "no_op_rate": (noops / len(g)) if g else 0.0,
                "input_tokens": sum(x["input_tokens"] for x in g),
                "output_tokens": sum(x["output_tokens"] for x in g),
                "cost_usd": cost,
                "monthly_cost_usd": cost * monthly_factor,
                "cost_per_success_usd": (cost / succ) if succ else None,
                "tool_calls": calls,
                "duplicate_tool_calls": dcalls,
                "duplicate_tool_call_share": (dcalls / calls) if calls else 0.0,
                "share_of_cost_pct": (cost / total_cost) if total_cost > 0 else 0.0,
            })
        rows.sort(key=lambda x: (-x["cost_usd"], -x["runs"], str(x["key"])))
        return rows

    by_agent = aggregate(lambda r: r["agent"])
    by_model = aggregate(lambda r: r["model"])
    by_gate = aggregate(lambda r: r["gate"])
    task_rows = aggregate(lambda r: r["task"])

    # top no-op tasks (for fixes)
    noop_by_task = defaultdict(lambda: {"no_op_runs": 0, "no_op_cost_usd": 0.0, "no_op_tokens": 0.0})
    for r in det_runs:
        t = noop_by_task[r["task"]]
        t["no_op_runs"] += 1
        t["no_op_cost_usd"] += r["cost_usd"]
        t["no_op_tokens"] += r["input_tokens"] + r["cache_read_tokens"]
    task_meta = {row["key"]: row for row in task_rows}
    top_noop_tasks = []
    for task, t in noop_by_task.items():
        row = task_meta.get(task, {})
        gates = sorted({r["gate"] for r in det_runs if r["task"] == task})
        top_noop_tasks.append({
            "task": task,
            "agents": sorted({r["agent"] for r in runs if r["task"] == task}),
            "runs": row.get("runs", t["no_op_runs"]),
            "no_op_runs": t["no_op_runs"],
            "no_op_rate": (t["no_op_runs"] / row["runs"]) if row.get("runs") else 0.0,
            "cost_usd": row.get("cost_usd", 0.0),
            "no_op_cost_usd": t["no_op_cost_usd"],
            "no_op_tokens_in": t["no_op_tokens"],
            "gates": gates,
        })
    top_noop_tasks.sort(key=lambda x: (-x["no_op_cost_usd"], -x["no_op_runs"], x["task"]))

    # ---- 5. projections + top fixes --------------------------------------
    cat_monthly = {
        "duplicate_work": (dup_output_cost + call_dedupe_savings) * monthly_factor,
        "failures": failure_savings * monthly_factor,
        "deterministic_script": det_savings * monthly_factor,
    }
    monthly_cost = total_cost * monthly_factor
    raw_monthly_savings = sum(cat_monthly.values())
    total_monthly_savings = min(raw_monthly_savings, monthly_cost) if monthly_cost > 0 else 0.0
    savings_pct = (total_monthly_savings / monthly_cost) if monthly_cost > 0 else 0.0
    meets_threshold = bool(monthly_cost > 0 and savings_pct >= threshold - 1e-12)

    fixes = []

    def add_fix(category, title, target, action, savings, evidence, confidence):
        fix = {
            "category": category,
            "title": title,
            "target": target,
            "action": action,
            "savings_usd": savings,
            "monthly_savings_usd": savings * monthly_factor,
            "share_of_total_cost": (savings / total_cost) if total_cost > 0 else 0.0,
            "evidence": evidence,
            "confidence": confidence,
        }
        fixes.append(fix)

    # deterministic fixes per task
    for t in top_noop_tasks:
        if t["no_op_cost_usd"] <= 0:
            continue
        gate = t["gates"][0] if t["gates"] else "none"
        if gate == "none":
            title = f"Add a deterministic pre-check gate for task '{t['task']}'"
            action = (
                "Move the 'is there anything new?' check into a check.sh / rule that exits non-zero "
                "only on a real change, so the agent is woken only when there is something to report."
            )
        else:
            title = f"Tighten the existing {gate} gate for task '{t['task']}'"
            action = (
                "The gate already exists but still lets no-op runs through. Make it compare against "
                "persisted state (last-seen id/hash) and stay quiet when nothing changed."
            )
        add_fix(
            "deterministic_script", title, t["task"], action,
            t["no_op_cost_usd"],
            {
                "runs": t["runs"],
                "no_op_runs": t["no_op_runs"],
                "no_op_rate": t["no_op_rate"],
                "no_op_tokens_in": t["no_op_tokens_in"],
                "gate": gate,
            },
            "measured no-op cost; gate capture is an assumption",
        )

    # duplicate output fixes per task
    dup_by_task = defaultdict(lambda: {"duplicate_runs": 0, "duplicate_cost_usd": 0.0, "groups": 0})
    for g in dup_groups:
        d = dup_by_task[g["task"]]
        d["duplicate_runs"] += g["duplicate_runs"]
        d["duplicate_cost_usd"] += g["duplicate_cost_usd"]
        d["groups"] += 1
    for task, d in dup_by_task.items():
        if d["duplicate_cost_usd"] <= 0:
            continue
        add_fix(
            "duplicate_work",
            f"Cache identical task outputs for '{task}'",
            task,
            "Fingerprint the task input; reuse the stored result when the input fingerprint repeats "
            "instead of re-running the agent.",
            d["duplicate_cost_usd"],
            {"duplicate_runs": d["duplicate_runs"], "duplicate_groups": d["groups"]},
            "measured duplicate output cost",
        )

    # duplicate tool-call fixes per agent (only where priced)
    agent_dup = defaultdict(lambda: {"dup_calls": 0, "all_calls": 0, "priced_dup_calls": 0})
    for r in runs:
        a = agent_dup[r["agent"]]
        a["dup_calls"] += r["dup_tool_calls"]
        a["all_calls"] += r["tool_calls"]
        if r["cost_usd"] > 0:
            a["priced_dup_calls"] += r["dup_tool_calls"]
    for agent, a in sorted(agent_dup.items(), key=lambda kv: -kv[1]["priced_dup_calls"]):
        if a["priced_dup_calls"] <= 0 or avg_cost_per_call <= 0:
            continue
        sav = a["priced_dup_calls"] * avg_cost_per_call * dup_call_frac
        if sav <= 0:
            continue
        add_fix(
            "duplicate_work",
            f"Suppress repeated tool calls in agent '{agent}'",
            agent,
            "Memoize repeated identical tool calls inside a run (same fingerprint => reuse the first "
            "result) and dedupe re-reads of unchanged files.",
            sav,
            {
                "duplicate_tool_calls": a["dup_calls"],
                "total_tool_calls": a["all_calls"],
                "duplicate_call_share": (a["dup_calls"] / a["all_calls"]) if a["all_calls"] else 0.0,
                "recoverable_fraction": dup_call_frac,
            },
            "estimated (recoverable fraction assumption)",
        )

    # failure fixes per agent+model
    fail_groups = defaultdict(list)
    for r in failed:
        fail_groups[(r["agent"], r["model"])].append(r)
    for (agent, model), g in fail_groups.items():
        c = sum(x["cost_usd"] for x in g)
        if c <= 0:
            continue
        add_fix(
            "failures",
            f"Add a preflight / retry guard for agent '{agent}' on model '{model}'",
            agent,
            "Fail fast on invalid inputs / transient errors, cap retries, and alert instead of "
            "burning tokens on runs that end in failure.",
            c * failure_rate,
            {
                "failed_runs": len(g),
                "statuses": dict(Counter(x["status"] for x in g)),
                "prevention_rate": failure_rate,
            },
            "measured failure cost; prevention is an assumption",
        )

    fixes.sort(key=lambda f: (-f["monthly_savings_usd"], -f["savings_usd"], f["category"], f["target"]))
    for i, f in enumerate(fixes, 1):
        f["rank"] = i

    # ---- data quality ----------------------------------------------------
    zero_token_runs = sum(
        1 for r in runs
        if r["input_tokens"] == 0 and r["output_tokens"] == 0 and r["cache_read_tokens"] == 0
        and r["cost_given"] is None
    )
    measured_token_runs = n - zero_token_runs
    missing_ts = sum(1 for r in runs if r["timestamp"] is None)
    data_quality = {
        "input_lines": (input_stats or {}).get("total_lines", n),
        "malformed_lines": (input_stats or {}).get("malformed_lines", 0),
        "valid_runs": n,
        "runs_with_measured_tokens": measured_token_runs,
        "zero_token_runs": zero_token_runs,
        "runs_missing_timestamp": missing_ts,
        "runs_unknown_status": len(unknown),
        "runs_running": len(running),
        "runs_canceled": len(canceled),
        "canceled_cost_usd": canceled_cost,
        "warnings": warnings,
    }

    report = {
        "schema_version": SCHEMA_VERSION,
        "generated_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "period": {
            "start": min(ts_list).isoformat().replace("+00:00", "Z") if ts_list else None,
            "end": max(ts_list).isoformat().replace("+00:00", "Z") if ts_list else None,
            "days": days,
            "source": period_source,
            "monthly_factor": monthly_factor,
        },
        "summary": {
            "runs": n,
            "status_counts": dict(status_counts),
            "success_runs": status_counts.get("success", 0),
            "failed_runs": len([r for r in failed if r["status"] == "failed"]),
            "error_runs": status_counts.get("error", 0),
            "timeout_runs": status_counts.get("timeout", 0),
            "failure_runs": len(failed),
            "canceled_runs": len(canceled),
            "running_runs": len(running),
            "no_op_runs": len(det_runs),
            "no_op_rate": (len(det_runs) / n) if n else 0.0,
            "total_input_tokens": total_in,
            "total_output_tokens": total_out,
            "total_cache_read_tokens": total_cache,
            "total_tool_calls": total_calls,
            "total_duplicate_tool_calls": total_dup_calls,
            "duplicate_tool_call_share": (total_dup_calls / total_calls) if total_calls else 0.0,
            "total_duration_ms": total_duration_ms,
            "total_cost_usd": total_cost,
            "monthly_projected_cost_usd": monthly_cost,
            "monthly_projected_savings_usd": total_monthly_savings,
            "savings_pct": savings_pct,
            "monthly_projected_savings_by_category_usd": cat_monthly,
        },
        "categories": {
            "duplicate_work": {
                "duplicate_output_groups": dup_groups[:20],
                "duplicate_output_group_count": len(dup_groups),
                "duplicate_output_runs": dup_output_runs,
                "duplicate_output_cost_usd": dup_output_cost,
                "duplicate_tool_calls": total_dup_calls,
                "duplicate_tool_calls_in_priced_runs": priced_dup_calls,
                "total_tool_calls": total_calls,
                "duplicate_tool_call_share": (total_dup_calls / total_calls) if total_calls else 0.0,
                "avg_cost_per_priced_tool_call_usd": avg_cost_per_call,
                "recoverable_fraction": dup_call_frac,
                "estimated_call_dedupe_savings_usd": call_dedupe_savings,
                "savings_usd": dup_work_savings,
                "monthly_savings_usd": dup_work_savings * monthly_factor,
            },
            "failures": {
                "failure_runs": len(failed),
                "by_status": failed_by_status,
                "failure_cost_usd": failed_cost,
                "failure_duration_ms": sum(r["duration_ms"] for r in failed),
                "failure_prevention_rate": failure_rate,
                "savings_usd": failure_savings,
                "monthly_savings_usd": failure_savings * monthly_factor,
                "canceled_runs": len(canceled),
                "canceled_cost_usd": canceled_cost,
            },
            "deterministic_script": {
                "no_op_runs": len(det_runs),
                "no_op_rate": (len(det_runs) / n) if n else 0.0,
                "no_op_cost_usd": det_cost,
                "no_op_input_tokens": det_input_tokens,
                "no_op_tokens_including_cache": det_tokens_in,
                "capture_rate": det_capture,
                "savings_usd": det_savings,
                "monthly_savings_usd": det_savings * monthly_factor,
                "by_gate": gate_summary,
                "top_noop_tasks": top_noop_tasks[:top_n],
            },
            "breakdown_by_agent": by_agent,
            "breakdown_by_model": by_model,
            "breakdown_by_gate": by_gate,
            "top_tasks_by_cost": task_rows[:top_n],
            "top_noop_tasks": top_noop_tasks[:top_n],
        },
        "top_fixes": fixes[:max(top_n, 10)],
        "top_fixes_total_count": len(fixes),
        "criterion": {
            "name": "reproducible_savings_share_of_monthly_cost",
            "threshold": threshold,
            "value": savings_pct,
            "monthly_savings_usd": total_monthly_savings,
            "monthly_cost_usd": monthly_cost,
            "meets_threshold": meets_threshold,
        },
        "assumptions": {
            "currency": pricing.get("currency", "USD"),
            "models": models,
            "assumptions": {
                "duplicate_call_recoverable_fraction": dup_call_frac,
                "failure_prevention_rate": failure_rate,
                "deterministic_capture_rate": det_capture,
                "threshold_savings_pct": threshold,
                "period_days": period_days,
                "monthly_projection": "30 days / observed period days",
            },
            "notes": [
                "cost_usd uses the record's own cost when present; otherwise tokens x unit prices.",
                "duplicate output savings = cost of every repeat after the earliest run in a (task, output_fingerprint) group.",
                "duplicate tool-call savings = duplicate call share of priced runs x avg cost per call x recoverable_fraction.",
                "deterministic savings = cost of no-op/deterministic_eligible runs x capture_rate.",
                "failure savings = cost of failed/error/timeout runs x prevention_rate; canceled runs are reported separately.",
                "category savings can overlap on the same runs; total monthly savings is capped at monthly cost.",
            ],
        },
        "data_quality": data_quality,
    }
    return _round(report)


# --------------------------------------------------------------------------- #
# Rendering
# --------------------------------------------------------------------------- #

def _fmt_money(x):
    if x is None:
        return "n/a"
    return f"${x:,.2f}" if abs(x) >= 0.01 else f"${x:,.4f}"


def _fmt_tokens(x):
    x = float(x or 0)
    if x >= 1e9:
        return f"{x / 1e9:.2f}B"
    if x >= 1e6:
        return f"{x / 1e6:.2f}M"
    if x >= 1e3:
        return f"{x / 1e3:.1f}K"
    return f"{int(round(x))}"


def _fmt_pct(x):
    return f"{(x or 0) * 100:.1f}%"


def render_markdown(r: dict, title: str = "Agent Cost Audit Report") -> str:
    s = r["summary"]
    p = r["period"]
    c = r["categories"]
    dq = r["data_quality"]
    lines = []
    lines.append(f"# {title}")
    lines.append("")
    lines.append(f"- Generated: {r['generated_at']}")
    lines.append(f"- Period: {p['start']} → {p['end']} ({p['days']:.2f} days, source: {p['source']})")
    lines.append(f"- Runs analyzed: {s['runs']:,} (valid); malformed lines skipped: {dq['malformed_lines']}")
    crit = r["criterion"]
    verdict = "YES" if crit["meets_threshold"] else "NO"
    lines.append(
        f"- Reproducible savings candidate: **{verdict}** — "
        f"{_fmt_pct(crit['value'])} of monthly projected cost vs {_fmt_pct(crit['threshold'])} threshold"
    )
    lines.append("")

    lines.append("## Summary")
    lines.append("")
    lines.append("| Metric | Value |")
    lines.append("|---|---|")
    lines.append(f"| Runs | {s['runs']:,} |")
    lines.append(f"| Success / Failed+Error+Timeout / Canceled / Running | "
                 f"{s['success_runs']:,} / {s['failure_runs']:,} / {s['canceled_runs']:,} / {s['running_runs']:,} |")
    lines.append(f"| No-op runs | {s['no_op_runs']:,} ({_fmt_pct(s['no_op_rate'])}) |")
    lines.append(f"| Input / Output tokens | {_fmt_tokens(s['total_input_tokens'])} / {_fmt_tokens(s['total_output_tokens'])} |")
    lines.append(f"| Tool calls (duplicate) | {s['total_tool_calls']:,} ({s['total_duplicate_tool_calls']:,} = {_fmt_pct(s['duplicate_tool_call_share'])}) |")
    lines.append(f"| Total cost (observed period) | {_fmt_money(s['total_cost_usd'])} |")
    lines.append(f"| Monthly projected cost (×{p['monthly_factor']:.2f}) | {_fmt_money(s['monthly_projected_cost_usd'])} |")
    lines.append(f"| Monthly projected savings | {_fmt_money(s['monthly_projected_savings_usd'])} ({_fmt_pct(s['savings_pct'])}) |")
    lines.append("")

    lines.append("## Waste categories")
    lines.append("")
    dw = c["duplicate_work"]
    lines.append("### 1. Duplicate work")
    lines.append("")
    lines.append(f"- Duplicate output groups: {dw['duplicate_output_group_count']} → {dw['duplicate_output_runs']} duplicate runs, "
                 f"{_fmt_money(dw['duplicate_output_cost_usd'])}")
    lines.append(f"- Duplicate tool calls: {dw['duplicate_tool_calls']:,} / {dw['total_tool_calls']:,} "
                 f"({_fmt_pct(dw['duplicate_tool_call_share'])}), priced call cost {_fmt_money(dw['avg_cost_per_priced_tool_call_usd'])}/call")
    lines.append(f"- Estimated savings: {_fmt_money(dw['savings_usd'])} over period → {_fmt_money(dw['monthly_savings_usd'])}/month")
    if dw["duplicate_output_groups"]:
        lines.append("")
        lines.append("| Task | Fingerprint | Runs | Duplicate runs | Duplicate cost |")
        lines.append("|---|---|---:|---:|---:|")
        for g in dw["duplicate_output_groups"][:10]:
            lines.append(f"| {g['task']} | {g['output_fingerprint'][:16]} | {g['runs']} | {g['duplicate_runs']} | {_fmt_money(g['duplicate_cost_usd'])} |")
    lines.append("")

    fl = c["failures"]
    lines.append("### 2. Failures / errors / timeouts")
    lines.append("")
    lines.append(f"- Failure runs: {fl['failure_runs']} (failed {fl['by_status']['failed']['runs']}, "
                 f"error {fl['by_status']['error']['runs']}, timeout {fl['by_status']['timeout']['runs']}) — "
                 f"{_fmt_money(fl['failure_cost_usd'])}")
    lines.append(f"- Canceled runs (reported separately, not counted as savings): {fl['canceled_runs']} — {_fmt_money(fl['canceled_cost_usd'])}")
    lines.append(f"- Estimated savings: {_fmt_money(fl['savings_usd'])} → {_fmt_money(fl['monthly_savings_usd'])}/month")
    lines.append("")

    dt = c["deterministic_script"]
    lines.append("### 3. Deterministic-script opportunities (no-op / gated runs)")
    lines.append("")
    lines.append(f"- No-op runs: {dt['no_op_runs']:,} ({_fmt_pct(dt['no_op_rate'])} of all runs), "
                 f"cost {_fmt_money(dt['no_op_cost_usd'])}, tokens {_fmt_tokens(dt['no_op_tokens_including_cache'])}")
    lines.append(f"- Estimated savings: {_fmt_money(dt['savings_usd'])} → {_fmt_money(dt['monthly_savings_usd'])}/month")
    lines.append("")
    lines.append("| Gate | Runs | No-op runs | No-op share (runs) | No-op cost | No-op share (cost) |")
    lines.append("|---|---:|---:|---:|---:|---:|")
    for g in dt["by_gate"]:
        lines.append(f"| {g['gate']} | {g['runs']:,} | {g['no_op_runs']:,} | {_fmt_pct(g['no_op_share_of_runs'])} | "
                     f"{_fmt_money(g['no_op_cost_usd'])} | {_fmt_pct(g['no_op_share_of_cost'])} |")
    lines.append("")
    if dt["top_noop_tasks"]:
        lines.append("| Top no-op task | Runs | No-op runs | No-op cost | Gate |")
        lines.append("|---|---:|---:|---:|---|")
        for t in dt["top_noop_tasks"][:10]:
            lines.append(f"| {t['task']} | {t['runs']:,} | {t['no_op_runs']:,} | {_fmt_money(t['no_op_cost_usd'])} | {','.join(t['gates'])} |")
        lines.append("")

    def _cps(row):
        if row.get("runs_with_measured_tokens", 0) == 0:
            return "n/a (no token data)"
        if row["cost_per_success_usd"] is None:
            return "n/a"
        return _fmt_money(row["cost_per_success_usd"])

    lines.append("### 4. Breakdown by agent")
    lines.append("")
    lines.append("| Agent | Runs | Measured | Success | Failed | No-op | Tool calls (dup) | Cost | Monthly cost | Cost/success | Share |")
    lines.append("|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|")
    for a in c["breakdown_by_agent"]:
        lines.append(f"| {a['key']} | {a['runs']:,} | {a.get('runs_with_measured_tokens', 0):,} | {a['success_runs']:,} | {a['failed_runs']:,} | "
                     f"{a['no_op_runs']:,} | {a['tool_calls']:,} ({a.get('duplicate_tool_calls', 0):,}) | "
                     f"{_fmt_money(a['cost_usd'])} | {_fmt_money(a['monthly_cost_usd'])} | {_cps(a)} | {_fmt_pct(a['share_of_cost_pct'])} |")
    lines.append("")
    lines.append("### Model breakdown")
    lines.append("")
    lines.append("| Model | Runs | Measured | Tokens in | Tokens out | Cost | Monthly cost | Cost/success |")
    lines.append("|---|---:|---:|---:|---:|---:|---:|---:|")
    for m in c["breakdown_by_model"]:
        lines.append(f"| {m['key']} | {m['runs']:,} | {m.get('runs_with_measured_tokens', 0):,} | {_fmt_tokens(m['input_tokens'])} | {_fmt_tokens(m['output_tokens'])} | "
                     f"{_fmt_money(m['cost_usd'])} | {_fmt_money(m['monthly_cost_usd'])} | {_cps(m)} |")
    lines.append("")

    lines.append("### 5. Top fixes to run first")
    lines.append("")
    if not r["top_fixes"]:
        lines.append("_No actionable fixes were found in this log._")
    else:
        lines.append("| # | Category | Fix | Monthly savings | Share of cost | Confidence |")
        lines.append("|---:|---|---|---:|---:|---|")
        for f in r["top_fixes"]:
            lines.append(f"| {f['rank']} | {f['category']} | {f['title']} | {_fmt_money(f['monthly_savings_usd'])} | "
                         f"{_fmt_pct(f['share_of_total_cost'])} | {f['confidence']} |")
        lines.append("")
        lines.append("#### Details")
        lines.append("")
        for f in r["top_fixes"][:5]:
            lines.append(f"**{f['rank']}. {f['title']}** — {_fmt_money(f['monthly_savings_usd'])}/month")
            lines.append(f"- Action: {f['action']}")
            lines.append(f"- Evidence: `{json.dumps(f['evidence'], ensure_ascii=False)}`")
            lines.append("")
    lines.append("")

    lines.append("## Data quality")
    lines.append("")
    lines.append(f"- Valid runs: {dq['valid_runs']:,}; malformed lines skipped: {dq['malformed_lines']}")
    lines.append(f"- Runs with measured tokens: {dq['runs_with_measured_tokens']:,}; zero-token runs: {dq['zero_token_runs']:,}")
    lines.append(f"- Runs missing timestamp: {dq['runs_missing_timestamp']}; unknown status: {dq['runs_unknown_status']}")
    if dq["warnings"]:
        for w in dq["warnings"]:
            lines.append(f"- Warning: {w}")
    lines.append("")

    lines.append("## Assumptions & unit prices")
    lines.append("")
    a = r["assumptions"]
    lines.append(f"- Currency: {a['currency']}")
    for mname, mp in a["models"].items():
        lines.append(f"- Price `{mname}`: input ${mp.get('input_per_mtok')}/MTok, output ${mp.get('output_per_mtok')}/MTok, "
                     f"cache read ${mp.get('cache_read_per_mtok')}/MTok")
    lines.append(f"- duplicate_call_recoverable_fraction = {a['assumptions']['duplicate_call_recoverable_fraction']}")
    lines.append(f"- failure_prevention_rate = {a['assumptions']['failure_prevention_rate']}")
    lines.append(f"- deterministic_capture_rate = {a['assumptions']['deterministic_capture_rate']}")
    lines.append(f"- threshold_savings_pct = {a['assumptions']['threshold_savings_pct']}")
    for note in a["notes"]:
        lines.append(f"- {note}")
    lines.append("")
    return "\n".join(lines)


def render_terminal(r: dict) -> str:
    s = r["summary"]
    p = r["period"]
    c = r["categories"]
    out = []
    out.append("=" * 78)
    out.append("AGENT COST AUDITOR — summary")
    out.append("=" * 78)
    out.append(f"period            : {p['start']} -> {p['end']} ({p['days']:.2f} d, src={p['source']})")
    out.append(f"runs              : {s['runs']:,}  (success {s['success_runs']:,} | failures {s['failure_runs']:,} | canceled {s['canceled_runs']:,} | running {s['running_runs']:,})")
    out.append(f"no-op runs        : {s['no_op_runs']:,} ({_fmt_pct(s['no_op_rate'])})")
    out.append(f"tokens            : {_fmt_tokens(s['total_input_tokens'])} in / {_fmt_tokens(s['total_output_tokens'])} out")
    out.append(f"tool calls        : {s['total_tool_calls']:,} (dup {s['total_duplicate_tool_calls']:,} = {_fmt_pct(s['duplicate_tool_call_share'])})")
    out.append(f"cost (period)     : {_fmt_money(s['total_cost_usd'])}   monthly~ {_fmt_money(s['monthly_projected_cost_usd'])}")
    out.append(f"savings (monthly) : {_fmt_money(s['monthly_projected_savings_usd'])} ({_fmt_pct(s['savings_pct'])})  threshold {_fmt_pct(r['criterion']['threshold'])} -> {'MET' if r['criterion']['meets_threshold'] else 'NOT MET'}")
    out.append("-" * 78)
    out.append(f"{'#':<3}{'waste category':<26}{'monthly savings':>18}{'share':>14}")
    cats = [
        ("1", "duplicate_work", c["duplicate_work"]["monthly_savings_usd"]),
        ("2", "failures", c["failures"]["monthly_savings_usd"]),
        ("3", "deterministic_script", c["deterministic_script"]["monthly_savings_usd"]),
    ]
    for num, name, val in cats:
        share = (val / s["monthly_projected_cost_usd"]) if s["monthly_projected_cost_usd"] > 0 else 0
        out.append(f"{num:<3}{name:<26}{_fmt_money(val):>18}{_fmt_pct(share):>14}")
    out.append("-" * 78)
    out.append("TOP FIXES")
    if not r["top_fixes"]:
        out.append("  (none)")
    for f in r["top_fixes"][:10]:
        out.append(f"  {f['rank']:>2}. {f['title']}  [{_fmt_money(f['monthly_savings_usd'])}/mo, {_fmt_pct(f['share_of_total_cost'])}]")
    out.append("=" * 78)
    return "\n".join(out)


# --------------------------------------------------------------------------- #
# CLI
# --------------------------------------------------------------------------- #

def run_analyze(input_path: str, out_dir: str | None, json_path: str | None,
                md_path: str | None, pricing_path: str | None, period_days,
                threshold, top_n: int, title: str, quiet: bool = False) -> dict:
    pricing = load_pricing(pricing_path)
    raw, stats, warnings = load_jsonl(input_path)
    report = analyze(raw, pricing, threshold=threshold, period_days=period_days,
                     top_n=top_n, input_stats=stats, warnings=warnings)
    if not quiet:
        print(render_terminal(report))
    if out_dir:
        os.makedirs(out_dir, exist_ok=True)
        json_path = json_path or os.path.join(out_dir, "audit-report.json")
        md_path = md_path or os.path.join(out_dir, "audit-report.md")
    if json_path:
        os.makedirs(os.path.dirname(os.path.abspath(json_path)), exist_ok=True)
        with open(json_path, "w", encoding="utf-8") as fh:
            json.dump(report, fh, ensure_ascii=False, indent=2, allow_nan=False)
            fh.write("\n")
    if md_path:
        os.makedirs(os.path.dirname(os.path.abspath(md_path)), exist_ok=True)
        with open(md_path, "w", encoding="utf-8") as fh:
            fh.write(render_markdown(report, title=title))
    return report


def cmd_analyze(args):
    run_analyze(
        input_path=args.input,
        out_dir=args.out_dir,
        json_path=args.json,
        md_path=args.md,
        pricing_path=args.pricing,
        period_days=args.period_days,
        threshold=args.threshold,
        top_n=args.top,
        title=args.title,
        quiet=args.quiet,
    )
    return 0


def build_parser():
    p = argparse.ArgumentParser(
        prog="auditor",
        description="Agent Cost Auditor — find actionable waste in AI agent run logs.",
    )
    sub = p.add_subparsers(dest="command", required=True)

    pa = sub.add_parser("analyze", help="Analyze a normalized JSONL/JSON run log.")
    pa.add_argument("input", help="Path to JSONL (or JSON array) run log; '-' for stdin.")
    pa.add_argument("--out-dir", help="Write audit-report.json and audit-report.md here.")
    pa.add_argument("--json", help="Explicit path for the JSON report.")
    pa.add_argument("--md", help="Explicit path for the Markdown report.")
    pa.add_argument("--pricing", help="Path to pricing/assumptions JSON (defaults built in).")
    pa.add_argument("--period-days", type=float, default=None, help="Override observed period days.")
    pa.add_argument("--threshold", type=float, default=None, help="Savings share threshold (default 0.10).")
    pa.add_argument("--top", type=int, default=10, help="How many top fixes/tasks to show (default 10).")
    pa.add_argument("--title", default="Agent Cost Audit Report", help="Markdown report title.")
    pa.add_argument("--quiet", action="store_true", help="Do not print the terminal summary.")
    pa.set_defaults(func=cmd_analyze)

    return p


def main(argv=None):
    parser = build_parser()
    args = parser.parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
