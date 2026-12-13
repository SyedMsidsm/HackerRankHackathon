# Are the Campaigns Working?

A budget-allocation agent for [HackerRank Orchestrate, December 2026](https://github.com/interviewstreet/hackerrank-orchestrate-december26).
It decides which ads to fund, where, and with how much, using only the evidence available at each request's decision date.

**The model plans; code does the arithmetic and enforces the limits.**

```mermaid
flowchart LR
    R[Request] --> T[Retrieval tools<br/>SQLite, briefs]
    M[Ad stills and video frames] --> V[Vision pass]
    T --> P[LLM planner]
    V --> P
    P --> G[Guard<br/>eligibility, caps, budget]
    G --> O[output.csv]
    O --> E[Evaluator<br/>recounts from raw tables]
```

| Part | File | What it does |
| --- | --- | --- |
| Retrieval and metrics | [`code/tools.py`](code/tools.py) | Loads records, drops anything published after `as_of`, computes cost per outcome, net value and the protected rate |
| Agent | [`code/main.py`](code/main.py) | Creative inspection, planning, limit guard, CSV writer, traces, cost report |
| Evaluator | [`code/evaluation/main.py`](code/evaluation/main.py) | Checks evidence, reasoning and decision for every case |
| Self-check | [`code/test_samples.py`](code/test_samples.py) | Verifies the computed plan against the worked samples, no API key needed |

## Status

- The computed reference plan (no model call) matches the allocations of all 37 worked sample plans.
- The full model run has not been performed from this repository yet, so no `output.csv`, scores or cost figures are published here.

## Quick start

Needs Python 3.10+, `ffmpeg` and `ffprobe` on PATH, and, for the model run, an Anthropic API key or a logged-in Claude Code CLI (`claude auth login`).

```bash
git clone https://github.com/SyedMsidsm/HackerRankHackathon.git
cd HackerRankHackathon
pip install -r code/requirements.txt
```

The dataset belongs to HackerRank and is not copied here. Get `dataset/` from the
[official repository](https://github.com/interviewstreet/hackerrank-orchestrate-december26) and put it in this folder.

```bash
python code/test_samples.py          # no key needed
echo "ANTHROPIC_API_KEY=your-key" > .env   # or: claude auth login
python code/main.py                  # writes output.csv
python code/evaluation/main.py       # writes code/evaluation/evaluation.md
```

On Windows, `./finish.ps1` runs all of it and builds `code.zip`.

Design notes, limits and nondeterminism: [`code/README.md`](code/README.md).
