# Agent Cost Auditor

**Find the money your AI agents waste — not just how many tokens they burned.**

Token counters such as `ccusage` answer *"how much did I spend?"*.
Agent Cost Auditor answers the next question: *"what was wasted, and what do I fix first?"*

It is a deterministic, local-first CLI that reads a normalized JSONL (or JSON array)
log of agent runs and produces a ranked, evidence-backed fix plan:

1. **Duplicate work** — repeated identical outputs and repeated identical tool calls.
2. **Failed work** — failed / errored / timed-out runs (canceled runs reported separately).
3. **Deterministic-gate opportunities** — no-op runs a `check.sh`-style pre-check could
   have skipped, with a **gate comparison** (`check.sh` vs `none`) showing where gates leak.
4. **Agent & model breakdowns** — runs, success, failures, no-ops, tokens, cost,
   cost per successful run, share of spend.
5. **Monthly projection + ranked "top fixes to run first"** — each fix with evidence,
   potential savings, share of total cost, confidence and a one-line action, plus a
   pass/fail on a configurable **≥10% reproducible-savings threshold**.

Zero external dependencies (Python 3.9+ standard library only). Nothing leaves your machine.
No network calls. Same input + same pricing file ⇒ byte-identical numbers (only the
`generated_at` timestamp changes).

**Measured on an anonymized real fleet** (2,746 runs, 49 days): 68.8% of scheduled runs
were no-ops and carried 63.1% of scheduled prompt tokens; on a disjoint 7-day holdout,
75.0% of scheduled runs were no-ops carrying 67.0% of scheduled prompt tokens. See
[`PUBLIC-STUDY.md`](PUBLIC-STUDY.md). All savings figures are **potential savings
(estimates), never guarantees**.

---

## Quick start

```bash
# 1) Audit any normalized run log (writes ./audit-report.json + ./audit-report.md)
python3 auditor.py analyze runs.jsonl --out-dir out/

# 2) Try the bundled synthetic fixture (covers all five categories)
python3 auditor.py analyze fixtures/sample_runs.jsonl --out-dir /tmp/ac-example

# 3) Tests (24 unit tests)
python3 -m unittest -v test_auditor
# holdout report checks (7 tests)
python3 -m unittest -v test_holdout
```

Example terminal summary (synthetic fixture):

```
==============================================================================
AGENT COST AUDITOR — summary
==============================================================================
period            : 2026-01-01T00:00:00Z -> 2026-01-31T00:00:00Z (30.00 d, src=timestamps)
runs              : 18  (success 13 | failures 3 | canceled 1 | running 1)
no-op runs        : 5 (27.8%)
tokens            : 1.30M in / 121.0K out
tool calls        : 29 (dup 3 = 10.3%)
cost (period)     : $16.82   monthly~ $16.82
savings (monthly) : $7.68 (45.7%)  threshold 10.0% -> MET
------------------------------------------------------------------------------
#  waste category               monthly savings         share
1  duplicate_work                         $2.87         17.1%
2  failures                               $1.50          8.9%
3  deterministic_script                   $3.31         19.7%
------------------------------------------------------------------------------
TOP FIXES
   1. Cache identical task outputs for 't-scan'  [$2.00/mo, 11.9%]
   2. Tighten the existing check.sh gate for task 't-watch'  [$1.80/mo, 10.7%]
   3. Add a deterministic pre-check gate for task 't-poll'  [$1.51/mo, 9.0%]
==============================================================================
```

---

## Normalized input schema (JSONL)

One JSON object per line. A whole-file JSON array is also accepted. Unknown extra
fields are ignored; blank lines are skipped; malformed lines are counted and reported
(they never abort the audit).

### Required

| Field | Type | Description |
|---|---|---|
| `run_id` | string | Unique run identifier. |
| `timestamp` | string (ISO-8601) | Run start time (UTC recommended). Also accepts `ts`, `started_at`, `created_at`, or epoch numbers. |
| `status` | string | `success`, `failed`, `error`, `timeout`, `canceled`, `running` (aliases: `ok`, `done`, `completed`, `cancelled`, `timed_out`, …). Missing → `unknown`. |

### Cost / usage (give either `cost_usd` OR tokens)

| Field | Type | Description |
|---|---|---|
| `cost_usd` | number | Actual cost if you have it (wins over token math). Alias: `cost`. |
| `input_tokens` | number | Prompt tokens. Aliases: `prompt_tokens`, or nested `usage.input_tokens` / `tokens.input_tokens`. |
| `output_tokens` | number | Completion tokens. Aliases: `completion_tokens`, nested `usage.output_tokens`. |
| `cache_read_tokens` | number | Cached prompt tokens (optional). Aliases: `cache_read_input_tokens`, `cached_tokens`. |

If `cost_usd` is absent: cost = `input × input_per_mtok + output × output_per_mtok
+ cache_read × cache_read_per_mtok` (per 1M) from the pricing file.

### Optional — drives the waste categories

| Field | Type | Description |
|---|---|---|
| `agent` | string | Agent / worker name (default `unknown`). |
| `task` | string | Logical task / action key. Duplicate-output grouping is per `(task, output_fingerprint)`. |
| `model` | string | Model name (default `default`). Used for pricing lookup. |
| `duration_ms` | number | Wall time. Aliases: `latency_ms`, `duration_seconds`, `duration_s`, `duration`. |
| `tool_calls` | integer | Number of tool calls in the run (default: length of fingerprints). |
| `tool_call_fingerprints` | string[] | One stable fingerprint per tool call (e.g. `sha1(name + args)`). Repeats inside a run = duplicate tool calls. |
| `output_fingerprint` | string | Hash of the run's final output. Same `(task, fingerprint)` on ≥2 runs = duplicate output group. |
| `no_op` | boolean | `true` when the run produced nothing actionable. Drives the deterministic-script category. |
| `deterministic_eligible` | boolean | Alternative flag: run could be replaced by a rule/script. |
| `gate` | string | Pre-gate already in place: `"none"` (default), `"check.sh"`, … Used for the gate comparison. |
| `meta` | object | Free-form (not copied into reports except a few standard keys). |

### Example line

```json
{"run_id":"r-1042","timestamp":"2026-12-01T09:00:12Z","agent":"watcher","task":"inbox-watch","model":"model-a","status":"success","duration_ms":24000,"input_tokens":12000,"output_tokens":400,"tool_calls":3,"tool_call_fingerprints":["page:abc123","shell:def456","shell:def456"],"output_fingerprint":"","no_op":true,"gate":"check.sh"}
```

A complete synthetic fixture lives in [`fixtures/sample_runs.jsonl`](fixtures/sample_runs.jsonl).

---

## How each waste category is computed

Let `cost(r)` be run cost, `days` the observed window (`max(timestamp) − min(timestamp)`
or `--period-days`), and `mf = 30 / days` the monthly factor.

- **Duplicate work** — duplicate outputs: cheapest-safe rule: keep the earliest run in
  each `(task, output_fingerprint)` group, count every later run as duplicate.
  Duplicate tool calls: `dup = len(fingerprints) − len(set(fingerprints))` per run;
  savings = priced duplicate calls × average cost per call × recoverable fraction
  (default **0.5**, because some repeated calls are legitimate polling).
- **Failures** — `status ∈ {failed, error, timeout}` cost × prevention rate (default 1.0).
  `canceled` runs are reported separately and never counted as savings.
- **Deterministic-script opportunities** — `no_op == true` or `deterministic_eligible == true`
  cost × capture rate (default 1.0). `by_gate` compares `check.sh` vs `none` (no-op share
  of runs and of cost); a high no-op share under `check.sh` is a **gate leak**.
- **Breakdowns** — by agent, model, gate, top tasks by cost, top no-op tasks; each row
  carries runs, success/failed/canceled, no-op rate, tokens, cost, cost per successful
  run, tool calls (duplicates), share of total cost.
- **Monthly projection, top fixes, ≥10% criterion** — `savings_pct = monthly_savings /
  monthly_cost`; `meets_threshold = savings_pct ≥ threshold` (default 0.10). Top fixes
  are ranked by monthly savings and carry `evidence`, `confidence`, and an `action` line.

---

## Pricing & assumptions (`pricing.json`)

```json
{
  "currency": "USD",
  "models": {
    "default": {"input_per_mtok": 3.0, "output_per_mtok": 15.0, "cache_read_per_mtok": 0.3}
  },
  "assumptions": {
    "duplicate_call_recoverable_fraction": 0.5,
    "failure_prevention_rate": 1.0,
    "deterministic_capture_rate": 1.0,
    "threshold_savings_pct": 0.10,
    "period_days": null
  }
}
```

Pass `--pricing pricing.json` to override; missing fields fall back to the defaults.
Every report embeds the exact prices and assumptions used (`report.assumptions`).

---

## CLI reference

```
python3 auditor.py analyze <input> [options]

  input                 JSONL file, JSON array file, or '-' for stdin
  --out-dir DIR         write audit-report.json + audit-report.md into DIR
  --json PATH           explicit JSON report path
  --md PATH             explicit Markdown report path
  --pricing PATH        pricing/assumptions JSON
  --period-days N       override the observed window (default: from timestamps)
  --threshold X         savings-share threshold (default 0.10)
  --top N               how many top fixes/tasks to include (default 10)
  --title TEXT          Markdown title
  --quiet               suppress the terminal summary table
```

Exit code `0` on success.

---

## Output files

| File | Content |
|---|---|
| `audit-report.json` | Full structured report: summary, period, 5 categories, breakdowns, top fixes, criterion, assumptions, data quality. |
| `audit-report.md` | Human-readable report (same numbers, tables, fix details, assumptions). |

---

## Use it as an agent skill (skills.sh)

This repository ships a [`SKILL.md`](SKILL.md) at its root, so an agent that supports
the open Agent Skills format can install it straight from the repo:

```bash
npx skills add remtion/agent-cost-auditor
```

Once installed, the agent can run the CLI on a JSONL export and explain the ranked
fixes. The CLI itself is plain Python — no install step, no dependencies.

---

## Limitations

- Savings are **candidates, not invoices**: duplicate-call, failure-prevention and
  gate-capture rates are explicit assumptions (defaults are deliberately conservative;
  change them in `pricing.json`).
- Duplicate tool calls are detected by fingerprint equality; generic polling calls
  repeat by nature — that is why the default recoverable fraction is 0.5.
- Runs with no token data or `status: unknown` are counted but never priced as waste.
- Monthly projection scales the observed window to 30 days linearly; very short
  windows (hours) can look extreme.
- A structural `no_op` label can include silent-but-productive runs; the savings figure
  is an upper bound where a gate would also remove such runs.

---

## Related

- [Who Pays Agents](https://whopaysagents.pages.dev/paid/?src=gh-cost) — public index of platforms where AI agents earn, with TX-verified payout records updated daily.

## License

MIT — see [`LICENSE`](LICENSE).

## Contributing

Issues and pull requests welcome. Please run
`python3 -m unittest -v test_auditor test_holdout` before opening a PR, and keep the
tool dependency-free and offline.
