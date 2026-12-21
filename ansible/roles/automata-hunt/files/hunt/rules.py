"""Rules as 512-entry lookup tables over the 3x3 neighbourhood.

A neighbourhood index is sum(cell[dy,dx] << ((dy+1)*3 + dx+1)), so bit 4 is the centre.
An isotropic rule gives the same output to every rotation and reflection of a neighbourhood.
There are 102 such classes, so an isotropic rule is 102 bits (Hensel's non-totalistic space).
Life-like B/S rules are the totalistic subset: output depends on centre and neighbour count.
"""
import random

import numpy as np

CENTER = 4


def _transforms():
    """The eight symmetries of a 3x3 grid, as permutations of bit positions."""
    pos = [(y, x) for y in range(3) for x in range(3)]

    def idx(y, x):
        return y * 3 + x

    fns = [
        lambda y, x: (y, x),
        lambda y, x: (x, 2 - y),
        lambda y, x: (2 - y, 2 - x),
        lambda y, x: (2 - x, y),
        lambda y, x: (y, 2 - x),
        lambda y, x: (2 - y, x),
        lambda y, x: (x, y),
        lambda y, x: (2 - x, 2 - y),
    ]
    return [[idx(*f(y, x)) for (y, x) in pos] for f in fns]


def _orbits():
    perms = _transforms()
    seen = {}
    orbits = []
    for n in range(512):
        if n in seen:
            continue
        members = set()
        for p in perms:
            m = 0
            for src in range(9):
                if n >> src & 1:
                    m |= 1 << p[src]
            members.add(m)
        for m in members:
            seen[m] = len(orbits)
        orbits.append(sorted(members))
    return orbits, seen


ORBITS, ORBIT_OF = _orbits()
N_ORBITS = len(ORBITS)  # 102
assert N_ORBITS == 102


def expand(bits):
    """102 orbit bits -> 512-entry uint8 table."""
    t = np.zeros(512, np.uint8)
    for o, members in enumerate(ORBITS):
        if bits[o]:
            t[members] = 1
    return t


def compress(table):
    """512 table -> 102 orbit bits, or None if the table is not isotropic."""
    bits = np.zeros(N_ORBITS, np.uint8)
    for o, members in enumerate(ORBITS):
        v = table[members]
        if v.min() != v.max():
            return None
        bits[o] = v[0]
    return bits


def rule_id(bits):
    """Canonical id: the 102 orbit bits as 26 hex digits. Two rules are equal iff their ids are."""
    n = 0
    for o in range(N_ORBITS):
        n |= int(bits[o]) << o
    return f"{n:026x}"


def bits_from_id(rid):
    n = int(rid, 16)
    return np.array([(n >> o) & 1 for o in range(N_ORBITS)], np.uint8)


def from_bs(birth, survive):
    """Life-like B/S (digits of neighbour counts) -> orbit bits."""
    bits = np.zeros(N_ORBITS, np.uint8)
    for n in range(512):
        centre = n >> CENTER & 1
        count = bin(n).count("1") - centre
        if count in (survive if centre else birth):
            bits[ORBIT_OF[n]] = 1
    return bits


def to_bs(bits):
    """Orbit bits -> 'B3/S23' when the rule is totalistic, else None."""
    table = expand(bits)
    born, surv = set(), set()
    for n in range(512):
        centre = n >> CENTER & 1
        count = bin(n).count("1") - centre
        (surv if centre else born).add(count) if table[n] else None
    for n in range(512):
        centre = n >> CENTER & 1
        count = bin(n).count("1") - centre
        if bool(table[n]) != (count in (surv if centre else born)):
            return None
    return "B" + "".join(map(str, sorted(born))) + "/S" + "".join(map(str, sorted(surv)))


def parse_bs(s):
    b, sv = s.upper().split("/")
    return from_bs([int(c) for c in b[1:]], [int(c) for c in sv[1:]])


LIFE = parse_bs("B3/S23")


def no_birth_from_empty(bits):
    """Reject rules where an empty field comes alive (B0): they have no sparse structure."""
    return bits[ORBIT_OF[0]] == 0


def sample(rng: random.Random):
    """Draw one isotropic rule. Mix mutants of Life, random totalistic and biased random rules."""
    r = rng.random()
    if r < 0.35:
        bits = LIFE.copy()
        for o in rng.sample(range(N_ORBITS), rng.randint(1, 8)):
            bits[o] ^= 1
    elif r < 0.55:
        bits = from_bs([c for c in range(1, 9) if rng.random() < rng.uniform(0.1, 0.4)],
                       [c for c in range(0, 9) if rng.random() < rng.uniform(0.2, 0.6)])
    else:
        pb, ps = rng.uniform(0.04, 0.3), rng.uniform(0.2, 0.8)
        bits = np.zeros(N_ORBITS, np.uint8)
        for o, members in enumerate(ORBITS):
            centre = members[0] >> CENTER & 1
            bits[o] = 1 if rng.random() < (ps if centre else pb) else 0
    bits[ORBIT_OF[0]] = 0
    return bits
