"""Campaign budget agent: retrieve evidence -> LLM plans -> code enforces limits -> output.csv.

    python code/main.py
"""
import argparse
import base64
import csv
import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
from concurrent.futures import ThreadPoolExecutor
from functools import lru_cache
from pathlib import Path

import tools

CODE = Path(__file__).resolve().parent
ROOT = tools.ROOT
CACHE = CODE / "cache"
TRACES = CODE / "traces"
MODEL = os.environ.get("CAMPAIGN_MODEL", "claude-sonnet-5-5")
COLUMNS = ["case_id", "allocations_json", "unallocated_budget_usd", "decision_metrics_json",
           "creative_recommendations_json", "comparisons_json", "evidence_refs_json", "rationale"]

PLAN_SYSTEM = """You are a media-planning agent. One client request and the evidence retrieved for it (all cut off at as_of) are given as JSON. Decide the budget allocation and explain it.

Rules for the plan:
- Fund only rows with fundable=true (eligible scope, confirmed primary metric, secondary limit confirmed met). Pending, missing or failing secondary results cannot be funded.
- Per allocation respect cap_usd (null = no recorded cap). Ads in the same scope share scope_cap_usd. Total must not exceed budget_usd. Unsupported money stays unallocated.
- reference_plan is a greedy computation: best qualifying rows by efficiency, filled to their caps. Follow it unless the question, brief or evidence gives a concrete reason to differ (an ad approved for only one context, a shared cap across ads, a newer limit stated in the question, a minimum outcome count for unproven options, "one creative/one booking only", a creative that does not match the placement, a test that needs budget held back). If you differ, say why in the rationale.
- Constraints stated in the question are binding. Report them in extra_caps so they are enforced. If the question supplies per-ad outcome values or signed contributions effective by as_of, report them in value_per_outcome_usd.
- Never infer a creative-element effect from a comparison where more than that element differs. Never pick on clicks or video engagement; qualifying outcomes decide.
- Video timestamps, image details and copy lines you cite must appear in the evidence given.
- Propose a future A/B test only if it would change the plan or the question asks. If the question gives test prices, floors, fees, sample sizes or dates, compute estimated_cost_usd (both arms plus one-time fees) and fits_deadline (delivery days plus review days, start date is day zero).

Return ONLY a JSON object:
{"allocations":[{"ad_variant_id":"ad_..","scope_id":"scope_..","allocation_usd":0}],
"extra_caps":[{"ad_ids":["ad_.."],"scope_id":null,"max_usd":0,"reason":""}],
"value_per_outcome_usd":{},
"creative_recommendations":[{"ad_variant_id":"ad_.. or null","element":"","proposed_change":"","reference":"timestamp, image detail or copy line","reason":"","source_id":""}],
"comparisons":[{"status":"analyzed|proposed","comparison_id":"ab-test_.. or null","arms":[""],"varied":[""],"held_fixed":[""],"finding":"(analyzed) both arms, primary and secondary, which met the limit, what is pending","decision_rule":"(proposed)","estimated_cost_usd":null,"fits_deadline":null}],
"evidence_notes":[{"source_id":"","detail":"the claim this record supports"}],
"rationale":"3-5 plain sentences answering the client's actual question with the key numbers, including any arithmetic it asks for"}
Omit estimated_cost_usd / fits_deadline when the request does not call for them. Use [] when there is nothing to say."""

MEDIA_SYSTEM = """Describe this ad creative for a media planner. State only what is visible: setting, people, products, on-screen text (quote it exactly), and any branded location or offer. For video frames, label each observation with the frame timestamp. Under 150 words."""


def load_env():
    env = ROOT / ".env"
    if env.exists():
        for line in env.read_text(encoding="utf-8-sig").splitlines():
            key, sep, val = line.partition("=")
            if sep and not key.startswith("#"):
                os.environ.setdefault(key.strip(), val.strip().strip("\"'"))


@lru_cache(maxsize=1)
def client():
    import anthropic
    return anthropic.Anthropic(max_retries=6, timeout=180)


def has_key():
    return bool(os.environ.get("ANTHROPIC_API_KEY") or os.environ.get("ANTHROPIC_AUTH_TOKEN"))


def claude_cli():
    """The Claude Code executable, used when no API key is set (bills the logged-in claude.ai plan)."""
    shim = shutil.which("claude")
    if not shim:
        return None
    exe = Path(shim).parent / "node_modules" / "@anthropic-ai" / "claude-code" / "bin" / "claude.exe"
    return str(exe) if exe.exists() else shim


def complete(system, content, max_tokens, effort):
    """One model call -> (text, input_tokens, output_tokens)."""
    if has_key():
        msg = client().messages.create(model=MODEL, max_tokens=max_tokens, system=system,
                                       messages=[{"role": "user", "content": content}],
                                       extra_body={"output_config": {"effort": effort}})
        text = "".join(b.text for b in msg.content if b.type == "text")
        return text, msg.usage.input_tokens, msg.usage.output_tokens
    # Instructions go in the message: multi-line command-line arguments are fragile on Windows.
    message = {"role": "user", "content": [{"type": "text", "text": system}, *content]}
    run = subprocess.run(
        [claude_cli(), "-p", "--model", MODEL, "--effort", effort, "--input-format", "stream-json",
         "--output-format", "stream-json", "--verbose", "--tools", "", "--setting-sources", "",
         "--strict-mcp-config", "--no-session-persistence",
         "--system-prompt", "Follow the instructions in the first text block exactly."],
        input=json.dumps({"type": "user", "message": message}) + "\n", capture_output=True,
        encoding="utf-8", timeout=300, cwd=tempfile.gettempdir())
    events = [json.loads(x) for x in run.stdout.splitlines() if x.startswith("{")]
    res = next((e for e in events if e.get("type") == "result"), None)
    if res is None or res.get("is_error"):
        raise RuntimeError(f"claude CLI failed: {(res or {}).get('result') or run.stderr[-300:]}")
    u = res["usage"]
    tin = sum(u.get(k) or 0 for k in ("input_tokens", "cache_creation_input_tokens", "cache_read_input_tokens"))
    return res["result"], tin, u["output_tokens"]


def cached_call(path, system, content, max_tokens, parse, effort):
    """One model call, cached on disk by a hash of everything sent."""
    key = hashlib.sha256(json.dumps([MODEL, system, content, max_tokens, effort], sort_keys=True).encode()).hexdigest()
    if path.exists():
        hit = json.loads(path.read_text(encoding="utf-8"))
        if hit["key"] == key:
            return hit
    tin = tout = calls = 0
    for attempt in range(3):
        text, i, o = complete(system, content, max_tokens, effort)
        calls += 1
        tin += i
        tout += o
        try:
            result = parse(text)
            break
        except (ValueError, KeyError, TypeError):
            if attempt == 2:
                raise
            max_tokens *= 2
    hit = {"key": key, "result": result, "calls": calls, "input_tokens": tin, "output_tokens": tout, "model": MODEL}
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(hit, ensure_ascii=False), encoding="utf-8")
    return hit


def image_block(data, media_type):
    return {"type": "image", "source": {"type": "base64", "media_type": media_type,
                                        "data": base64.b64encode(data).decode()}}


def media_content(path):
    if path.suffix.lower() != ".mp4":
        data = path.read_bytes()
        kind = "image/png" if data[:4] == b"\x89PNG" else "image/webp" if data[8:12] == b"WEBP" else "image/jpeg"
        return [image_block(data, kind), {"type": "text", "text": "Describe this still."}]
    dur = float(subprocess.check_output(["ffprobe", "-v", "error", "-show_entries", "format=duration",
                                         "-of", "csv=p=0", str(path)]).strip())
    times = sorted({0.3, 1.5, 3.5} | {round(dur * i / 8, 1) for i in range(1, 8)})
    content = []
    with tempfile.TemporaryDirectory() as tmp:
        for i, t in enumerate(x for x in times if x < dur):
            frame = Path(tmp) / f"{i}.jpg"
            subprocess.run(["ffmpeg", "-v", "error", "-ss", str(t), "-i", str(path), "-frames:v", "1",
                            "-vf", "scale=384:-2", str(frame)], check=True)
            if frame.exists():
                content += [{"type": "text", "text": f"Frame at {t}s:"}, image_block(frame.read_bytes(), "image/jpeg")]
    return content + [{"type": "text", "text": f"Video length {dur:.1f}s. Audio is not available."}]


def describe_media(rel):
    path = tools.DATA / rel
    out = CACHE / "media" / (path.parent.name + "__" + path.name + ".json")
    if out.exists():
        return json.loads(out.read_text(encoding="utf-8"))
    return cached_call(out, MEDIA_SYSTEM, media_content(path), 2000, str.strip, "low")


def campaign_media(req):
    return sorted({a["media_path"] for a in tools.rows("ads", "campaign_id", req["campaign_id"])
                   if a["media_path"] and a["ad_source"] == "campaign" and (tools.DATA / a["media_path"]).exists()})


def reference_plan(req, perf):
    left = float(req["budget_usd"])
    scope_left, plan = {}, []
    for r in sorted(filter(tools.fundable, perf), key=tools.efficiency, reverse=True):
        sid = r["scope_id"]
        room = scope_left.get(sid, r["scope_cap_usd"])
        amt = min(x for x in (left, room, tools.cap_for(r)) if x is not None)
        if amt <= 0:
            continue
        plan.append({"ad_variant_id": r["ad_variant_id"], "scope_id": sid, "allocation_usd": round(amt, 2)})
        left -= amt
        if room is not None:
            scope_left[sid] = room - amt
    return plan


def evidence(req):
    """Run the retrieval tools and build the compact bundle the planner reads."""
    log = []

    def call(name, fn, *args):
        result = fn(*args)
        log.append({"tool": name, "case_id": req["case_id"], "records": len(result) if result else 0})
        return result

    brief_name, brief = call("get_brief", tools.get_brief, req["campaign_id"])
    perf = call("query_performance", tools.performance, req)
    ads = []
    media = {}
    for a in call("get_ads", tools.rows, "ads", "campaign_id", req["campaign_id"]):
        if a["ad_source"] != "campaign":
            continue
        entry = {"ad_id": a["ad_id"], "copy": a["ad_copy"], "cta": a["cta"], "media": a["media_path"] or "text only"}
        if a["media_path"] and (CACHE / "media").exists():
            key = Path(a["media_path"])
            hit = CACHE / "media" / (key.parent.name + "__" + key.name + ".json")
            if hit.exists():
                media[a["media_path"]] = json.loads(hit.read_text(encoding="utf-8"))["result"]
        ads.append(entry)
    table = []
    for r in perf:
        row = {k: r[k] for k in ("ad_variant_id", "scope_id", "eligible", "scope_cap_usd", "spend_usd",
                                 "qualifying_outcomes", "cost_per_outcome", "impressions", "clicks",
                                 "funnel", "secondary_counts", "deliveries", "ad_limit")}
        row["primary"] = r["primary"]
        row["secondary_value"] = r["secondary"]["value"]
        row["meets_limit"] = r["secondary"]["meets_limit"]
        row["cap_usd"] = tools.cap_for(r)
        row["fundable"] = bool(tools.fundable(r))
        table.append(row)
    scope_ids = {r["scope_id"] for r in perf}
    bundle = {
        "request": {k: v for k, v in req.items() if v != ""},
        "brief": {"file": brief_name, "text": brief},
        "scopes": call("get_scopes", tools.rows, "case_scopes", "case_id", req["case_id"]),
        "performance": table,
        "reference_plan": reference_plan(req, perf),
        "ads": ads,
        "media_descriptions": media,
        "completed_comparisons": call("get_ab_tests", tools.ab_findings, req, perf),
        "video_segments": call("get_video_segments", tools.segments, req, perf),
        "records_named_in_question": call("get_named_records", tools.referenced_records, req),
    }
    assert scope_ids <= {s["scope_id"] for s in bundle["scopes"]}
    return bundle, perf, log


def parse_json(text):
    start, end = text.find("{"), text.rfind("}")
    obj = json.loads(text[start:end + 1])
    obj["allocations"], obj["rationale"]
    return obj


def plan(req, bundle):
    content = [{"type": "text", "text": json.dumps(bundle, ensure_ascii=False, separators=(",", ":"))}]
    return cached_call(CACHE / "plans" / f"{req['case_id']}.json", PLAN_SYSTEM, content, 8000, parse_json, "low")


def money(x):
    x = round(float(x), 2)
    return int(x) if x == int(x) else x


def dicts(value):
    return [v for v in value or [] if isinstance(v, dict)]


def guard(req, perf, proposal):
    """Enforce eligibility, secondary limit, caps and budget on whatever the model proposed."""
    notes = []
    values = {k: float(v) for k, v in (proposal.get("value_per_outcome_usd") or {}).items()
              if isinstance(v, (int, float))}
    if req["objective"] == "net_value" and values:
        incentive = float(req["incentive_cost_usd"] or 0)
        for r in perf:
            v = values.get(r["ad_variant_id"])
            if v is not None and r["primary"]["value"] is not None:
                r["primary"]["value"] = round(r["qualifying_outcomes"] * (v - incentive) - r["settled_spend_usd"], 2)
    by_key = {(r["ad_variant_id"], r["scope_id"]): r for r in perf}
    extra = [dict(c, left=float(c["max_usd"])) for c in dicts(proposal.get("extra_caps"))
             if isinstance(c.get("max_usd"), (int, float))]
    left = float(req["budget_usd"])
    used_scope, used_row, allocations = {}, {}, {}
    for a in dicts(proposal.get("allocations")):
        sid = a.get("scope_id") or (a.get("scope") or {}).get("scope_id")
        key = (a.get("ad_variant_id"), sid)
        r = by_key.get(key)
        if not r or not tools.fundable(r):
            notes.append(f"dropped {key}: not an eligible qualifying row")
            continue
        want = max(0.0, float(a.get("allocation_usd") or 0))
        amt = min(want, left)
        if r["scope_cap_usd"] is not None:
            amt = min(amt, r["scope_cap_usd"] - used_scope.get(sid, 0))
        if tools.cap_for(r) is not None:
            amt = min(amt, tools.cap_for(r) - used_row.get(key, 0))
        matching = [c for c in extra if (not c.get("ad_ids") or key[0] in c["ad_ids"])
                    and c.get("scope_id") in (None, "", sid)]
        for c in matching:
            amt = min(amt, c["left"])
        amt = round(max(amt, 0), 2)
        if amt < want:
            notes.append(f"clamped {key} from {want:g} to {amt:g}")
        if amt <= 0:
            continue
        left -= amt
        used_scope[sid] = used_scope.get(sid, 0) + amt
        used_row[key] = used_row.get(key, 0) + amt
        for c in matching:
            c["left"] -= amt
        allocations[key] = allocations.get(key, 0) + amt
    out = [{"ad_variant_id": ad, "scope": {"scope_id": sid}, "allocation_usd": money(v)}
           for (ad, sid), v in allocations.items()]
    return out, money(float(req["budget_usd"]) - sum(allocations.values())), notes


def decision_metrics(perf, allocations):
    funded = {(a["ad_variant_id"], a["scope"]["scope_id"]) for a in allocations}
    shown = [r for r in perf if r["eligible"]]
    shown += [r for r in perf if (r["ad_variant_id"], r["scope_id"]) in funded and r not in shown]
    return [{"ad_variant_id": r["ad_variant_id"], "scope": {"scope_id": r["scope_id"]},
             "spend_usd": r["spend_usd"], "qualifying_outcomes": r["qualifying_outcomes"],
             "primary": r["primary"], "secondary": r["secondary"]} for r in shown]


def comparisons(bundle, proposal, unallocated):
    known = {c["comparison_id"]: c for c in bundle["completed_comparisons"]}
    out = []
    for c in dicts(proposal.get("comparisons")):
        status = c.get("status")
        if status == "analyzed" and c.get("comparison_id") in known:
            item = {"status": status, "comparison_id": c["comparison_id"],
                    "arms": [a["arm_id"] for a in known[c["comparison_id"]]["arms"]]}
        elif status == "proposed":
            item = {"status": status, "comparison_id": None, "arms": [str(a) for a in c.get("arms") or []]}
        else:
            continue
        item["varied"] = [str(x) for x in c.get("varied") or []]
        item["held_fixed"] = [str(x) for x in c.get("held_fixed") or []]
        if status == "analyzed":
            item["finding"] = c.get("finding") or ""
        else:
            item["decision_rule"] = c.get("decision_rule") or ""
            cost = c.get("estimated_cost_usd")
            if isinstance(cost, (int, float)) and cost > 0:
                item.update(estimated_cost_usd=money(cost), available_for_test_usd=unallocated,
                            fits_budget=cost <= unallocated)
            if isinstance(c.get("fits_deadline"), bool):
                item["fits_deadline"] = c["fits_deadline"]
        out.append(item)
    return out


def creatives(bundle, proposal):
    ids = {a["ad_id"] for a in bundle["ads"]}
    return [c for c in dicts(proposal.get("creative_recommendations"))
            if c.get("ad_variant_id") in ids | {None, "null"}]


def known_sources(req, bundle, perf):
    known = {req["case_id"], bundle["brief"]["file"]}
    for r in perf:
        known.update(s for s, _ in r["sources"])
        if r["ad_limit"]:
            known.add(r["ad_limit"]["limit_id"])
    known.update(s["scope_id"] for s in bundle["scopes"])
    known.update(a["ad_id"] for a in bundle["ads"])
    known.update(a["media"] for a in bundle["ads"])
    known.update(c["comparison_id"] for c in bundle["completed_comparisons"])
    known.update(s["id"] for s in bundle["video_segments"])
    for rec in bundle["records_named_in_question"]:
        known.add(rec["delivery"]["delivery_id"])
        known.update(x["report_id"] for x in rec["outcomes"] + rec["secondary"])
    return known


def evidence_refs(req, bundle, perf, proposal, metrics, allocations, comps):
    known = known_sources(req, bundle, perf)
    refs = {req["case_id"]: f"${req['budget_usd']} budget, {req['secondary_metric']} {req['secondary_operator']} "
                            f"{req['secondary_limit_pct']}%, evidence cutoff {req['as_of']}"}
    for n in dicts(proposal.get("evidence_notes")):
        if n.get("source_id") in known and n.get("detail"):
            refs.setdefault(n["source_id"], str(n["detail"]))
    shown = {(m["ad_variant_id"], m["scope"]["scope_id"]) for m in metrics}
    for r in perf:
        key = (r["ad_variant_id"], r["scope_id"])
        if key in shown:
            for sid, detail in r["sources"]:
                refs.setdefault(sid, detail)
            if r["ad_limit"]:
                refs.setdefault(r["ad_limit"]["limit_id"], f"{key[0]} in {key[1]}: {r['ad_limit']['reason']}")
    for a in allocations:
        sid = a["scope"]["scope_id"]
        sc = next(s for s in bundle["scopes"] if s["scope_id"] == sid)
        cap = "no recorded scope cap" if sc["max_spend_usd"] is None else f"cap ${sc['max_spend_usd']:g}"
        refs.setdefault(sid, f"Eligible {sc['region']} placement, {cap}")
    for c in comps:
        if c["comparison_id"]:
            refs.setdefault(c["comparison_id"], "Completed comparison used above")
    return [{"source_id": k, "detail": v} for k, v in refs.items()]


def compact(x):
    return json.dumps(x, ensure_ascii=False, separators=(",", ":"))


def run_case(req, offline=False, fallback=False):
    bundle, perf, log = evidence(req)
    if offline:  # plumbing check only; never written to output.csv
        proposal = {"allocations": bundle["reference_plan"], "rationale": "Code-computed reference plan; no model review for this request."}
        usage = {"calls": 0, "input_tokens": 0, "output_tokens": 0}
    else:
        usage = plan(req, bundle)
        proposal = usage["result"]
    allocations, unallocated, notes = guard(req, perf, proposal)
    metrics = decision_metrics(perf, allocations)
    comps = comparisons(bundle, proposal, unallocated)
    rationale = " ".join(str(proposal.get("rationale") or "").split())
    if any(n.startswith(("dropped", "clamped")) for n in notes):
        total = money(sum(a["allocation_usd"] for a in allocations))
        rationale += f" Limit checks adjusted the draft: ${total} is allocated and ${unallocated} stays unallocated."
    row = {"case_id": req["case_id"], "allocations_json": compact(allocations),
           "unallocated_budget_usd": unallocated, "decision_metrics_json": compact(metrics),
           "creative_recommendations_json": compact(creatives(bundle, proposal)),
           "comparisons_json": compact(comps),
           "evidence_refs_json": compact(evidence_refs(req, bundle, perf, proposal, metrics, allocations, comps)),
           "rationale": rationale}
    if fallback or not offline:
        TRACES.mkdir(exist_ok=True)
        (TRACES / f"{req['case_id']}.json").write_text(json.dumps({
            "case_id": req["case_id"], "model": MODEL, "tool_calls": log, "evidence": bundle,
            "planner_response": proposal, "guard_adjustments": notes,
            "usage": {k: usage[k] for k in ("calls", "input_tokens", "output_tokens")},
        }, ensure_ascii=False), encoding="utf-8")
    return row, usage


def usage_report(plans, media, n):
    # USD per million tokens; override with PRICE_IN / PRICE_OUT.
    pin, pout = float(os.environ.get("PRICE_IN", 2)), float(os.environ.get("PRICE_OUT", 10))
    lines = ["# Token usage and cost", "", f"Provider: Anthropic ({'API' if has_key() else 'Claude Code CLI, headless, on a claude.ai plan'}). "
             f"Model: {MODEL}. Requests in run: {n}.",
             "Counts include cached responses, i.e. the cost of producing this output.csv from empty caches.",
             "", "| Stage | Model calls | Input tokens | Output tokens | Est. cost USD |", "|---|---|---|---|---|"]
    total = [0, 0, 0]
    for name, items in (("Planner", plans), ("Creative inspection (vision)", media)):
        t = [sum(u[k] for u in items) for k in ("calls", "input_tokens", "output_tokens")]
        total = [a + b for a, b in zip(total, t)]
        lines.append(f"| {name} | {t[0]} | {t[1]} | {t[2]} | {(t[1] * pin + t[2] * pout) / 1e6:.2f} |")
    cost = (total[1] * pin + total[2] * pout) / 1e6
    lines += [f"| Total | {total[0]} | {total[1]} | {total[2]} | {cost:.2f} |", "",
              f"- Total tokens: {total[1] + total[2]}",
              f"- Average tokens per request: {(total[1] + total[2]) / n:.0f} "
              f"({total[1] / n:.0f} in, {total[2] / n:.0f} out)",
              f"- Estimated total cost: ${cost:.2f}",
              f"- Estimated cost per request: ${cost / n:.4f}",
              f"- Price assumption: ${pin:g} per million input tokens, ${pout:g} per million output tokens "
              "(list-price estimate, not a bill)."]
    return "\n".join(lines) + "\n"


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--input", default="marketing_requests.csv", help="file in dataset/")
    ap.add_argument("--out", default=str(ROOT / "output.csv"))
    ap.add_argument("--workers", type=int, default=16)
    ap.add_argument("--limit", type=int)
    ap.add_argument("--offline", action="store_true", help="no model calls; writes offline_check.csv")
    ap.add_argument("--fallback", action="store_true",
                    help="if a model call fails, use the code reference plan and say so in the rationale")
    args = ap.parse_args()
    load_env()
    reqs = tools.requests(args.input)[:args.limit]
    tools.tables()
    out = Path(args.out)
    media = []
    if args.offline:
        out = CACHE / "offline_check.csv"
        CACHE.mkdir(exist_ok=True)
    else:
        if not (has_key() or claude_cli()):
            sys.exit("Set ANTHROPIC_API_KEY (environment or .env), or install and log in to the claude CLI.")
        paths = sorted({p for r in reqs for p in campaign_media(r)})
        with ThreadPoolExecutor(args.workers) as pool:
            media = list(pool.map(describe_media, paths))
        print(f"inspected {len(paths)} creatives", flush=True)

    def safe(req):
        try:
            return run_case(req, args.offline)
        except Exception as e:  # keep going so one bad case does not lose the run
            print(f"FAILED {req['case_id']}: {type(e).__name__}: {e}", file=sys.stderr, flush=True)
            return run_case(req, True, True) if args.fallback else None

    results = []
    with ThreadPoolExecutor(args.workers) as pool:
        for i, res in enumerate(pool.map(safe, reqs), 1):
            results.append(res)
            if i % 25 == 0:
                print(f"{i}/{len(reqs)}", flush=True)
    failed = sum(r is None for r in results)
    if failed:
        sys.exit(f"{failed} cases failed; output not written. Rerun to retry only those (the rest are cached).")
    with open(out, "w", encoding="utf-8", newline="") as f:
        w = csv.DictWriter(f, COLUMNS, lineterminator="\n")
        w.writeheader()
        w.writerows(row for row, _ in results)
    print(f"wrote {len(results)} rows to {out}")
    if not args.offline and args.input == "marketing_requests.csv" and not args.limit:
        (CODE / "evaluation" / "usage_report.md").write_text(
            usage_report([u for _, u in results], media, len(results))
            + f"\nRequests planned by the model: {sum(1 for _, u in results if u['calls'])}. "
              f"Code fallback without a model plan (model call failed, e.g. plan usage limit): "
              f"{sum(1 for _, u in results if not u['calls'])}.\n", encoding="utf-8", newline="\n")


if __name__ == "__main__":
    main()
