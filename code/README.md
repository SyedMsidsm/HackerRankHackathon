# Campaign budget agent

## Setup

Python 3.10+, `ffmpeg`/`ffprobe` on PATH (to sample video frames), and either an Anthropic API key or a logged-in Claude Code CLI
(`claude auth login`).

    pip install -r code/requirements.txt

Put the kickoff inputs in `dataset/` in the project root (beside the code). Set `ANTHROPIC_API_KEY` in the environment, or in a `.env`
file at the repository root (never commit or zip it).

With no key set, model calls go through `claude -p` with tools disabled (effort `low`), billed to the logged-in
plan. `CAMPAIGN_MODEL` overrides the model (default `claude-sonnet-5-5`). Token counts from the CLI include its
small fixed overhead, and the cost in the usage report is a list-price equivalent.

## Reproduce output.csv

    python code/main.py

Then evaluate it:

    python code/evaluation/main.py

To also compare with the worked samples:

    python code/main.py --input sample_marketing_requests.csv --out code/cache/sample_agent.csv
    python code/evaluation/main.py --samples code/cache/sample_agent.csv

`python code/main.py --offline` checks the plumbing without a key. It writes `code/cache/offline_check.csv`,
never `output.csv`.

## How it works

1. **Creative inspection** (`main.describe_media`): the model looks at every campaign still and at sampled video
   frames, once each. Audio is not analysed.
2. **Retrieval tools** (`tools.py`): brief, case scopes, deliveries, outcome and secondary reports, ad limits,
   comparisons, video segments and any delivery the question names. Records published after `as_of` are dropped.
   Code pools deliveries and computes cost per outcome, net value and the secondary rate. A greedy reference plan
   fills the best qualifying rows up to their caps.
3. **Planner** (`main.plan`): the model reads the question, the brief and the evidence, and decides the
   allocation, any extra constraint stated in the question, creative changes, comparison findings and tests, and
   the rationale.
4. **Guard** (`main.guard`): whatever the model proposes, code drops ineligible or unqualified rows, clamps to
   scope, ad, capacity and budget limits, and recomputes the unallocated amount. Metrics and evidence references
   are generated from the records, not from model text.

## Use of comparison results

Completed A/B records are joined to the case's deliveries and given to the planner with per-arm counts. It
reports both arms and may credit a creative element only when that element alone differs. Proposed tests state
arms, what is held fixed and a decision rule; cost is compared with the money left after the rollout.

## Evaluator

`evaluation/main.py` re-reads the databases and checks, per case: evidence (records belong to the case and
predate `as_of`), reasoning (metrics recount, comparisons point at real tests) and decision (eligibility, caps,
secondary limit, budget arithmetic). It writes `evaluation/evaluation.md`. It does not grade prose quality.

## Traces, cost, nondeterminism

`traces/<case_id>.json` holds the tool calls, the evidence bundle, the planner's reply, guard adjustments and
token usage. `evaluation/usage_report.md` is written by the full run. Responses are cached in `code/cache/`
(keyed by a hash of the request), so reruns with a cache are identical; a cold run can word things differently
and occasionally choose differently where the question leaves room. The guard's limits hold either way.
