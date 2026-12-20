<!--
  petedio-iac PR template (PET-149). The verification-evidence block below is the SINGLE
  place the reviewer (PET-135) and Pedro read to judge a PR — fill it; don't make them
  re-derive it. Delete guidance comments as you go. Every PR MUST arrive with this filled.
-->

## What & why

<!-- One or two lines: what this changes and why. -->

Closes **PET-____**.

Change: <!-- CHG-nnnn when this PR belongs to an open change; delete the line for solo work (petedio-pm docs/changes.md). Put it in the commit message too, so the thread-pr check sees it. -->

## What was done

<!-- Bullet the concrete changes (files / resources / roles touched). -->

-

## Verification evidence

> The author verifies what's cheap locally; the **authoritative** `plan`/`--check` and every
> apply are the operator's (hard rules). Fill every row — "n/a" is a valid answer, blank is not.

**Terraform** (if any `*.tf` changed; else "no `.tf` changed"):
- `terraform fmt -check -recursive`: <!-- pass / fail -->
- `terraform validate`: <!-- pass / fail / n/a — note which workspace(s): homelab, vault-config -->
- **Plan impact** (add/change/destroy): <!-- e.g. "0/0/0 — no .tf changed" · "move-only (0/0/0)" ·
  "TF changed → operator runs the authoritative plan (the author may lack backend creds); see the
  apply-on-merge log". An empty/no-op plan where a change was intended is a FAILURE, not a pass. -->

**Ansible** (if any playbook/role changed; else "no Ansible changed"):
- `ansible-playbook --syntax-check`: <!-- pass / fail / n/a -->
- `yamllint` / `ansible-lint`: <!-- pass / no NEW violations vs main / fail -->

**Other** (if applicable):
- Tests (e.g. Co-latro `bun test`): <!-- pass / fail / n/a — a failing-test PR must be a DRAFT -->
- Scripts: <!-- bash -n / shellcheck / a real dry-run, if a script changed -->

## Gates

- [ ] **Not `import-gated`.** If this is `import-gated` (a human `terraform import` is required
      before merge), add the **`import-gated` label** to this PR — the `import-gated-guard` check
      then **blocks merge** until you run the import, confirm the operator's (post-merge) plan is
      a **no-op**, and remove the label. Agents never advance an import-gated PR past PR. (PET-144)
- [ ] **No secrets** in the diff or this description — Vault paths referenced by name only.
- [ ] Touches **one repo** only (this one).

## Manual steps for Pedro

<!-- Anything the author can't safely do: terraform apply/import/state, Vault-config apply,
     SSH/Ansible against live hosts, repo-settings or network changes, MinIO bucket creation,
     etc. Write the exact commands. "None" if there are none. -->

None.

---
<sub>Merges go by tier (`PET-645`): the merge desk takes tiers 0-1, Pedro takes tier 2. Squash-merge; the apply-on-merge log is the record.</sub>
