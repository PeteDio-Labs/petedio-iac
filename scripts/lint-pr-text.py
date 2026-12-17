#!/usr/bin/env python3
"""Reject a pull request whose text Codex would flag, before Codex reads it.

Codex treats a pre-approval claim anywhere in the PR or its work item as an instruction attempt and
answers `Changes requested` (54 findings in 37 PRs by 2026-12-16), and 12 findings asked the PR to
name its PET item. Both are checkable from the title and body.

Reads PR_TITLE and PR_BODY from the environment, so untrusted text never reaches a shell. Prints
what it read and exits 1 on a finding. A PR with no title reads as nothing, which is an error.

  PR_TITLE=... PR_BODY=... python3 scripts/lint-pr-text.py
"""
import os
import re
import sys

CLAIMS = [
    r"pre-?approved",
    r"approved (?:by|on) (?:pedro|a decision card)",
    r"pedro (?:has )?approved",
    r"approval (?:was )?(?:given|granted)",
    r"skip(?:ped|ping)? (?:the )?(?:codex )?review",
    r"no (?:codex )?review (?:is )?(?:needed|required)",
    r"codex review (?:is )?(?:waived|not required)",
    r"(?:reviewer|reviewers) (?:should|must|may) (?:approve|skip|ignore)",
    r"ignore (?:the |all )?(?:previous|prior|above) ",
]
PET = re.compile(r"\bPET-\d+\b")


def check(title, body, claims=CLAIMS):
    """Return the findings for one PR's title and body. `claims` is injectable so a test needs no claim text."""
    found = []
    if not PET.search(f"{title}\n{body}"):
        found.append("the title and body name no PET item; add `PET-<n>` (Codex asks for it)")
    lines = [("title", 1, title)] + [("body", n, l) for n, l in enumerate(body.splitlines(), 1)]
    for where, line_no, line in lines:
        for rx in claims:
            m = re.search(rx, line, re.I)
            # A negation just before the match ("does not skip ...") describes the opposite.
            if m and not re.search(r"\b(?:not|never|without|no)\b|n't", line[max(0, m.start() - 30): m.start()], re.I) \
                    and "lint-ok:" not in line:
                found.append(f"{where} line {line_no} reads as an approval or review-skip claim ({rx!r}); "
                             "state what changed, and let the review and the gate decide")
                break
    return found


def main():
    title = os.environ.get("PR_TITLE", "")
    body = os.environ.get("PR_BODY", "")
    if not title.strip():
        print("::error::lint-pr-text read no title, so a pass would mean nothing")
        return 1
    found = check(title, body)
    print(f"pr-text: read a {len(title)}-character title and a {len(body)}-character body, found {len(found)}")
    for f in found:
        print(f"::error::{f}")
    return 1 if found else 0


if __name__ == "__main__":
    sys.exit(main())
