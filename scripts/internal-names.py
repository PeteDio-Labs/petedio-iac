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


def internal_names(text: str) -> list[str]:
    """Names under the top-level `internals:` key. Comments and other sections are skipped."""
    names: list[str] = []
    inside = False
    for line in text.splitlines():
        if re.match(r"^\S", line) and not line.startswith("#"):
            inside = line.rstrip().startswith("internals:")
            continue
        if inside:
            m = re.match(r"^\s+-\s+name:\s*['\"]?([^'\"\s#]+)['\"]?\s*(#.*)?$", line)
            if m:
                names.append(m.group(1))
    return names


def main(argv: list[str]) -> int:
    if len(argv) != 2 or not PREFIX_RE.fullmatch(argv[1]):
        print("usage: internal-names.py PREFIX (^[a-z][a-z0-9-]{1,20}$)", file=sys.stderr)
        return 2
    with open(CALLERS, encoding="utf-8") as f:
        names = internal_names(f.read())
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
