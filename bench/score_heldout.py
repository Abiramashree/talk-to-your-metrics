"""Score the saved held-out runs and tag every wrong one (bench/diagnose.py). No LLM calls.

    python bench/score_heldout.py

Writes bench/results/heldout/summary.json and prints accuracy, tokens and the failure table per setup.
Runs saved under an older prompt or tool fingerprint are reported as stale, not silently mixed in.

Token counts come from the provider's usage numbers, which a rejected request (the model called a tool that
doesn't exist) does not return. So requests are reported including the rejected ones, measured tokens are
marked as excluding them, and tokens are compared between setups only on questions where neither run had a
rejected request.
"""

from __future__ import annotations

import asyncio
import json
import pathlib
import sys
from collections import Counter

HERE = pathlib.Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE.parent / "src"))

from check_heldout import ANSWERS, to_query  # noqa: E402
from diagnose import diagnose  # noqa: E402
from run_heldout import RESULTS, SETUPS, questions  # noqa: E402
from score import wilson  # noqa: E402

OUT = RESULTS / "heldout"


async def current_fingerprint(setup: str) -> str:
    from run import build, fingerprint
    from ttym.llm import MODEL
    server, system = build(setup)
    return await fingerprint(setup, server, system, MODEL)


def tokens(run: dict) -> int:
    u = run.get("usage", {})
    return u.get("prompt_tokens", 0) + u.get("completion_tokens", 0)


def summarise(qs: list[dict], gold: dict, runs: dict[str, dict], current: str | None, execute) -> dict:
    rows = []
    for q in qs:
        run = runs.get(q["id"])
        if run is None:
            continue
        d = diagnose(q, gold.get(q["id"]), run, execute)
        checks = run.get("checks") or []
        found = [f for c in checks for f in c.get("found", [])]
        # Caught: the answer the model first gave was wrong and the one returned after the checks is right.
        # Broke: the reverse. Both are None when no check ran.
        caught = broke = None
        if checks:
            before = diagnose(q, gold.get(q["id"]), {**run, "final": checks[0]["final_before"]})["correct"]
            caught, broke = (not before) and d["correct"], before and not d["correct"]
        rejected = len(run.get("rejected") or [])
        rows.append({"id": q["id"], "trap": q["trap"], **d, "checks_found": found, "caught": caught, "broke": broke,
                     "tokens": tokens(run), "rejected": rejected,
                     "requests": run.get("usage", {}).get("requests", 0) + rejected, "seconds": run.get("seconds"),
                     "stale": current is not None and run.get("fingerprint") != current})
    n, correct = len(rows), sum(r["correct"] for r in rows)
    low, high = wilson(correct, n)
    measured = [r["tokens"] for r in rows if r["tokens"]]
    return {"scored": n, "of": len(qs), "correct": correct, "wilson95": [round(low, 4), round(high, 4)],
            "stale": sum(r["stale"] for r in rows),
            "mean_tokens_excluding_rejected": round(sum(measured) / len(measured)) if measured else None,
            "mean_requests": round(sum(r["requests"] for r in rows) / n, 2) if n else None,
            "rejected_requests": sum(r["rejected"] for r in rows),
            "failures": dict(Counter(r["tag"] for r in rows if not r["correct"]).most_common()),
            "checks": {"fired": sum(bool(r["checks_found"]) for r in rows), "caught": sum(bool(r["caught"]) for r in rows),
                       "broke": sum(bool(r["broke"]) for r in rows),
                       "by_check": dict(Counter(f for r in rows for f in r["checks_found"]).most_common())},
            "questions": rows}


def paired_tokens(a: dict, b: dict) -> dict:
    """Mean tokens per question for two setups, over the questions both answered with no rejected request."""
    ra, rb = ({r["id"]: r for r in s["questions"]} for s in (a, b))
    both = sorted(i for i in ra.keys() & rb.keys() if not ra[i]["rejected"] and not rb[i]["rejected"])
    if not both:
        return {"questions": 0}
    mean = lambda rows: round(sum(rows[i]["tokens"] for i in both) / len(both))  # noqa: E731
    return {"questions": len(both), "ids": both, "a": mean(ra), "b": mean(rb)}


def main() -> int:
    from ttym.core import SemanticLayer
    layer = SemanticLayer()
    execute = lambda spec: layer.query(to_query(spec))["rows"]  # noqa: E731
    qs, gold = questions(), json.loads(ANSWERS.read_text())
    summary = {}
    for setup in SETUPS:
        folder = OUT / setup
        runs = {p.stem: json.loads(p.read_text()) for p in sorted(folder.glob("h*.json"))} if folder.exists() else {}
        s = summarise(qs, gold, runs, asyncio.run(current_fingerprint(setup)), execute)
        summary[setup] = s
        lo, hi = s["wilson95"]
        print(f"{setup}: {s['correct']}/{s['scored']} (of {s['of']})  95% CI {lo:.2f}-{hi:.2f}  "
              f"requests {s['mean_requests']} per question ({s['rejected_requests']} rejected)  "
              f"tokens {s['mean_tokens_excluding_rejected']} (excluding rejected)  stale {s['stale']}")
        for tag, count in s["failures"].items():
            print(f"   {count}  {tag}")
        if s["checks"]["fired"]:
            c = s["checks"]
            print(f"   checks fired on {c['fired']}, caught {c['caught']} wrong answers, broke {c['broke']}: {c['by_check']}")
    if all(summary[x]["scored"] for x in ("C", "H")):
        p = paired_tokens(summary["C"], summary["H"])
        summary["paired_tokens"] = {"setups": ["C", "H"], **p}
        if p["questions"]:
            print(f"tokens on the {p['questions']} questions with no rejected request in either: C {p['a']}, H {p['b']}")
    OUT.mkdir(parents=True, exist_ok=True)
    (OUT / "summary.json").write_text(json.dumps(summary, indent=2, default=str) + "\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
