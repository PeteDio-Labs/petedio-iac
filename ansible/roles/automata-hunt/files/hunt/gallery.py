"""Build the morning gallery: one self-contained HTML page from results.jsonl.

Each card replays the rule in the browser with the same 512-entry lookup the search used, so
what you see is the rule, not a recording. Cards show the catalogue status in words; only a
`checked-new` status reads "new".
"""
import argparse
import html
import json
from pathlib import Path

import numpy as np

from . import catalogue, rules

JS = r"""
const cards=[...document.querySelectorAll('canvas[data-table]')];
function step(g,t,n){const o=new Uint8Array(n*n);for(let y=0;y<n;y++)for(let x=0;x<n;x++){let i=0,b=0;
for(let dy=-1;dy<=1;dy++)for(let dx=-1;dx<=1;dx++){i|=g[((y+dy+n)%n)*n+((x+dx+n)%n)]<<b;b++}o[y*n+x]=t[i]}return o}
cards.forEach(c=>{const n=+c.dataset.n,t=Uint8Array.from(atob(c.dataset.table),ch=>ch.charCodeAt(0));
const pat=JSON.parse(c.dataset.pat);let g=new Uint8Array(n*n);const oy=(n-pat.length>>1),ox=(n-pat[0].length>>1);
pat.forEach((r,y)=>r.forEach((v,x)=>g[(oy+y)*n+ox+x]=v));c._g=g;c._t=t;c._n=n;});
const reduce=matchMedia('(prefers-reduced-motion: reduce)').matches;
function draw(c){const n=c._n,s=c.width/n,x=c.getContext('2d');x.fillStyle='#e9eeee';x.fillRect(0,0,c.width,c.height);
x.fillStyle='#061a20';for(let i=0;i<n*n;i++)if(c._g[i])x.fillRect((i%n)*s,Math.floor(i/n)*s,s,s)}
cards.forEach(draw);let run=!reduce;
const btn=document.getElementById('play');btn.onclick=()=>{run=!run;btn.textContent=run?'Pause':'Play';btn.setAttribute('aria-pressed',run)};
btn.textContent=run?'Pause':'Play';btn.setAttribute('aria-pressed',run);
setInterval(()=>{if(!run)return;cards.forEach(c=>{c._g=step(c._g,c._t,c._n);draw(c)})},120);
"""


NICKNAMES = {"10588038400140420a00102208": "Pip"}  # Pedro's favourite, 2026-12-22
PINNED = tuple(NICKNAMES)


def card(rec, verdict=None):
    import base64
    bits = rules.bits_from_id(rec["id"])
    table = base64.b64encode(bytes(rules.expand(bits).tolist())).decode()
    ship = max(rec["ships"], key=lambda s: (not s["known_in"], s["count"])) if rec["ships"] else None
    pat = ship["shape"] if ship else [[1, 1, 1], [1, 0, 0], [0, 1, 0]]
    n = max(32, 2 * max(len(pat), len(pat[0])) + 8)
    label = {"named": "Known rule", "checked-known": "Checked: already known",
             "checked-new": "Checked: new", "unverified": "Unverified"}[rec["status"]]
    ships = "; ".join(
        f"period {s['period']}, moves ({s['dy']},{s['dx']}), speed {max(abs(s['dy']), abs(s['dx']))}c/{s['period']}, seen {s['count']}×"
        + (f", known: also a ship in {s['known_in'][0]}" if s["known_in"] else ", not a ship in any named rule")
        for s in rec["ships"][:4]) or "no lone ship found"
    name = rec["bs"] or ("rule " + rec["id"])
    nick = NICKNAMES.get(rec["id"])
    heading = f"{nick}: {name}" if nick else name
    pin = '<p class="pin">Pedro\'s favourite</p>' if nick else ""
    judged = ""
    if verdict and verdict["interesting"]:
        judged = f"<p><strong>Claude's pick:</strong> {html.escape(verdict['why'])}</p>"
    return f"""<article class="card{' pinned' if nick else ''}">{pin}<h2>{html.escape(heading)}</h2>
<canvas width="192" height="192" role="img" aria-label="Animation of {html.escape(heading)}: {'a ship crossing the grid' if ship else 'no ship'}" data-n="{n}" data-table="{table}" data-pat='{json.dumps(pat)}'></canvas>
<p class="badge b-{rec['status']}">{label}</p><p>{html.escape(rec['detail'])}</p>
{judged}<p>Ships: {html.escape(ships)}</p><p>Longest settle: {rec['long_life']} steps. Score {rec['score']}.</p>
<p class="id">id <code>{rec['id']}</code></p></article>"""


def load(*paths):
    """Read results.jsonl files and digest-*.json files. Returns (records, rules read)."""
    recs, read = [], 0
    for p in paths:
        text = Path(p).read_text()
        if str(p).endswith(".json"):
            d = json.loads(text)
            recs += d["records"]
            read += d["records_read"]
        else:
            lines = [json.loads(line) for line in text.splitlines()]
            recs += lines
            read += len(lines)
    for r in recs:  # reapply the current catalogue evidence, so a later check shows up
        r["status"], r["detail"] = catalogue.status(rules.bits_from_id(r["id"]))
    return recs, read


def build(results, out, top=12, title="Automata hunt: morning gallery", header="", verdicts=None):
    recs, read = load(*results) if isinstance(results, (list, tuple)) else load(results)
    if not recs:
        raise SystemExit("::error::gallery: read 0 results")
    recs = list({r["id"]: r for r in recs}.values())
    verdicts = verdicts or {}

    def order(r):  # the judge's picks first, unjudged next, passed over last; score breaks ties
        v = verdicts.get(r["id"])
        return (1 if v is None else 0 if v["interesting"] else 2, -r["score"])

    ranked = sorted(recs, key=order)
    with_ship = [r for r in ranked if r["ships"]]
    pick = (with_ship[:top] + [r for r in ranked if not r["ships"]][: max(0, top - len(with_ship))])[:top]
    pins = [r for i in PINNED for r in recs if r["id"] == i]
    pick = pins + [r for r in pick if r["id"] not in PINNED]
    pick = pick[: max(top, len(pins))]
    n_ship = len(with_ship)
    new = sum(r["status"] == "checked-new" for r in recs)
    named = sum(r["status"] == "named" for r in recs)
    body = "\n".join(card(r, verdicts.get(r["id"])) for r in pick)
    page = f"""<!doctype html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>{html.escape(title)}</title><meta name="claude:search" content="A gallery of 2D cellular automaton rules found by a GPU search. Each card replays a rule and its spaceship in the browser and states whether the find is unverified or checked. Styled as a comic page: deep teal ground, paper cards, ink outlines and hard shadows.">
<link rel="stylesheet" href="https://fonts.googleapis.com/css2?family=Bangers&family=IBM+Plex+Mono&family=IBM+Plex+Sans:wght@400;600&display=swap"><style>
:root {{
  --toon-color-ground: #0a2a33; /** Page background, deep teal. */
  --toon-color-ink: #061a20; /** Outlines, and text on every fill. */
  --toon-color-paper: #e9eeee; /** Panels and bubbles; text on the ground. */
  --toon-color-blue: #6fa6dc;
  --toon-color-red: #e0834a;
  --toon-color-yellow: #dca994;
  --toon-color-violet: #a99ad0;
  --toon-color-blue-text: #2b6eb0; /** Blue for large figures on paper. The fill blue is 2.7:1 on paper; this is 5.3:1. */
  --toon-color-red-text: #aa521d; /** Red for large figures on paper (5.7:1). */
  --toon-color-violet-text: #755db4; /** Violet for large figures on paper (4.9:1). */
  --toon-color-yellow-text: #a45538; /** The accent for large figures on paper (5.4:1). The fill is 1.8:1 on paper. */
  --toon-color-green: #86c49b; /** The ok state: a fill and a shadow. Not a fifth accent. Green says healthy, clear or serving, and nothing else. */
  --toon-color-green-text: #3a774f; /** Green for an ok state's text on paper (5.5:1). The fill green is 1.7:1 on paper. */
  --toon-color-muted: #3f5a61; /** Secondary text on paper. */
  --toon-color-mist: #b4cdd2; /** Secondary text on the ground, and the quiet fill for a closed or inactive state. */
  --toon-color-rule: #d0d9da; /** Grid lines and the current-row fill on paper. */
  --toon-palette-ink-fill: #061a20; /** Ink palette: a dark strip. Its edge is mist, because ink on the teal ground is 1.09:1. */
  --toon-palette-ink-text: #e9eeee; /** 16.9:1 on the ink fill. */
  --toon-palette-ink-state: #e0834a; /** The state word on ink: 5.9:1. */
  --toon-palette-ink-edge: #b4cdd2; /** 9.7:1 against the ground. */
  --toon-palette-ink-shadow: #6fa6dc;
  --toon-palette-ink-accent: #e0834a; /** Lettering fill, with a paper outline. Decoration. */
  --toon-palette-paper-fill: #e9eeee; /** Paper palette: a light strip. */
  --toon-palette-paper-text: #061a20; /** 16.9:1 on the paper fill. */
  --toon-palette-paper-state: #aa521d; /** The state word on paper: 5.7:1. */
  --toon-palette-paper-edge: #061a20;
  --toon-palette-paper-shadow: #6fa6dc;
  --toon-palette-paper-accent: #e0834a; /** Lettering fill, with an ink outline. Decoration. */
  --toon-palette-violet-fill: #a99ad0; /** Violet palette. 7.0:1 against the ground. */
  --toon-palette-violet-text: #061a20; /** 7.7:1 on the violet fill. */
  --toon-palette-violet-state: #061a20; /** The state word is ink, because red on violet fails. */
  --toon-palette-violet-edge: #061a20;
  --toon-palette-violet-shadow: #6fa6dc;
  --toon-palette-violet-accent: #e9eeee; /** Lettering fill, with an ink outline. Decoration. */
  --toon-palette-blue-fill: #6fa6dc; /** Blue palette. 5.7:1 against the ground. */
  --toon-palette-blue-text: #061a20; /** 6.3:1 on the blue fill. */
  --toon-palette-blue-state: #061a20; /** The state word is ink, because red on blue fails. */
  --toon-palette-blue-edge: #061a20;
  --toon-palette-blue-shadow: #a99ad0;
  --toon-palette-blue-accent: #e9eeee; /** Lettering fill, with an ink outline. Decoration. */
  --toon-font-family-display: 'IBM Plex Sans', system-ui, sans-serif;
  --toon-font-family-comic: Bangers, 'Arial Black', Impact, sans-serif;
  --toon-font-family-body: 'IBM Plex Sans', system-ui, sans-serif;
  --toon-font-family-mono: 'IBM Plex Mono', ui-monospace, monospace; /** Labels: badges, chips, stat labels and captions. */
  --toon-font-size-caption2: 11px;
  --toon-font-size-caption1: 12px;
  --toon-font-size-footnote: 13px;
  --toon-font-size-subhead: 15px;
  --toon-font-size-body: 17px;
  --toon-font-size-title3: 20px;
  --toon-font-size-title2: 22px;
  --toon-font-size-title1: 28px;
  --toon-font-fluid-display2: clamp(32px,5.5vw,52px);
  --toon-font-fluid-display1: clamp(44px,10vw,104px);
  --toon-font-fluid-hero: clamp(52px,10vw,144px);
  --toon-space-s1: 4px;
  --toon-space-s2: 8px;
  --toon-space-s3: 12px;
  --toon-space-s4: 16px;
  --toon-space-s5: 20px;
  --toon-space-s6: 24px;
  --toon-space-s8: 32px;
  --toon-radius-group: 12px;
  --toon-radius-card: 16px;
  --toon-radius-hero: 24px;
  --toon-radius-sheet: 28px;
  --toon-radius-toon: 10px;
  --toon-border-toon: 2px;
  --toon-shadow-blue: 4px 4px 0 #6fa6dc;
  --toon-shadow-red: 4px 4px 0 #e0834a;
  --toon-shadow-yellow: 4px 4px 0 #dca994;
  --toon-shadow-violet: 4px 4px 0 #a99ad0;
  --toon-shadow-lift: 6px 7px 0 var(--toon-shadow, #e0834a);
  --toon-shadow-press: 0 0 0 var(--toon-shadow, #e0834a);
  --toon-ease-spring: cubic-bezier(0.175, 0.885, 0.32, 1.275); /** House spring. */
  --toon-ease-bounce: cubic-bezier(0.34, 1.8, 0.5, 1); /** Toon overshoot. */
  --toon-duration-fast: 0.2s;
  --toon-duration-normal: 0.3s;
  --toon-duration-slow: 0.5s;
  --toon-scene-floor: #12404c; /** The stage behind a 3D model, a step lighter than the ground. */
  --toon-scene-grid: #1f5866; /** The grid lines on a 3D scene's floor. */
}}

body{{margin:0;padding:1rem;background:var(--toon-color-ground);color:var(--toon-color-paper);font:var(--toon-font-size-body)/1.5 var(--toon-font-family-body)}}
main{{max-width:72rem;margin:0 auto}}
a.skip{{position:absolute;left:-999px;background:var(--toon-color-paper);color:var(--toon-color-ink);padding:.6rem 1rem;border:2px solid var(--toon-color-ink)}}a.skip:focus{{left:1rem;top:1rem;z-index:9}}
h1{{font:400 var(--toon-font-fluid-display2)/1 var(--toon-font-family-comic);letter-spacing:.04em;color:var(--toon-color-paper);text-shadow:3px 3px 0 var(--toon-color-red);margin:.4rem 0 1rem}}
.lede{{background:var(--toon-color-paper);color:var(--toon-color-ink);border:2px solid var(--toon-color-ink);border-radius:var(--toon-radius-card);box-shadow:var(--toon-shadow-blue);padding:.8rem 1rem;max-width:44rem}}
.grid{{display:grid;gap:1.5rem;margin-top:1.5rem;grid-template-columns:1fr}}
@media(min-width:640px){{.grid{{grid-template-columns:repeat(auto-fill,minmax(260px,1fr))}}}}
.card{{background:var(--toon-color-paper);color:var(--toon-color-ink);border:2px solid var(--toon-color-ink);border-radius:var(--toon-radius-card);box-shadow:var(--toon-shadow-violet);padding:1rem;min-width:0}}
.card.pinned{{box-shadow:var(--toon-shadow-red);grid-column:1/-1}}
@media(min-width:640px){{.card.pinned{{grid-column:span 2}}}}
.card h2{{font-size:var(--toon-font-size-title3);margin:.2rem 0 .6rem;overflow-wrap:anywhere}}
.card p{{margin:.4rem 0;font-size:var(--toon-font-size-subhead)}}
.pin{{display:inline-block;margin:0;padding:.1rem .6rem;background:var(--toon-color-red);color:var(--toon-color-ink);border:2px solid var(--toon-color-ink);border-radius:99px;font:600 var(--toon-font-size-footnote) var(--toon-font-family-mono)}}
canvas{{width:100%;max-width:192px;image-rendering:pixelated;border:2px solid var(--toon-color-ink);border-radius:var(--toon-radius-toon);background:var(--toon-color-paper)}}
.badge{{display:inline-block;padding:.1rem .7rem;border:2px solid var(--toon-color-ink);border-radius:99px;font:600 var(--toon-font-size-footnote) var(--toon-font-family-mono);color:var(--toon-color-ink)}}
.b-checked-new{{background:var(--toon-color-green)}}.b-unverified{{background:var(--toon-color-yellow)}}.b-named,.b-checked-known{{background:var(--toon-color-blue)}}
.id{{font:var(--toon-font-size-footnote) var(--toon-font-family-mono);overflow-wrap:anywhere;color:var(--toon-color-muted)}}
button{{min-height:44px;min-width:88px;font:600 var(--toon-font-size-subhead) var(--toon-font-family-body);border:2px solid var(--toon-color-ink);border-radius:var(--toon-radius-toon);background:var(--toon-color-yellow);color:var(--toon-color-ink);box-shadow:var(--toon-shadow-blue);cursor:pointer}}
button:active{{box-shadow:none;transform:translate(4px,4px)}}
:focus-visible{{outline:3px solid var(--toon-color-paper);outline-offset:3px;box-shadow:0 0 0 6px var(--toon-color-ink)}}
@media(prefers-reduced-motion:reduce){{*{{transition:none!important}}}}
</style></head><body><a class="skip" href="#grid">Skip to the rules</a><main><h1>{html.escape(title)}</h1>{header}
<p class="lede">The night read <strong>{read}</strong> rules. Of the <strong>{len(recs)}</strong> best-scoring rules in this digest, <strong>{n_ship}</strong> showed a lone ship, <strong>{named}</strong> were already named,
and <strong>{new}</strong> passed a catalogue check as new. Every other find is unverified until someone checks the catalogues.</p>
<p><button id="play" aria-pressed="true">Pause</button></p><div class="grid" id="grid" tabindex="-1">{body}</div></main><script>{JS}</script></body></html>"""
    Path(out).write_text(page)
    return len(recs), n_ship, new, len(pick)


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("results", nargs="+")
    ap.add_argument("--out", required=True)
    ap.add_argument("--top", type=int, default=12)
    ap.add_argument("--judge", help="judge.json from `python -m hunt.judge apply`")
    a = ap.parse_args()
    verdicts = json.loads(Path(a.judge).read_text()) if a.judge else None
    print("gallery: read %d results; %d with a ship; %d checked new; %d cards"
          % build(a.results, a.out, a.top, verdicts=verdicts))
