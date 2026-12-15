"""Independent grading kit: packets for a fresh grader, the rubric, and the median-of-N aggregation.

The grader (a fresh subagent / a different model from the writer) sees ONLY, per message:
    the 4 contexts (category, merchant, trigger, customer-or-null), the message, its cta and rationale, and the rubric.
It never sees the writer prompt, the code, the fact sheet or the validator.

    # 1. packets from a submission-style jsonl (test_id, body, cta, send_as, rationale) + the dataset in expanded/
    .venv/bin/python tools/grading.py packets  --lines submission.jsonl --out WORK/baseline --replicates 3 --batch 10
    # 1b. the 10 case studies from examples/case-studies.md (calibration of the grader itself)
    .venv/bin/python tools/grading.py calibration --out WORK/calibration --replicates 3 --batch 10
    # 2. hand every WORK/<run>/instructions_rep*_b*.md to a fresh grader; each writes its results/*.json
    # 3. median of the replicates, per dimension and per message
    .venv/bin/python tools/grading.py aggregate --run WORK/baseline
"""
from __future__ import annotations

import argparse
import glob
import json
import os
import random
import re
import statistics
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DIMS = ["specificity", "category_fit", "merchant_fit", "trigger_relevance", "engagement"]

RUBRIC = """\
You are an independent evaluator of WhatsApp messages written by "Vera", magicpin's assistant for Indian local
businesses. Vera writes either to a merchant (send_as = "vera") or, on the merchant's behalf, to one of the merchant's
customers (send_as = "merchant_on_behalf").

For every packet you get four contexts (category, merchant, trigger, customer or null), and the composed message with
its cta and rationale. Score the message on five dimensions, each an integer 0-10 (the total is out of 50):

| Dimension | What the judge looks for |
|---|---|
| specificity | Does the message anchor on a concrete, verifiable fact from the contexts (number, date, headline, peer stat)? Penalty for generic "10% off" / "increase your sales" framings. |
| category_fit | Does the voice, vocabulary and offer format match the category? Dentist messages should sound clinical-peer, not retail-promo. |
| merchant_fit | Is the message personalised to THIS merchant's state (their numbers, their offers, their conversation history)? Is the language preference honoured? |
| trigger_relevance | Does the message clearly communicate WHY NOW: the specific trigger that prompted it? Not "you should improve your profile" generically. |
| engagement | Would a real, busy merchant (or customer) want to reply? Does it use one or more compulsion levers (curiosity, social proof, loss aversion, effort externalisation, a single-binary or tiny-reply CTA)? |

Also check grounding. List in "ungrounded_claims" EVERY number, date, price, name, offer, time, count, competitor,
service, interval or action in the message that you cannot find in the four contexts (simple arithmetic on context
numbers is fine). Messages for customers must not expose lifetime value or the merchant's analytics, must make no
medical claim, must honour language_pref and consent. A message must not say something was already sent, booked or
published, and must contain no URL.

Rules for you:
- Judge only from the packet. Do not open any other file, and do not look for code, prompts or other messages.
- Score each message independently of the others in your batch.
- Every dimension needs evidence: a short quote from the message or the exact context field you relied on.
- Use the full 0-10 range honestly; 10 means there is nothing a strict judge could improve.
- If a claim in the message contradicts the contexts, say so in "ungrounded_claims" and lower the affected dimensions.
"""

RESULT_SCHEMA = """\
Write ONE JSON file (a list, one object per packet) with exactly this shape and nothing else in the file:
[
  {"packet_id": "M01",
   "scores": {"specificity": 0, "category_fit": 0, "merchant_fit": 0, "trigger_relevance": 0, "engagement": 0},
   "evidence": {"specificity": "...", "category_fit": "...", "merchant_fit": "...", "trigger_relevance": "...", "engagement": "..."},
   "ungrounded_claims": ["..."],
   "what_would_raise_it": "one sentence"}
]
"""


def _load_dir(sub: str, key: str) -> dict:
    out = {}
    for f in glob.glob(os.path.join(ROOT, "expanded", sub, "*.json")):
        d = json.load(open(f))
        out[d.get(key) or d.get("slug") or d.get("id")] = d
    return out


def load_world(pairs_file: str = "") -> dict:
    return {"cats": _load_dir("categories", "slug"), "merchants": _load_dir("merchants", "merchant_id"),
            "customers": _load_dir("customers", "customer_id"), "triggers": _load_dir("triggers", "id"),
            "pairs": json.load(open(pairs_file or os.path.join(ROOT, "expanded", "test_pairs.json")))["pairs"]}


def packet_for(world: dict, pair: dict, line: dict, pid: str) -> dict:
    m = world["merchants"][pair["merchant_id"]]
    return {"packet_id": pid,
            "contexts": {"category": world["cats"][m["category_slug"]], "merchant": m,
                         "trigger": world["triggers"][pair["trigger_id"]],
                         "customer": world["customers"].get(pair["customer_id"]) if pair.get("customer_id") else None},
            "message": {"body": line.get("body", ""), "cta": line.get("cta", ""), "send_as": line.get("send_as", ""),
                        "rationale": line.get("rationale", "")}}


def _write_run(out: str, packets: list, mapping: dict, replicates: int, batch: int, seed: int) -> None:
    os.makedirs(os.path.join(out, "packets"), exist_ok=True)
    os.makedirs(os.path.join(out, "results"), exist_ok=True)
    for p in packets:
        json.dump(p, open(os.path.join(out, "packets", p["packet_id"] + ".json"), "w"), ensure_ascii=False, indent=1)
    json.dump(mapping, open(os.path.join(out, "map.json"), "w"), indent=1)       # packet id -> test id (never shown to the grader)
    open(os.path.join(out, "rubric.md"), "w").write(RUBRIC)
    ids = [p["packet_id"] for p in packets]
    n = 0
    for r in range(1, replicates + 1):
        order = ids[:]
        random.Random(seed * 1000 + r).shuffle(order)            # a different batch composition and order per replicate
        for b, i in enumerate(range(0, len(order), batch), 1):
            chunk = order[i:i + batch]
            res = os.path.join(out, "results", f"rep{r}_b{b}.json")
            body = (RUBRIC + "\n\nYour packets (read exactly these files, nothing else):\n"
                    + "\n".join(f"- {os.path.join(out, 'packets', c + '.json')}" for c in chunk)
                    + f"\n\nWrite your results to: {res}\n\n" + RESULT_SCHEMA)
            open(os.path.join(out, f"instructions_rep{r}_b{b}.md"), "w").write(body)
            n += 1
    print(f"{len(packets)} packets, {replicates} replicates x batches of {batch} -> {n} grader instruction files in {out}")


def cmd_packets(a) -> None:
    world = load_world(getattr(a, "pairs", "") or "")
    lines = [json.loads(l) for l in open(a.lines) if l.strip()]
    by_id = {l["test_id"]: l for l in lines}
    pairs = {p["test_id"]: p for p in world["pairs"]}
    tids = [t for t in sorted(pairs) if t in by_id and by_id[t].get("body") and (not a.only or t in a.only)]   # a skipped (no-message) line is not graded
    rnd = random.Random(a.seed)
    shuffled = tids[:]
    rnd.shuffle(shuffled)
    mapping, packets = {}, []
    for i, t in enumerate(shuffled, 1):
        pid = f"M{i:02d}"
        mapping[pid] = t
        packets.append(packet_for(world, pairs[t], by_id[t], pid))
    _write_run(a.out, packets, mapping, a.replicates, a.batch, a.seed)


def parse_case_studies(path: str) -> list:
    text = open(path, encoding="utf-8").read()
    cases = []
    for blk in re.split(r"\n## Case Study \d+ — ", text)[1:]:
        title = blk.split("\n", 1)[0].strip()
        def field(name):
            m = re.search(rf"\*\*{name}\*\*:\s*(.+)", blk)
            return m.group(1).strip() if m else ""
        msg = re.search(r"\*\*Composed message\*\*[^\n]*\n```\n(.*?)\n```", blk, re.S)
        send = re.search(r"sent as ([a-z_]+)", blk[:blk.find("```")] if "```" in blk else blk)
        score = re.search(r"\*\*Score breakdown\*\*[^\n]*\((\d+)/50", blk)
        cases.append({"title": title, "category": field("Category"), "merchant": field("Merchant"), "trigger": field("Trigger"),
                      "customer": field("Customer"), "body": re.sub(r"\s+", " ", msg.group(1)).strip() if msg else "",
                      "send_as": "merchant_on_behalf" if (send and "behalf" in send.group(1)) else "vera",
                      "authors_score": int(score.group(1)) if score else None})
    return cases


def cmd_calibration(a) -> None:
    cases = parse_case_studies(os.path.join(ROOT, "examples", "case-studies.md"))
    mapping, packets = {}, []
    order = list(range(len(cases)))
    random.Random(a.seed).shuffle(order)
    for i, k in enumerate(order, 1):
        c = cases[k]
        pid = f"C{i:02d}"
        mapping[pid] = {"case": k + 1, "title": c["title"], "authors_score": c["authors_score"]}
        packets.append({"packet_id": pid,
                        "contexts": {"category": c["category"], "merchant": c["merchant"], "trigger": c["trigger"],
                                     "customer": c["customer"] if c["customer"] and c["customer"].lower() != "none" else None,
                                     "note": "Contexts are a one-line summary of the original records."},
                        "message": {"body": c["body"], "cta": "not provided", "send_as": c["send_as"], "rationale": "not provided"}})
    _write_run(a.out, packets, mapping, a.replicates, a.batch, a.seed)


def _med(xs: list) -> float:
    return float(statistics.median(xs)) if xs else 0.0


def aggregate(run: str) -> dict:
    mapping = json.load(open(os.path.join(run, "map.json")))
    per: dict = {pid: {"scores": {d: [] for d in DIMS}, "claims": [], "raise": [], "evidence": []} for pid in mapping}
    files = sorted(glob.glob(os.path.join(run, "results", "*.json")))
    bad = []
    for f in files:
        try:
            rows = json.load(open(f))
        except Exception as e:
            bad.append(f"{os.path.basename(f)}: unreadable ({type(e).__name__})")
            continue
        for r in rows:
            pid = r.get("packet_id")
            if pid not in per:
                bad.append(f"{os.path.basename(f)}: unknown packet {pid}")
                continue
            sc = r.get("scores") or {}
            for d in DIMS:
                if isinstance(sc.get(d), (int, float)):
                    per[pid]["scores"][d].append(float(sc[d]))
            per[pid]["claims"] += [c for c in (r.get("ungrounded_claims") or []) if c]
            per[pid]["raise"].append(r.get("what_would_raise_it", ""))
            per[pid]["evidence"].append(r.get("evidence", {}))
    rows = []
    for pid, v in per.items():
        med = {d: _med(v["scores"][d]) for d in DIMS}
        n = min((len(v["scores"][d]) for d in DIMS), default=0)
        rows.append({"packet_id": pid, "ref": mapping[pid], "n_grades": n, "median": med, "total": sum(med.values()),
                     "mean_dim": sum(med.values()) / len(DIMS), "ungrounded_claims": sorted(set(v["claims"])),
                     "what_would_raise_it": [x for x in v["raise"] if x][:3]})
    done = [r for r in rows if r["n_grades"]]
    dim_means = {d: (sum(r["median"][d] for r in done) / len(done) if done else 0.0) for d in DIMS}
    overall = sum(dim_means.values()) / len(DIMS) if done else 0.0
    return {"graded": len(done), "of": len(rows), "overall_mean_per_dimension": round(overall, 2),
            "dimension_means": {d: round(x, 2) for d, x in dim_means.items()},
            "below_8": sorted(r["packet_id"] for r in done if r["mean_dim"] < 8),
            "below_7": sorted(r["packet_id"] for r in done if r["mean_dim"] < 7),
            "with_ungrounded_claims": sorted(r["packet_id"] for r in done if r["ungrounded_claims"]),
            "problems": bad, "rows": rows}


def cmd_aggregate(a) -> None:
    rep = aggregate(a.run)
    mapping = json.load(open(os.path.join(a.run, "map.json")))
    json.dump(rep, open(os.path.join(a.run, "report.json"), "w"), indent=1, ensure_ascii=False)
    print(f"graded {rep['graded']}/{rep['of']}   mean per dimension (0-10): {rep['overall_mean_per_dimension']}")
    print("dimensions:", rep["dimension_means"])
    print(f"below 8: {len(rep['below_8'])}  below 7: {len(rep['below_7'])}  with ungrounded claims: {len(rep['with_ungrounded_claims'])}")
    for r in sorted(rep["rows"], key=lambda r: r["mean_dim"]):
        ref = mapping[r["packet_id"]]
        label = ref if isinstance(ref, str) else f"case {ref['case']} (authors {ref['authors_score']}/50)"
        print(f"  {r['packet_id']} {label!s:28} mean {r['mean_dim']:.1f}  total {r['total']:.0f}/50  n={r['n_grades']}  "
              f"claims={len(r['ungrounded_claims'])}")
    if rep["problems"]:
        print("PROBLEMS:", rep["problems"])
    if "calibration" in os.path.basename(a.run.rstrip("/")):
        auth = [(r["total"], mapping[r["packet_id"]]["authors_score"]) for r in rep["rows"] if r["n_grades"]]
        if auth:
            g, t = sum(x for x, _ in auth) / len(auth), sum(y for _, y in auth) / len(auth)
            print(f"\nCALIBRATION: grader mean total {g:.1f}/50 vs authors' {t:.1f}/50 -> gap {t - g:+.1f} points. Not tuned to match.")


def main() -> None:
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="cmd", required=True)
    for name in ("packets", "calibration"):
        p = sub.add_parser(name)
        p.add_argument("--out", required=True)
        p.add_argument("--replicates", type=int, default=3)
        p.add_argument("--batch", type=int, default=10)
        p.add_argument("--seed", type=int, default=7)
        if name == "packets":
            p.add_argument("--lines", required=True)
            p.add_argument("--only", nargs="*")
            p.add_argument("--pairs", default="", help="pairs json (default: the 30 canonical pairs)")
    ag = sub.add_parser("aggregate")
    ag.add_argument("--run", required=True)
    a = ap.parse_args()
    {"packets": cmd_packets, "calibration": cmd_calibration, "aggregate": cmd_aggregate}[a.cmd](a)


if __name__ == "__main__":
    sys.exit(main())
