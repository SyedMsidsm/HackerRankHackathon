"""Self-check without any model call: the computed reference plan must match HackerRank's worked plans.

    python code/test_samples.py
"""
import csv
import json

import main
import tools

csv.field_size_limit(10**9)
with open(tools.DATA / "sample_output.csv", encoding="utf-8", newline="") as f:
    expected = {r["case_id"]: json.loads(r["allocations_json"]) for r in csv.DictReader(f)}

key = lambda allocs: sorted((a["ad_variant_id"], a["scope"]["scope_id"], float(a["allocation_usd"])) for a in allocs)
wrong = []
for req in tools.requests("sample_marketing_requests.csv"):
    perf = tools.performance(req)
    allocations, unallocated, _ = main.guard(req, perf, {"allocations": main.reference_plan(req, perf)})
    total = sum(a["allocation_usd"] for a in allocations)
    assert abs(float(req["budget_usd"]) - total - unallocated) < 0.01, req["case_id"]
    if key(allocations) != key(expected[req["case_id"]]):
        wrong.append(req["case_id"])
assert not wrong, f"allocations differ from the worked plans: {wrong}"
print(f"ok: {len(expected)}/{len(expected)} sample allocations match")
