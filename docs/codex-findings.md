# Codex findings catalog

Codex reviews each PeteDio-Labs PR on codex-248 and posts findings as `[P0]` to `[P3]`. This page
tallies those findings by pattern, names the lint rule that catches each pattern, and says why
the others cannot be linted. A repeat mistake that a script can check belongs in
`scripts/lint-repeat-bugs.py` or `scripts/lint-pr-text.py`. A finding that needs judgment stays with the review.

The patterns live in `scripts/codex-patterns.json`. That file is the single home. The table below is a
snapshot of `scripts/codex-status.py catalog` on 2026-12-16, which read 2,056 PRs in 13 repositories,
842 Codex reviews and 930 findings. About a quarter of the findings match no pattern. Most of those are
one-off logic bugs in a single script. The matching is by keyword, so read each count as an estimate.

## Snapshot

| Pattern | Findings | PRs | Repos | Rule |
|---|---|---|---|---|
| A guest, count or list entry missing from an inventory | 106 | 61 | petedio-iac 71, petedio-vault 12, pete-bot 9, petedio-workspace 7, petedio-media-iac 4, petedio-media-control 3 | none: Needs the live cluster. lab-verify compares inventory to pvesh. |
| Vault or IAM grant too wide, too narrow or missing | 104 | 63 | petedio-iac 80, petedio-workspace 14, pete-bot 4, petedio-vault 2, petedio-media-iac 1, petedio-media-control 1, petedio-pm 1, petedio-usaa 1 | none: Scope is a judgment about intent. The vault-config guard covers the privileged paths. |
| Action runs before its precondition holds (firewall, registration, proof) | 93 | 63 | petedio-iac 68, petedio-workspace 8, petedio-media-control 5, petedio-vault 5, pete-bot 5, petedio-media-iac 1, petedio-pm 1 | none: Needs data-flow reasoning across tasks. Review reads it; a regex cannot. |
| Changed branch has no regression test | 89 | 63 | petedio-iac 53, petedio-media-control 12, pete-bot 9, petedio-pm 7, petedio-workspace 6, petedio-vault 2 | none: Whether a test is enough is a judgment. |
| State not persisted, retried or rolled back after a partial failure | 72 | 46 | petedio-iac 54, pete-bot 6, petedio-media-iac 5, petedio-vault 3, petedio-workspace 2, petedio-media-control 1, petedio-pm 1 | none: Depends on what the script changes. A test with a failing shim finds it. |
| Prose out of step with the change | 69 | 57 | petedio-iac 34, petedio-vault 16, pete-bot 7, petedio-workspace 6, petedio-pm 5, petedio-media-iac 1 | none: Prose accuracy is a judgment. |
| Pre-approval or review-skip claim in PR or work item text | 54 | 37 | petedio-iac 47, petedio-workspace 5, petedio-vault 1, pete-bot 1 | `pr-text` |
| Guard that parses shell text misses a shape (heredoc, option, substitution, xargs) | 35 | 12 | petedio-workspace 28, petedio-iac 7 | none: Needs a parser test corpus. src/desk tests in pete-bot carry it. |
| Secret passed in a command's arguments | 20 | 16 | petedio-iac 16, petedio-workspace 2, petedio-media-iac 2 | `argv` |
| Failure swallowed or wrong exit status | 20 | 17 | petedio-iac 17, pete-bot 2, petedio-workspace 1 | none: Partly covered by pipefail. The rest depends on intent. |
| Download or dependency with no pinned checksum or version | 19 | 13 | petedio-iac 18, pete-bot 1 | `download` |
| PR names no PET item | 12 | 9 | petedio-iac 11, petedio-media-iac 1 | `pr-text` |
| Secret file created readable before it is restricted | 7 | 6 | petedio-iac 5, petedio-media-iac 1, petedio-pm 1 | `secretfile` |
| Pipe masks the failure of its first command | 7 | 6 | petedio-iac 6, petedio-vault 1 | `pipefail` |
| Flag read as a string where "false" is truthy | 7 | 3 | petedio-iac 5, petedio-workspace 2 | `bool` |
| Pattern or glob too broad or unanchored | 3 | 3 | petedio-iac 1, petedio-media-control 1, petedio-pm 1 | none: Needs the matcher's intended scope. |
| Unguarded glob loop runs once on a literal name | 1 | 1 | petedio-iac 1 | `glob` |

## Rules that came from this page

| Rule | Script | What it rejects | Waiver |
|---|---|---|---|
| `bool` | `lint-repeat-bugs.py` | A flag variable read in `when:` with no `| bool` (PET-396) | none |
| `glob` | `lint-repeat-bugs.py` | A `for` over a glob with no existence guard | `# lint-ok: <reason>` |
| `pipefail` | `lint-repeat-bugs.py` | A changed script that pipes with `pipefail` off (PET-19) | none |
| `argv` | `lint-repeat-bugs.py` | A secret in `curl -H`, `-d` or `jq --arg` (iac#925, iac#705) | `# lint-ok: <reason>` |
| `download` | `lint-repeat-bugs.py` | A `curl -o`, `wget`, `curl \| sh` or `get_url` with no checksum (iac#926) | `# lint-ok: <reason>` |
| `secretfile` | `lint-repeat-bugs.py` | A secret-named file written with no earlier `umask 077`, or copied with no `mode:` (iac#705) | `# lint-ok: <reason>` |
| `expandvars` | `lint-repeat-bugs.py` | A `runuser` command task with `$HOME` or another environment variable in its arguments and no `expand_argument_vars: false` (iac#931) | `# lint-ok: <reason>` |
| `pr-text` | `lint-pr-text.py` | A PR with no `PET-<n>`, or a pre-approval or review-skip claim in its body | `lint-ok:` on the line |

The changed-file rules (`pipefail`, `argv`, `download`, `secretfile`) read only files a branch changes,
so a legacy file does not block an unrelated PR. Each rule prints what it examined and has a canary in
`scripts/test-lint-repeat-bugs.py` that must fail.

## Which PRs got a Codex review

To list every PR with its Codex status, run:

```bash
scripts/codex-status.py list --state all --days 14
```

The status is one of `clean`, `findings`, `escalate`, `stale`, `rate-limited`, `none` or `fault`. Only `petedio-codex-review[bot]` counts as Codex, and a review with no known verdict is a `fault` that fails the command. `stale` means Codex
reviewed an older head than the PR has now. `rate-limited` means no Codex review and a comment says Codex was
out. The command prints how many PRs it read and exits non-zero on an API error or when it read none.

## Feed a finding back

After each Codex review that returns findings, run:

```bash
scripts/codex-status.py findings <repo> <pr>
```

Each finding prints with its pattern and rule. A finding that prints `NEW PATTERN` needs one of two things in the
same PR as its fix:

1. A rule in `scripts/lint-repeat-bugs.py`, a canary in its test, and a `rule` entry in `scripts/codex-patterns.json`.
2. A pattern in `scripts/codex-patterns.json` with a `why` that says what makes it a judgment call.

To refresh the snapshot above, run `scripts/codex-status.py catalog` and paste the table. The `codex-review`
skill (step 5) carries this loop.
