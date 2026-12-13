"""Evaluate output.csv against the source databases. Writes evaluation/evaluation.md.

    python code/evaluation/main.py                       # scored run
    python code/evaluation/main.py --samples FILE.csv    # also compare with dataset/sample_output.csv

Checks every case on evidence, reasoning and decision. It re-reads the records itself
instead of trusting the agent's numbers.
"""
import argparse
import csv
import json
import re
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
import tools  # noqa: E402
from main import COLUMNS, TRACES, known_sources, evidence  # noqa: E402

csv.field_size_limit(10**9)


def report_dates():
    out = {}
    t = tools.tables()
    for table, key in (("outcome_reports", "report_id"), ("secondary_reports", "report_id"),
                       ("video_segment_metrics", "segment_report_id"), ("ad_limits", "limit_id")):
        out.update({r[key]: r["reported_on"] for r in t[table]})
    out.update({r["delivery_id"]: r["delivery_date"] for r in t["delivery_report"]})
    for r in t["ab_tests"]:
        out[r["comparison_id"]] = r["reported_on"]
    return out


def recompute(req, ad, sid):
    """Independent recount from the raw tables for one (ad, scope)."""
    spend = outcomes = num = den = 0
    pending = False
    for d in tools.rows("delivery_report", "scope_id", sid):
        if d["ad_id"] != ad or d["delivery_date"] > req["as_of"]:
            continue
        o = tools.latest(tools.rows("outcome_reports", "delivery_id", d["delivery_id"]), "event",
                         req["as_of"]).get(req["success_event"])
        if o and o["count"] is not None:
            outcomes += o["count"]
            spend += d["spend_usd"]
        s = tools.latest(tools.rows("secondary_reports", "delivery_id", d["delivery_id"]), "metric",
                         req["as_of"]).get(req["secondary_metric"])
        if s and s["numerator"] is not None:
            num += s["numerator"]
            den += s["denominator"]
        else:
            pending = True
    rate = 100 * num / den if den and not pending else None
    return spend, outcomes, rate


def evaluate(req, row):
    fails = {"evidence": [], "reasoning": [], "decision": []}
    bundle, perf, _ = evidence(req)
    cid = req["case_id"]
    try:
        cells = {k: json.loads(row[k]) for k in COLUMNS if k.endswith("_json")}
        assert all(isinstance(v, list) and all(isinstance(x, dict) for x in v) for v in cells.values())
        unallocated = float(row["unallocated_budget_usd"])
    except (ValueError, AssertionError):
        fails["decision"].append("malformed row")
        return fails, 0
    scopes = {s["scope_id"]: s for s in tools.rows("case_scopes", "case_id", cid)}

    # Evidence: brief and records from this case, nothing after the cutoff.
    known, dates = known_sources(req, bundle, perf), report_dates()
    refs = [r["source_id"] for r in cells["evidence_refs_json"]]
    if not bundle["brief"]["file"]:
        fails["evidence"].append("no brief for campaign")
    if cid not in refs:
        fails["evidence"].append("request not cited")
    for s in refs:
        if s not in known:
            fails["evidence"].append(f"{s} is not part of this case's records")
        if dates.get(s, "") > req["as_of"]:
            fails["evidence"].append(f"{s} is dated after as_of")

    # Reasoning: metrics equal a fresh recount; comparisons point at real, completed tests.
    for m in cells["decision_metrics_json"]:
        ad, sid = m["ad_variant_id"], m["scope"]["scope_id"]
        spend, outcomes, rate = recompute(req, ad, sid)
        p, s = m["primary"], m["secondary"]
        if p["value"] is not None:
            if req["objective"] == "cost_per_outcome":
                ok = outcomes and abs(p["value"] - spend / outcomes) < 0.011
            elif req["objective"] == "max_confirmed_outcomes":
                ok = p["value"] == outcomes
            else:
                # signed per-ad values quoted in the question or ad_limit reason override the request column
                lim = tools.ad_limit(sid, ad, req["as_of"])
                text = req["question"] + " " + (lim["reason"] if lim and lim.get("reason") else "")
                values = [float(req["outcome_value_usd"] or 0)] + [float(x) for x in re.findall(r"\$(\d+(?:\.\d+)?)", text)]
                ok = any(abs(p["value"] - (outcomes * (v - float(req["incentive_cost_usd"] or 0)) - spend)) < 0.011
                         for v in values)
            if not ok:
                fails["reasoning"].append(f"primary {ad}/{sid} does not recompute")
        if (s["value"] is None) != (rate is None) or (rate is not None and abs(s["value"] - rate) > 0.011):
            fails["reasoning"].append(f"secondary {ad}/{sid} does not recompute")
        if s["meets_limit"] != tools.meets(s["value"], s["operator"], s["limit"]):
            fails["reasoning"].append(f"meets_limit wrong for {ad}/{sid}")
    tests = {c["comparison_id"] for c in bundle["completed_comparisons"]}
    for c in cells["comparisons_json"]:
        if c["status"] == "analyzed" and (c["comparison_id"] not in tests or not c.get("finding")):
            fails["reasoning"].append("analyzed comparison without a matching completed test")
        if c["status"] == "proposed" and not (c.get("arms") and c.get("held_fixed") and c.get("decision_rule")):
            fails["reasoning"].append("proposed test lacks arms, fixed factors or decision rule")
    ads = {a["ad_id"] for a in bundle["ads"]}
    for c in cells["creative_recommendations_json"]:
        if c.get("ad_variant_id") not in ads | {None, "null"}:
            fails["reasoning"].append("creative recommendation names a foreign ad")
    if not row["rationale"].strip():
        fails["reasoning"].append("empty rationale")

    # Decision: eligibility, caps, secondary limit, budget arithmetic.
    total, per_scope = 0.0, {}
    for a in cells["allocations_json"]:
        ad, sid, usd = a["ad_variant_id"], a["scope"]["scope_id"], float(a["allocation_usd"])
        total += usd
        per_scope[sid] = per_scope.get(sid, 0) + usd
        if usd <= 0 or sid not in scopes or not scopes[sid]["eligible"]:
            fails["decision"].append(f"{sid} not an eligible placement for this case")
            continue
        spend, outcomes, rate = recompute(req, ad, sid)
        if not outcomes:
            fails["decision"].append(f"{ad}/{sid} funded without a confirmed primary result")
        if tools.meets(rate, req["secondary_operator"], float(req["secondary_limit_pct"])) is not True:
            fails["decision"].append(f"{ad}/{sid} funded without passing the secondary limit")
        lim = tools.ad_limit(sid, ad, req["as_of"])
        if lim and lim["max_spend_usd"] is not None and usd > lim["max_spend_usd"] + 1e-6:
            fails["decision"].append(f"{ad}/{sid} exceeds {lim['limit_id']}")
        if lim and lim["remaining_capacity"] is not None and outcomes and usd > lim["remaining_capacity"] * spend / outcomes + 1:
            fails["decision"].append(f"{ad}/{sid} exceeds remaining capacity")
    for sid, usd in per_scope.items():
        cap = scopes.get(sid, {}).get("max_spend_usd")
        if cap is not None and usd > cap + 1e-6:
            fails["decision"].append(f"{sid} exceeds its scope cap")
    budget = float(req["budget_usd"])
    if total > budget + 1e-6 or abs(budget - total - unallocated) > 0.011:
        fails["decision"].append("budget does not reconcile")
    return fails, total


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--requests", default="marketing_requests.csv")
    ap.add_argument("--output", default=str(tools.ROOT / "output.csv"))
    ap.add_argument("--report", default=str(HERE / "evaluation.md"))
    ap.add_argument("--samples", help="agent output for the sample requests")
    args = ap.parse_args()

    def read(path):
        with open(path, encoding="utf-8", newline="") as f:
            return {r["case_id"]: r for r in csv.DictReader(f)}

    reqs = tools.requests(args.requests)
    rows = read(args.output)
    sample_note = []
    if args.samples:
        ref, got = read(tools.DATA / "sample_output.csv"), read(args.samples)
        key = lambda s: sorted((x["ad_variant_id"], x["scope"]["scope_id"], float(x["allocation_usd"])) for x in json.loads(s))
        hit = [c for c in ref if c in got and key(got[c]["allocations_json"]) == key(ref[c]["allocations_json"])]
        miss = sorted(set(ref) - set(hit))
        sample_note = ["", "## Sample calibration", "",
                       f"Allocations identical to the worked plans: {len(hit)}/{len(ref)}."
                       + (f" Different: {', '.join(miss)}." if miss else "")]
    lines, passed = [], 0
    for req in reqs:
        cid = req["case_id"]
        if cid not in rows:
            lines.append(f"| {cid} | FAIL | - | no output row | - |")
            continue
        fails, total = evaluate(req, rows[cid])
        bad = [f"{k}: {'; '.join(v)}" for k, v in fails.items() if v]
        passed += not bad
        n = len(json.loads(rows[cid]["decision_metrics_json"]))
        reason = " / ".join(bad) if bad else (
            f"evidence in scope and before cutoff; {n} metric rows recompute; "
            f"${total:g} of ${float(req['budget_usd']):g} within eligibility, caps and limit")
        trace = f"traces/{cid}.json" if (TRACES / f"{cid}.json").exists() else "-"
        lines.append(f"| {cid} | {'FAIL' if bad else 'PASS'} | "
                     f"{' '.join(k[0].upper() + ('✗' if v else '✓') for k, v in fails.items())} | "
                     f"{reason.replace('|', '/')} | {trace} |")
    head = ["# Evaluation", "", f"Scored cases: {len(reqs)}. Passed: {passed}. Failed: {len(reqs) - passed}.", "",
            "Checks: **E**vidence (brief and records from the right case, nothing after as_of), "
            "**R**easoning (metrics recounted from the raw tables, comparisons and creative claims tied to real "
            "records), **D**ecision (eligibility, scope and ad caps, secondary limit, budget arithmetic). "
            "These are mechanical checks: they do not judge whether the prose is persuasive."]
    body = ["", "## Verdicts", "", "| case_id | verdict | E R D | reason | trace |", "|---|---|---|---|---|"]
    Path(args.report).write_text("\n".join(head + sample_note + body + lines) + "\n", encoding="utf-8", newline="\n")
    print(f"passed {passed}/{len(reqs)} -> {args.report}")
    if sample_note:
        print(sample_note[-1])


if __name__ == "__main__":
    main()
