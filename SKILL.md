---
name: agent-cost-auditor
description: Audit a normalized JSONL log of AI agent runs for wasted spend (no-op runs, duplicate work, failures, gate leaks) and produce a ranked fix plan with evidence and a >=10% savings-threshold verdict. Use when the user asks what their agents waste, how to cut agent token cost, or which scheduled runs are no-ops.
---

# Agent Cost Auditor

Deterministic, offline CLI (Python 3.9+, standard library only). It reads a
normalized JSONL/JSON log of agent runs and writes `audit-report.json` and
`audit-report.md`.

## When to use

- The user asks where agent token spend is wasted, or which scheduled runs are no-ops.
- The user wants a ranked "fix this first" list for their agent fleet.

## Run it

```bash
python3 auditor.py analyze <runs.jsonl> --out-dir out/
# optional: --pricing pricing.json --threshold 0.10 --period-days 30 --top 10
```

If the user has no normalized log yet, map their fields to the schema:
required `run_id`, `timestamp`, `status`; give `cost_usd` or `input_tokens/output_tokens`;
optional `agent`, `task`, `model`, `tool_calls`, `tool_call_fingerprints`,
`output_fingerprint`, `no_op`, `gate`.

## Report back

1. Lead with the price-independent ratios: no-op rate (runs), no-op share of prompt
   tokens, duplicate tool-call share.
2. Then the ranked top fixes with their evidence and monthly **potential** savings
   (always label as estimate, not guaranteed; cite the assumptions file).
3. State the >=10% threshold verdict and the main limitations (unmeasured layers,
   structural no-op label, list-price assumption).
