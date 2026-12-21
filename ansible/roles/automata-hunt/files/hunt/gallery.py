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
function draw(c){const n=c._n,s=c.width/n,x=c.getContext('2d');x.fillStyle='#fff8e7';x.fillRect(0,0,c.width,c.height);
x.fillStyle='#1a1a2e';for(let i=0;i<n*n;i++)if(c._g[i])x.fillRect((i%n)*s,Math.floor(i/n)*s,s,s)}
cards.forEach(draw);let run=!reduce;
const btn=document.getElementById('play');btn.onclick=()=>{run=!run;btn.textContent=run?'Pause':'Play';btn.setAttribute('aria-pressed',run)};
btn.textContent=run?'Pause':'Play';btn.setAttribute('aria-pressed',run);
setInterval(()=>{if(!run)return;cards.forEach(c=>{c._g=step(c._g,c._t,c._n);draw(c)})},120);
"""


def card(rec):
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
    return f"""<article class="card"><h3>{html.escape(name)}</h3>
<canvas width="192" height="192" role="img" aria-label="Animation of {html.escape(name)}: {'a ship crossing the grid' if ship else 'no ship'}" data-n="{n}" data-table="{table}" data-pat='{json.dumps(pat)}'></canvas>
<p class="badge b-{rec['status']}">{label}</p><p>{html.escape(rec['detail'])}</p>
<p>Ships: {html.escape(ships)}</p><p>Longest settle: {rec['long_life']} steps. Score {rec['score']}.</p>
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


def build(results, out, top=12, title="Automata hunt: morning gallery", header=""):
    recs, read = load(*results) if isinstance(results, (list, tuple)) else load(results)
    if not recs:
        raise SystemExit("::error::gallery: read 0 results")
    recs = list({r["id"]: r for r in recs}.values())
    ranked = sorted(recs, key=lambda r: -r["score"])
    with_ship = [r for r in ranked if r["ships"]]
    pick = (with_ship[:top] + [r for r in ranked if not r["ships"]][: max(0, top - len(with_ship))])[:top]
    n_ship = len(with_ship)
    new = sum(r["status"] == "checked-new" for r in recs)
    named = sum(r["status"] == "named" for r in recs)
    body = "\n".join(card(r) for r in pick)
    page = f"""<!doctype html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>{html.escape(title)}</title><style>
:root{{color-scheme:light dark;--bg:#fff8e7;--ink:#1a1a2e;--pink:#ff94c8;--card:#fff}}
@media(prefers-color-scheme:dark){{:root{{--bg:#16162a;--ink:#f4efe0;--card:#222244}}canvas{{filter:invert(1) hue-rotate(180deg)}}}}
body{{margin:0;padding:1rem;background:var(--bg);color:var(--ink);font:16px/1.5 system-ui,sans-serif}}
h1{{font-size:1.5rem;margin:.2rem 0}}.grid{{display:grid;gap:1rem;grid-template-columns:repeat(auto-fill,minmax(250px,1fr))}}
.card{{background:var(--card);border:3px solid var(--ink);border-radius:12px;padding:.8rem;box-shadow:4px 4px 0 var(--ink)}}
canvas{{width:100%;max-width:192px;image-rendering:pixelated;border:2px solid var(--ink)}}.badge{{display:inline-block;padding:.1rem .6rem;border:2px solid var(--ink);border-radius:99px;font-weight:700}}
.b-checked-new{{background:#7ee081}}.b-unverified{{background:#ffe08a}}.b-named,.b-checked-known{{background:#cfd8ff}}
.id{{font-size:.8rem;word-break:break-all}}button{{min-height:44px;min-width:88px;font:inherit;font-weight:700;border:3px solid var(--ink);border-radius:10px;background:var(--pink);color:#1a1a2e}}
</style></head><body><main><h1>{html.escape(title)}</h1>{header}
<p>The night read <strong>{read}</strong> rules. <strong>{n_ship}</strong> showed a lone ship, <strong>{named}</strong> were already named,
and <strong>{new}</strong> passed a catalogue check as new. Every other find is unverified until someone checks the catalogues.</p>
<p><button id="play" aria-pressed="true">Pause</button></p><div class="grid">{body}</div></main><script>{JS}</script></body></html>"""
    Path(out).write_text(page)
    return len(recs), n_ship, new, len(pick)


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("results", nargs="+")
    ap.add_argument("--out", required=True)
    ap.add_argument("--top", type=int, default=12)
    a = ap.parse_args()
    print("gallery: read %d results; %d with a ship; %d checked new; %d cards" % build(a.results, a.out, a.top))
