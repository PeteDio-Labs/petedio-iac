"""A hosted Claude judge for the morning gallery (PET-1191, CHG-0012).

It never calls a model itself, so no key or gateway address lives here. A session that has the
lab MCP does the call, through Thalamus, which prices it against the monthly cap:

    python -m hunt.judge prompts digest-*.json --out batch.json
    # claude_batch_submit with batch.json, then claude_batch_read; save the reply to answers.json
    python -m hunt.judge apply answers.json --out judge.json
    python -m hunt.gallery digest-*.json --judge judge.json --out gallery.html

The judge only orders the gallery. It never changes a rule's status: only `checked.json` can make
a rule read new. Its answers are never training data.
"""
import argparse
import json
import re
from pathlib import Path

from .gallery import load

SYSTEM = (
    "You judge finds from a search of 2D cellular automaton rules for a small gallery. "
    "A find is interesting when its ship is unusual (long period, odd offset, speed or shape), or "
    "the rule shows long-lived structure that is not explosion or noise. A common ship of a named "
    "rule is not interesting. Judge only from the data given. "
    'Reply with JSON only: {"interesting": true or false, "why": "one short sentence"}'
)
MAX_REQUESTS = 100


def describe(rec):
    ships = [{"period": s["period"], "move": [s["dy"], s["dx"]], "seen": s["count"],
              "known_in": s["known_in"][:2], "shape": s.get("shape")} for s in rec["ships"][:3]]
    return json.dumps({"rule": rec["bs"] or "non-totalistic", "status": rec["status"],
                       "density": rec["density"], "activity": rec["activity"],
                       "long_life_steps": rec["long_life"], "ships": ships})


def prompts(paths, top=30, provider="haiku"):
    """The claude_batch_submit arguments for the `top` best-scoring rules."""
    recs, _ = load(*paths)
    recs = list({r["id"]: r for r in recs}.values())
    picked = sorted(recs, key=lambda r: -r["score"])[: min(top, MAX_REQUESTS)]
    if not picked:
        raise SystemExit("::error::judge: read 0 results")
    return {"provider": provider, "requests": [
        {"id": r["id"], "system": SYSTEM, "prompt": describe(r)[:12000], "maxTokens": 1024} for r in picked]}


def parse_answers(answers):
    """Read a claude_batch_read reply (or its `results` list). Returns (verdicts, unreadable)."""
    if isinstance(answers, dict):
        answers = answers.get("data", answers)
        answers = answers.get("results", [])
    verdicts, unreadable = {}, 0
    for a in answers:
        found = re.search(r"\{.*\}", a.get("text", ""), re.S) if a.get("ok", True) else None
        try:
            v = json.loads(found.group(0))
            if not isinstance(v["interesting"], bool):
                raise ValueError("interesting is not a boolean")
        except (AttributeError, KeyError, TypeError, ValueError):
            unreadable += 1
            continue
        verdicts[a["id"]] = {"interesting": v["interesting"], "why": str(v.get("why", ""))[:200]}
    return verdicts, unreadable


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__)
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("prompts")
    p.add_argument("results", nargs="+")
    p.add_argument("--out", required=True)
    p.add_argument("--top", type=int, default=30)
    p.add_argument("--provider", default="haiku", choices=["haiku", "sonnet", "opus"])
    a = sub.add_parser("apply")
    a.add_argument("answers")
    a.add_argument("--out", required=True)
    args = ap.parse_args(argv)
    if args.cmd == "prompts":
        batch = prompts(args.results, args.top, args.provider)
        Path(args.out).write_text(json.dumps(batch))
        print("judge: wrote %d requests for %s" % (len(batch["requests"]), args.provider))
        return
    verdicts, unreadable = parse_answers(json.loads(Path(args.answers).read_text()))
    print("judge: read %d verdicts, %d interesting, %d unreadable"
          % (len(verdicts), sum(v["interesting"] for v in verdicts.values()), unreadable))
    if not verdicts:
        raise SystemExit("::error::judge: no readable verdict")
    Path(args.out).write_text(json.dumps(verdicts))


if __name__ == "__main__":
    main()
