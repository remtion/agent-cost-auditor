# Agent Cost Auditor — Study: 42-day baseline vs 7-day holdout

**Question.** In a real fleet of scheduled AI-agent runs, how much of the measured
agent token spend goes to runs that produce nothing actionable (no-ops), and does a
simple deterministic gate (`check.sh`-style pre-check) leave money on the table?

**Short answer.** In an anonymized snapshot of 2,746 agent runs (49.0 days), **68.8% of
scheduled runs** were no-ops, and they carried **63.1% of scheduled prompt tokens**.
On a disjoint 7-day holdout the signal was at least as strong: **75.0% of scheduled
runs** were no-ops, carrying **67.0% of scheduled prompt tokens**. Potential savings
from gating no-op runs are estimated at **~63% of modeled scheduled cost on the
baseline window and ~68% on the holdout window** (estimate, not a guarantee).

Everything below is computed from anonymized run metadata only (no prompts, no
message text, no names). All USD figures are **potential savings (estimates)** priced
at one list price, because the logs record no model name.

---

## 1. Data and split

| Item | Value |
|---|---|
| Snapshot | 2026-11-12T00:00:13Z → 2026-12-31T00:31:57Z (49.02 days) |
| Records | 2,746 = 1,659 scheduled runs + 1,087 handoff (subagent) runs |
| Baseline window | first 42.0 days (2026-11-12 → 2026-12-24T00:00:13Z) |
| Holdout window | last 7.02 days (2026-12-24T00:00:13Z → 2026-12-31T00:31:57Z) |
| Anonymization | task names → `task-<sha256[:8]>`; tool calls and outputs → hash fingerprints |

Definitions: *scheduled run* = a scheduled-action turn of the main agent; *handoff run*
= a subagent task (its token usage is not recorded, so it is counted but not priced);
*no-op* = a scheduled run whose log has no substantive report line and that did not
spawn a handoff child. A no-op is a **structural** label: a run that did silent work
(e.g. posted a reply, edited a note) is still counted here.

---

## 2. Headline metrics

| Metric | Baseline (42.0 d) | Holdout (7.02 d) |
|---|---:|---:|
| Total runs | 1,726 | 1,020 |
| Scheduled runs | 942 | 717 |
| Handoff runs | 784 | 303 |
| Scheduled no-op runs | 603 | 538 |
| **Scheduled no-op rate** | **64.01%** | **75.03%** |
| Scheduled prompt tokens | 476,588,079 | 335,492,255 |
| No-op prompt tokens | 287,194,953 | 224,869,040 |
| **No-op share of scheduled prompt tokens** | **60.26%** | **67.03%** |
| Modeled scheduled cost (period) | $1,437.41 | $1,008.91 |
| Potential deterministic-script savings (period) | $865.18 | $675.87 |
| Potential total savings, monthly equivalent (estimate) | $645.76 | $2,937.80 |
| Savings share of modeled scheduled cost | 62.89% | 68.11% |
| Meets ≥10% reproducible-savings criterion | yes | yes |

Potential savings are **estimates, not guarantees**: prompt tokens are priced at
$3.00 per MTok input / $15.00 per MTok output (list price) and the gate-capture
assumption is 1.0. Monthly figures linearly scale the observed window to 30 days
(the 7-day holdout factor is 4.275×, so its monthly-equivalent is an extrapolation).

**Holdout verdict.** The disjoint last-7-days window reproduces the baseline signal
on its own: no-op rate **+11.02 pp** (64.01% → 75.03%), no-op token share **+6.77 pp**
(60.26% → 67.03%). The ≥10% threshold is met on the holdout window alone.

---

## 3. Gate comparison (scheduled runs only)

| Window | Gate | Runs | No-op runs | No-op rate |
|---|---|---:|---:|---:|
| Baseline | `check.sh` present | 495 | 301 | 60.81% |
| Baseline | no gate | 447 | 302 | 67.56% |
| Holdout | `check.sh` present | 564 | 451 | 79.96% |
| Holdout | no gate | 153 | 87 | 56.86% |

A gate existing is not the same as a gate working. In the holdout window the
`check.sh` bucket was dominated by one high-frequency action that woke on every
"anything unread" signal even when the run ended silent, so its no-op rate rose to
79.96%. In the baseline window the same bucket was 60.81%.

**Top no-op tasks (anonymized ids, holdout):**

| Task | Runs | No-op runs | No-op rate | No-op prompt tokens | Gate |
|---|---:|---:|---:|---:|---|
| task-e2db3451 | 465 | 419 | 90.11% | 156,433,564 | check.sh |
| task-fb115ff3 | 22 | 18 | 81.82% | 11,515,566 | none |
| task-f5eb9165 | 14 | 13 | 92.86% | 7,657,180 | none |
| task-032347db | 24 | 15 | 62.50% | 7,653,669 | none |
| task-9ba47583 | 72 | 20 | 27.78% | 7,534,932 | check.sh |

Baseline top-3 for comparison: task-e2db3451 256 runs / 215 no-op (83.98%, check.sh),
task-9ba47583 180 / 40 (22.22%, check.sh), task-fb115ff3 46 / 37 (80.43%, none).

---

## 4. Detection-latency limits

Wake-to-wake gaps (minutes) of scheduled runs. An event arriving just after a wake
is seen at the next wake or check, so the p95 gap is the p95 detection-latency
limit of the current cadence.

| Scope | Window | Gaps | p50 | p90 | p95 | Max |
|---|---|---:|---:|---:|---:|---:|
| all scheduled | baseline | 941 | 26.0 | 120.1 | 240.2 | 1,290.2 |
| all scheduled | holdout | 716 | 14.6 | 30.0 | 30.0 | 387.3 |
| task-e2db3451 | baseline | 255 | 30.0 | 60.0 | 60.1 | 449.9 |
| task-e2db3451 | holdout | 464 | 15.0 | 30.0 | 30.0 | 390.0 |
| task-fb115ff3 | baseline | 45 | 360.0 | 720.0 | 720.0 | 1,080.0 |
| task-fb115ff3 | holdout | 21 | 360.0 | 720.0 | 720.0 | 1,440.0 |
| task-9ba47583 | baseline | 179 | 119.9 | 120.2 | 240.0 | 960.0 |
| task-9ba47583 | holdout | 71 | 120.0 | 120.0 | 240.0 | 480.0 |

Reading: task-e2db3451 wakes almost every 15–30 minutes (p95 = 30.0 min) — a 15-minute
check that fires on every non-empty queue. The 6-hour research loop (task-fb115ff3)
has a p95 of 720 minutes and the 2-hour supervision loop (task-9ba47583) a p95 of
240 minutes.

---

## 5. Estimated missed-event risk checklist (holdout exposure)

| Risk | Holdout exposure | Mitigation | Residual |
|---|---|---|---|
| Structural no-op label: silent-but-productive runs (posted a reply, edited a note) still count as no-op | 538 no-op runs (451 with check.sh, 87 with none) | Tighten only gates that provably re-fire on unchanged state (content-aware checks); leave semantic silent loops unchanged | medium for blanket tightening, low for state-diffing gates |
| Batching routine chatter could delay a message that needs a human decision | 150 substantive scheduled runs (20.92% of holdout scheduled runs) must keep waking | Immediate path for human messages and explicit approval/decision/urgent wording; batched items are not marked read, so nothing is lost | low; worst case = batch window + check cadence |
| Handoff (subagent) token usage is unmeasured | 303 handoff runs (300 success, 2 canceled, 1 failed) | Report savings on the measured scheduled layer only | absolute savings may be understated |
| Zero-token / unpriced runs | 22 zero-token scheduled runs; 695 measured | Expose the capture-rate assumption; show a conservative sensitivity | proportional to assumption |
| Single list price (no model name in logs) | 1 priced model, $3.00/MTok input | Lead with price-independent ratios | USD magnitude varies, ratios do not |
| 7-day holdout extrapolation | 7.02 days, monthly factor 4.275× | Report both windows; quote the holdout's own factor | seasonality can move the rate |

---

## 6. Limitations and what is NOT claimed

- **Not a guarantee of savings.** "Potential savings" is an estimate: no-op cost ×
  capture-rate assumption (1.0) at list prices.
- **Handoff tokens are unmeasured** (not recorded in readable logs), so total spend
  across all layers is unknown.
- **Model name is not recorded**; all tokens use one list price.
- **No-op is structural**, so the savings figure is an upper bound wherever a gate
  would also remove silent-but-productive runs.
- **Small holdout** (7.02 days, 717 scheduled runs, one snapshot).

---

## 7. Reproduce

Analyzer tests run offline on the bundled synthetic fixtures:

```bash
python3 -m unittest -v test_auditor    # 24 tests for the analyzer
python3 -m unittest -v test_holdout    # 7 tests for the committed holdout report
```

The committed `holdout/holdout-report.json` / `.md` are the deterministic output of
`holdout_validate.py` on an anonymized fleet snapshot (2,746 run-metadata records; no
prompts, no names, no message text). That snapshot is not redistributed. To run the
42-day / 7-day split on your own fleet, export an anonymized run-metadata JSONL in the
normalized schema and pass it with `--data`:

```bash
python3 holdout_validate.py --data data/anonymized-baseline.jsonl   # writes holdout/holdout-report.json + .md
```

Outputs: `holdout/holdout-report.json`, `holdout/holdout-report.md`.
