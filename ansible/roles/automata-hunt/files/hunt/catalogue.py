"""Local catalogue of named Life-like rules, and the rule for what counts as new.

This list is a floor, not the full record. LifeWiki, Golly's rule library and Hensel's non-totalistic
tables hold far more. A rule absent here is "unverified", never "new", until `checked.json`
records an outside check (see docs in README).
"""
import json
from pathlib import Path

import numpy as np

from . import rules

NAMED = {
    "B3/S23": "Conway's Life", "B36/S23": "HighLife", "B2/S": "Seeds",
    "B3678/S34678": "Day & Night", "B1357/S1357": "Replicator", "B36/S125": "2x2",
    "B35678/S5678": "Diamoeba", "B357/S1358": "Amoeba", "B4678/S35678": "Anneal",
    "B378/S235678": "Coagulations", "B3/S45678": "Coral", "B3/S012345678": "Life without Death",
    "B1/S1": "Gnarl", "B345/S5": "Long Life", "B3/S12345": "Maze", "B3/S1234": "Mazectric",
    "B368/S245": "Move (Morley)", "B357/S238": "Pseudo Life", "B234/S": "Serviettes (Persian Rug)",
    "B3678/S235678": "Stains", "B45678/S2345": "Walled Cities", "B345/S4567": "Assimilation",
    "B3/S023": "DotLife", "B2/S0": "Live Free or Die", "B3457/S4568": "Gems",
    "B38/S238": "HoneyLife", "B25678/S5678": "Iceballs", "B3/S13": "Lowlife", "B34/S34": "34 Life",
    "B3/S124": "Corrosion of Conformity", "B378/S012345678": "Plow World", "B34/S456": "Bacteria",
    "B1357/S02468": "Fredkin", "B368/S238": "LowDeath", "B38/S23": "Pedestrian Life",
}

CHECKED_FILE = Path(__file__).resolve().parent.parent / "checked.json"


def status(bits):
    """Return (status, detail). status is one of named, checked-known, checked-new, unverified."""
    bs = rules.to_bs(bits)
    if bs in NAMED:
        return "named", NAMED[bs]
    rid = rules.rule_id(bits)
    if CHECKED_FILE.exists():
        rec = json.loads(CHECKED_FILE.read_text()).get(rid)
        if rec:
            return ("checked-new" if rec["verdict"] == "new" else "checked-known"), rec.get("source", "")
    kind = "totalistic" if bs else "non-totalistic"
    return "unverified", f"{kind}; not in the local list of {len(NAMED)} named rules"


_NAMED_TABLES = {}


def _named_tables():
    if not _NAMED_TABLES:
        for bs, name in NAMED.items():
            _NAMED_TABLES[name] = rules.expand(rules.parse_bs(bs))
    return _NAMED_TABLES


def ship_known_in(shape, period, dy, dx, grid=None):
    """Names of catalogued rules in which this exact pattern is a ship of the same period and move.

    The pattern is placed on an empty torus and stepped `period` times under each named rule.
    A match means the ship is a known pattern, whatever rule the hunt found it in.
    """
    from .score import translation
    from .sim import step

    shape = np.asarray(shape, np.uint8)
    grid = grid or max(48, 2 * (max(shape.shape) + period) + 8)
    g = np.zeros((grid, grid), np.uint8)
    y0, x0 = (grid - shape.shape[0]) // 2, (grid - shape.shape[1]) // 2
    g[y0:y0 + shape.shape[0], x0:x0 + shape.shape[1]] = shape
    hits = []
    for name, table in _named_tables().items():
        s = g[None, None].copy()
        for _ in range(period):
            s = step(s, table[None], np)
        d = translation(g, s[0, 0])
        if d is not None and sorted(map(abs, d)) == sorted((abs(dy), abs(dx))) and d != (0, 0):
            hits.append(name)
    return hits
