"""Retrieval and arithmetic tools the planner uses. Everything is cut off at the request's as_of."""
import csv
import re
import sqlite3
from functools import lru_cache
from pathlib import Path

_HERE = Path(__file__).resolve().parent
# works both in the repo (code/ beside dataset/) and in an extracted code.zip
ROOT = next((p for p in (_HERE, *_HERE.parents) if (p / "dataset").is_dir()), _HERE.parent)
DATA = ROOT / "dataset"

DBS = ["ab_tests", "ad_limits", "ads", "case_scopes", "delivery_report",
       "outcome_reports", "secondary_reports", "video_segment_metrics"]


@lru_cache(maxsize=None)
def tables():
    """Load every table once: {name: [dict rows]}. Small data, safe to share across threads."""
    out = {}
    for name in DBS:
        con = sqlite3.connect(f"file:{(DATA / (name + '.sqlite')).as_posix()}?mode=ro", uri=True)
        con.row_factory = sqlite3.Row
        out[name] = [dict(r) for r in con.execute(f"select * from {name}")]
        con.close()
    return out


@lru_cache(maxsize=None)
def index(table, key):
    out = {}
    for row in tables()[table]:
        out.setdefault(row[key], []).append(row)
    return out


def rows(table, key, value):
    return index(table, key).get(value, [])


def requests(filename):
    with open(DATA / filename, encoding="utf-8", newline="") as f:
        return list(csv.DictReader(f))


def get_brief(campaign_id):
    for p in sorted((DATA / "campaign_briefs").glob("*.md")):
        text = p.read_text(encoding="utf-8")
        if f"`{campaign_id}`" in text:
            return p.name, text
    return None, ""


def latest(reports, key, as_of):
    """Newest report per key published on or before as_of."""
    best = {}
    for r in reports:
        if r["reported_on"] <= as_of:
            k = r[key]
            if k not in best or r["reported_on"] > best[k]["reported_on"]:
                best[k] = r
    return best


def ad_limit(scope_id, ad_id, as_of):
    valid = [r for r in rows("ad_limits", "scope_id", scope_id)
             if r["ad_id"] == ad_id and r["reported_on"] <= as_of and r["effective_on"] <= as_of]
    return max(valid, key=lambda r: (r["reported_on"], r["effective_on"], r["limit_id"]), default=None)


def meets(value, operator, limit):
    if value is None:
        return None
    return value >= limit - 1e-9 if operator == ">=" else value <= limit + 1e-9


def performance(req):
    """One row per (client scope, ad), pooling its deliveries dated by as_of."""
    as_of = req["as_of"]
    objective = req["objective"]
    success, metric = req["success_event"], req["secondary_metric"]
    op, lim = req["secondary_operator"], float(req["secondary_limit_pct"])
    value = float(req["outcome_value_usd"] or 0)
    incentive = float(req["incentive_cost_usd"] or 0)
    out = []
    for sc in rows("case_scopes", "case_id", req["case_id"]):
        by_ad = {}
        for d in rows("delivery_report", "scope_id", sc["scope_id"]):
            if d["delivery_date"] <= as_of:
                by_ad.setdefault(d["ad_id"], []).append(d)
        for ad_id, dels in sorted(by_ad.items()):
            r = {"ad_variant_id": ad_id, "scope_id": sc["scope_id"], "eligible": bool(sc["eligible"]),
                 "scope_cap_usd": sc["max_spend_usd"], "deliveries": [], "sources": []}
            spend = outcomes = num = den = impressions = clicks = 0
            out_pending = sec_pending = False
            settled_spend = 0.0
            funnel = {}
            for d in dels:
                did = d["delivery_id"]
                impressions += d["impressions"]
                clicks += d["clicks"]
                spend += d["spend_usd"]
                entry = {"delivery_id": did, "date": d["delivery_date"], "spend_usd": d["spend_usd"]}
                events = latest(rows("outcome_reports", "delivery_id", did), "event", as_of)
                for ev, rep in events.items():
                    if ev != success and rep["stage"] == "funnel" and rep["count"] is not None:
                        funnel[ev] = funnel.get(ev, 0) + rep["count"]
                o = events.get(success)
                if o and o["count"] is not None:
                    outcomes += o["count"]
                    settled_spend += d["spend_usd"]
                    entry["outcomes"] = o["count"]
                    r["sources"].append((o["report_id"], f"{o['count']} {success} from {did} ({ad_id}, {sc['scope_id']})"))
                else:
                    out_pending = True
                    entry["outcomes"] = "pending" if o else "missing"
                    if o:
                        r["sources"].append((o["report_id"], f"{success} pending for {did}, settles {o['settles_on']}"))
                s = latest(rows("secondary_reports", "delivery_id", did), "metric", as_of).get(metric)
                if s and s["numerator"] is not None:
                    num += s["numerator"]
                    den += s["denominator"]
                    entry["secondary"] = f"{s['numerator']}/{s['denominator']} over {s['window_days']}d"
                    r["sources"].append((s["report_id"], f"{metric} {s['numerator']}/{s['denominator']} on {did}"))
                else:
                    sec_pending = True
                    entry["secondary"] = f"pending, settles {s['settles_on']}" if s else "missing"
                    if s:
                        r["sources"].append((s["report_id"], f"{metric} pending for {did}, settles {s['settles_on']}"))
                r["deliveries"].append(entry)
                r["sources"].append((did, f"{ad_id} spent ${d['spend_usd']:g} on {d['delivery_date']} in {sc['scope_id']}"))
            have = settled_spend > 0
            status = ("partial_window" if out_pending else "confirmed") if have else (
                "pending" if any(e["outcomes"] == "pending" for e in r["deliveries"]) else "unavailable")
            r.update(spend_usd=round(spend, 2), settled_spend_usd=round(settled_spend, 2), impressions=impressions,
                     clicks=clicks, funnel=funnel, qualifying_outcomes=outcomes if have else None)
            cpo = round(settled_spend / outcomes, 2) if have and outcomes else None
            r["cost_per_outcome"] = cpo
            if objective == "net_value":
                pv = round(outcomes * (value - incentive) - settled_spend, 2) if have else None
                unit = "USD"
            elif objective == "max_confirmed_outcomes":
                pv, unit = (outcomes if have else None), "count"
            else:
                pv, unit = cpo, "USD"
            if have and pv is None:
                status = "unavailable"
            r["primary"] = {"name": objective, "value": pv, "unit": unit, "status": status}
            sval = round(100 * num / den, 2) if den and not sec_pending else None
            sstat = "confirmed" if sval is not None else ("pending" if sec_pending else "unavailable")
            r["secondary"] = {"name": metric, "value": sval, "unit": "percent", "status": sstat,
                              "operator": op, "limit": lim, "meets_limit": meets(sval, op, lim)}
            r["secondary_counts"] = f"{num}/{den}"
            lm = ad_limit(sc["scope_id"], ad_id, as_of)
            r["ad_limit"] = None if not lm else {k: lm[k] for k in
                                                 ("limit_id", "max_spend_usd", "remaining_capacity", "reason", "reported_on")}
            out.append(r)
    return out


def cap_for(row):
    """Most USD this (ad, scope) can take on its own; None means no recorded cap."""
    caps = []
    if row["scope_cap_usd"] is not None:
        caps.append(row["scope_cap_usd"])
    lm = row["ad_limit"]
    if lm:
        if lm["max_spend_usd"] is not None:
            caps.append(lm["max_spend_usd"])
        if lm["remaining_capacity"] is not None and row["cost_per_outcome"]:
            caps.append(int(lm["remaining_capacity"] * row["cost_per_outcome"]))
    return min(caps) if caps else None


def fundable(row):
    return (row["eligible"] and row["primary"]["value"] is not None and row["secondary"]["meets_limit"] is True
            and row["qualifying_outcomes"] and cap_for(row) != 0
            and not (row["primary"]["name"] == "net_value" and row["primary"]["value"] <= 0))


def efficiency(row):
    """Higher is better."""
    if row["primary"]["name"] == "net_value":
        return row["primary"]["value"] / row["settled_spend_usd"]
    if row["primary"]["name"] == "max_confirmed_outcomes":
        return (row["qualifying_outcomes"], row["qualifying_outcomes"] / row["settled_spend_usd"])
    return row["qualifying_outcomes"] / row["settled_spend_usd"]


def ab_findings(req, perf):
    """Completed comparisons touching this case's deliveries, with per-arm numbers."""
    by_delivery = {e["delivery_id"]: (r, e) for r in perf for e in r["deliveries"]}
    ids = sorted({a["comparison_id"] for d in by_delivery for a in rows("ab_tests", "delivery_id", d)
                  if a["reported_on"] <= req["as_of"]})
    out = []
    for cid in ids:
        arms = {}
        for a in rows("ab_tests", "comparison_id", cid):
            if a["reported_on"] > req["as_of"] or a["delivery_id"] not in by_delivery:
                continue
            r, e = by_delivery[a["delivery_id"]]
            arm = arms.setdefault(a["arm_id"], {"arm_id": a["arm_id"], "changed_element": a["changed_element"],
                                                "held_fixed": a["held_fixed"], "deliveries": []})
            arm["deliveries"].append({"ad_variant_id": r["ad_variant_id"], "scope_id": r["scope_id"], **e})
        out.append({"comparison_id": cid, "arms": list(arms.values())})
    return out


def segments(req, perf):
    out = []
    for r in perf:
        for e in r["deliveries"]:
            for s in rows("video_segment_metrics", "delivery_id", e["delivery_id"]):
                if s["reported_on"] <= req["as_of"]:
                    out.append({"id": s["segment_report_id"], "ad": r["ad_variant_id"], "delivery": e["delivery_id"],
                                "ms": [s["segment_start_ms"], s["segment_end_ms"]],
                                "start_plays": s["playbacks_at_start"], "end_plays": s["playbacks_at_end"],
                                "cta_clicks": s["cta_clicks"]})
    return out


def referenced_records(req):
    """Deliveries the question names explicitly (peer extracts, past reports)."""
    out = []
    for did in sorted(set(re.findall(r"delivery_\d+", req["question"]))):
        for d in rows("delivery_report", "delivery_id", did):
            if d["delivery_date"] > req["as_of"]:
                continue
            ad = (rows("ads", "ad_id", d["ad_id"]) or [{}])[0]
            scope = (rows("case_scopes", "scope_id", d["scope_id"]) or [{}])[0]
            out.append({"delivery": d, "ad_source": ad.get("ad_source"), "brand": ad.get("brand"),
                        "scope": scope,
                        "outcomes": [o for o in rows("outcome_reports", "delivery_id", did)
                                     if o["reported_on"] <= req["as_of"]],
                        "secondary": [s for s in rows("secondary_reports", "delivery_id", did)
                                      if s["reported_on"] <= req["as_of"]]})
    return out
