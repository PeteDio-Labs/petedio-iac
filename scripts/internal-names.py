#!/usr/bin/env python3
"""internal-names.py PREFIX: print the internal key names that start with PREFIX-.

Reads the `internals:` list in secrets/callers.yml with the standard library only, so a CI deploy
in another repository can run it from its petedio-iac checkout without installing PyYAML. The
deploy then reads each name at kv/callers/internal/<name> and lets it override the legacy
token_<caller> field, as scripts/internal-callers.sh does for a by-hand deploy (PET-978).

A listed name with no key in Vault is the deploy's failure to raise, not this script's: callers.yml
is the declared set, and a declared key that was never minted must stop the deploy. The last line
on stderr says how many names the file lists and how many matched, so an empty match is a result.
scripts/test-keys.py checks this reader against keys.py's own parse of the file.
"""
from __future__ import annotations

import os
import re
import sys

CALLERS = os.environ.get("KEYS_CALLERS") or os.path.join(
    os.path.dirname(os.path.abspath(__file__)), "..", "secrets", "callers.yml")
NAME_RE = re.compile(r"^[a-z][a-z0-9-]{1,30}$")
PREFIX_RE = re.compile(r"^[a-z][a-z0-9-]{1,20}$")


def _strip_quoted(line: str) -> str:
    return re.sub(r"\"[^\"]*\"|'[^']*'", '""', line)


def internal_names(text: str) -> list[str]:
    """Names under the top-level `internals:` key, in the canonical shape only.

    A shape this reader cannot prove it reads in full raises ValueError, so a deploy fails
    instead of reading fewer names than keys.py parses: a flow list, a mapping with `name` after
    another key, a quoted `name` key, or any `name:` in the section that no item line accounts
    for. The canonical item is `  - name: <name>`, and the sequence may also be unindented.
    """
    names: list[str] = []
    inside = False
    for raw in text.splitlines():
        line = raw.rstrip()
        if not line or line.lstrip().startswith("#"):
            continue
        if re.match(r"^[A-Za-z\"']", line):  # a top-level key
            head = re.match(r"^[\"']?internals[\"']?\s*:(.*)$", line)
            inside = bool(head)
            if head:
                rest = head.group(1).strip()
                if rest and rest != "[]" and not rest.startswith("#"):
                    raise ValueError("internals is not a block list (flow or inline value)")
            continue
        if not inside:
            continue
        probe = _strip_quoted(line)
        if "{" in probe or "[" in probe:
            raise ValueError(f"flow style inside internals: {raw.strip()!r}")
        if re.search(r"""["']name["']\s*:""", line):
            raise ValueError(f"quoted name key inside internals: {raw.strip()!r}")
        m = re.match(r"^\s*-\s+name:\s*['\"]?([^'\"\s#]+)['\"]?\s*(#.*)?$", line)
        if m:
            names.append(m.group(1))
        elif re.search(r"\bname\s*:", probe):
            raise ValueError(f"a name key this reader does not take: {raw.strip()!r}")
    return names


def main(argv: list[str]) -> int:
    if len(argv) != 2 or not PREFIX_RE.fullmatch(argv[1]):
        print("usage: internal-names.py PREFIX (^[a-z][a-z0-9-]{1,20}$)", file=sys.stderr)
        return 2
    with open(CALLERS, encoding="utf-8") as f:
        try:
            names = internal_names(f.read())
        except ValueError as e:
            print(f"internal-names: refusing to guess: {e}", file=sys.stderr)
            return 1
    bad = [n for n in names if not NAME_RE.fullmatch(n)]
    if bad:
        print(f"internal-names: names outside {NAME_RE.pattern}: {bad}", file=sys.stderr)
        return 1
    hit = sorted(n for n in names if n.startswith(argv[1] + "-"))
    for n in hit:
        print(n)
    print(f"internal-names: read {len(names)} internal names in callers.yml; {len(hit)} start with {argv[1]}-",
          file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
