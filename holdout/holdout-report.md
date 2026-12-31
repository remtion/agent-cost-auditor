# Agent Cost Auditor - 42-day baseline vs 7-day holdout validation

- Source: `internal-baseline.jsonl` (anonymized; 2,746 records)
- Snapshot: 2026-11-12T00:00:13Z -> 2026-12-31T00:31:57Z (49.022 days)
- Split at: 2026-12-24T00:00:13Z  (baseline nominal 42.0 days, holdout actual 7.022 days)

> Potential savings are estimates, not guarantees. Prompt tokens are priced at a list price because logs record no model name.

## Headline metrics

| Metric | Baseline (42d) | Holdout (7d) |
|---|---:|---:|
| Window days | 41.9997 | 7.0176 |
| Total runs | 1726 | 1020 |
| Scheduled runs | 942 | 717 |
| Handoff runs | 784 | 303 |
| Scheduled no-op runs | 603 | 538 |
| Scheduled no-op rate % | 64.01 | 75.03 |
| Scheduled prompt tokens | 476,588,079 | 335,492,255 |
| No-op prompt tokens | 287,194,953 | 224,869,040 |
| No-op share of scheduled prompt tokens % | 60.26 | 67.03 |
| Potential deterministic-script savings USD/month (estimate) | 617.99 | 2889.32 |
| Potential total savings USD/month (estimate) | 645.76 | 2937.8 |
| Modeled scheduled cost USD/month | 1026.73 | 4313.06 |
| Savings share of modeled scheduled cost % | 62.89 | 68.11 |
| Meets >=10% criterion | True | True |

## Holdout validation verdict

- No-op rate change (holdout - baseline): **+11.02 pp**
- No-op token share change: **+6.77 pp**
- Holdout alone meets the >=10% reproducible-savings criterion: **True**
- Holdout confirms baseline signal: **True**

## Gate comparison (scheduled runs)

| Window | Gate | Runs | No-op runs | No-op rate % |
|---|---|---:|---:|---:|
| baseline | none | 447 | 302 | 67.56 |
| baseline | check.sh | 495 | 301 | 60.81 |
| holdout | check.sh | 564 | 451 | 79.96 |
| holdout | none | 153 | 87 | 56.86 |

## Top no-op tasks (anonymized ids)

Baseline:

| Task | Runs | No-op runs | No-op rate % | No-op tokens in | Gate |
|---|---:|---:|---:|---:|---|
| task-e2db3451 | 256 | 215 | 83.98 | 90,262,701 | check.sh |
| task-9ba47583 | 180 | 40 | 22.22 | 27,092,950 | check.sh |
| task-fb115ff3 | 46 | 37 | 80.43 | 24,646,033 | none |
| task-efca79ed | 32 | 31 | 96.88 | 13,069,620 | check.sh |
| task-b89a934c | 37 | 25 | 67.57 | 11,274,421 | none |

Holdout:

| Task | Runs | No-op runs | No-op rate % | No-op tokens in | Gate |
|---|---:|---:|---:|---:|---|
| task-e2db3451 | 465 | 419 | 90.11 | 156,433,564 | check.sh |
| task-fb115ff3 | 22 | 18 | 81.82 | 11,515,566 | none |
| task-f5eb9165 | 14 | 13 | 92.86 | 7,657,180 | none |
| task-032347db | 24 | 15 | 62.5 | 7,653,669 | none |
| task-9ba47583 | 72 | 20 | 27.78 | 7,534,932 | check.sh |

## Detection latency limits (inter-run gap, minutes)

| Scope | Window | Gaps | p50 | p90 | p95 | Max |
|---|---|---:|---:|---:|---:|---:|
| all scheduled | baseline | 941 | 26.0 | 120.1 | 240.2 | 1290.2 |
| all scheduled | holdout | 716 | 14.6 | 30.0 | 30.0 | 387.3 |
| task-e2db3451 | baseline | 255 | 30.0 | 60.0 | 60.1 | 449.9 |
| task-e2db3451 | holdout | 464 | 15.0 | 30.0 | 30.0 | 390.0 |
| task-fb115ff3 | baseline | 45 | 360.0 | 720.0 | 720.0 | 1080.0 |
| task-fb115ff3 | holdout | 21 | 360.0 | 720.0 | 720.0 | 1440.0 |
| task-9ba47583 | baseline | 179 | 119.9 | 120.2 | 240.0 | 960.0 |
| task-9ba47583 | holdout | 71 | 120.0 | 120.0 | 240.0 | 480.0 |

## Estimated missed-event risk checklist

### R1_silent_but_productive_runs
- Risk: The no-op label is structural (no substantive report line, no spawned handoff). A run that silently did real work (e.g. posted a reply, edited notes) is still labelled no-op; gating it away would miss that work.
- Holdout exposure: `{"scheduled_no_op_runs": 538, "of_which_gate_check_sh": 451, "of_which_gate_none": 87, "share_of_holdout_scheduled_runs_pct": 75.03}`
- Mitigation: Tighten only gates whose wake condition provably re-fires on unchanged state (content-aware checks). Leave tasks with semantic silent runs (research loops, supervision replies) unchanged.
- Residual: Medium for any blanket tightening; low when only state-diffing gates are tightened.

### R2_delayed_human_or_direct_request
- Risk: Batching routine agent chatter delays a message that actually needs a person's decision.
- Holdout exposure: `{"substantive_scheduled_runs_that_must_keep_waking": 150, "share_of_holdout_scheduled_runs_pct": 20.92}`
- Mitigation: Immediate path (no batching) for human-typed messages and for explicit approval/decision/urgent wording; batching only for routine agent-to-agent reports; nothing is marked read while batched, so no message is lost.
- Residual: Low; worst-case latency for a non-matching routine report equals the batch window (2h) plus the check cadence (15m).

### R3_unmeasured_handoff_cost
- Risk: Handoff (subagent) runs carry no recorded token usage, so savings exclude that layer and its share of total spend is unknown.
- Holdout exposure: `{"handoff_runs": 303, "handoff_canceled": 2, "handoff_failed": 1}`
- Mitigation: Report savings only on the measured scheduled layer; state the unmeasured layer explicitly.
- Residual: Absolute total savings could be understated.

### R4_zero_token_and_unpriced_runs
- Risk: Zero-token and unmeasured runs are counted but never priced, so capture-rate assumptions can overstate savings.
- Holdout exposure: `{"scheduled_zero_token_runs": 22, "scheduled_measured_tokens_runs": 695}`
- Mitigation: Expose the capture-rate assumption in the report (default 1.0) and show a conservative sensitivity (0.5) alongside.
- Residual: Directly proportional to the capture-rate assumption.

### R5_model_price_assumption
- Risk: No model name is recorded in the logs; all tokens are priced at one list price, so USD figures are modeled, not invoiced.
- Holdout exposure: `{"priced_models": 1, "list_price_input_per_mtok": 3.0}`
- Mitigation: Lead with price-independent ratios (no-op share of runs / tokens); label USD as potential.
- Residual: USD magnitude varies with the real model; ratios do not.

### R6_short_window_extrapolation
- Risk: Holdout is ~7 days; monthly projections multiply the observed window linearly.
- Holdout exposure: `{"holdout_days": 7.0176, "monthly_factor": 4.275}`
- Mitigation: Validate on a disjoint window and report both windows; quote the holdout window's own monthly factor.
- Residual: Seasonality or a policy change can move the rate.

## Assumptions

- Logs record no model name; all prompt tokens priced at one list price. USD = modeled estimate; ratios are price-independent.
- Savings label: potential savings (estimate, not guaranteed)
- Assumptions: `{"duplicate_call_recoverable_fraction": 0.5, "failure_prevention_rate": 1.0, "deterministic_capture_rate": 1.0, "threshold_savings_pct": 0.1, "period_days": null}`
