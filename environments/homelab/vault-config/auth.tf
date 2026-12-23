# Auth backends + roles. token_policies reference the vault_policy resources by
# .name so Terraform orders policy creation before the roles that grant them.

# AppRole — machine logins for local Ansible/Terraform runs (role_id + secret_id).
resource "vault_auth_backend" "approle" {
  type = "approle"

  # Vault caps a secret_id's life at the mount's max lease TTL (default 768h, 32 days), so a
  # role's secret_id_ttl above that is silently shortened (PET-687). Raise the cap to match
  # the role setting. default_lease_ttl stays at the system default, so token TTLs do not move.
  tune {
    max_lease_ttl = "${var.approle_secret_id_ttl}s"
  }
}

# Ansible host-config role → ansible policy.
resource "vault_approle_auth_backend_role" "ansible" {
  backend        = vault_auth_backend.approle.path
  role_name      = "ansible"
  token_policies = [vault_policy.ansible.name]
  token_ttl      = 1200
  token_max_ttl  = 3600

  # secret_id_ttl bounds a new secret_id's life (PET-687). It applies to secret_ids minted
  # after the apply; scripts/rotate-approle-secret-id.sh replaces the ones in use.
  # The CIDR lists come from var.approle_operator_cidrs (the LAN by default, PET-885).
  secret_id_ttl         = var.approle_secret_id_ttl
  secret_id_bound_cidrs = var.approle_operator_cidrs
  token_bound_cidrs     = var.approle_operator_cidrs
}

# ansible-247 role → ansible-247 policy (PET-674). The AppRole that claude-ops on
# claude-247 logs in with, so the deploy scripts run there the way they run on the Mac.
# scripts/seed-claude-ops-ansible-approle.sh mints its secret_id on the Mac and delivers it
# to claude-ops's iac clone as .secrets/ansible.{role_id,secret_id}. The file names match
# the Mac's, so the deploy scripts find them where they look on the Mac.
#
# A role of its own, not a second secret_id on `ansible`: the ansible policy reads every
# path under kv/iac, kv/services, kv/db and kv/admin, and ansible-247 reads nine named
# paths (policies.tf). Both CIDR lists pin every login and every token to
# 247's address, so a secret_id copied off the host does not log in anywhere else.
# The TTLs match `ansible`.
resource "vault_approle_auth_backend_role" "ansible_247" {
  backend               = vault_auth_backend.approle.path
  role_name             = "ansible-247"
  token_policies        = [vault_policy.ansible_247.name]
  token_ttl             = 1200
  token_max_ttl         = 3600
  secret_id_bound_cidrs = ["192.168.50.247/32"]
  token_bound_cidrs     = ["192.168.50.247/32"]
}

# The PET-771 collector on 237 signs `inventory-read` certificates and nothing else. The role is
# bound to 237's /32 for both the secret_id and the token, like ansible-247. 237 holds no vault
# CLI, so scripts/seed-collector-237-approle.sh proves the login with curl.
resource "vault_approle_auth_backend_role" "ssh_collector_237" {
  backend               = vault_auth_backend.approle.path
  role_name             = "ssh-collector-237"
  token_policies        = [vault_policy.ssh_sign_inventory_read.name]
  token_ttl             = 600
  token_max_ttl         = 1800
  secret_id_ttl         = var.approle_secret_id_ttl
  secret_id_bound_cidrs = ["192.168.50.237/32"]
  token_bound_cidrs     = ["192.168.50.237/32"]
}

# Local Terraform role → terraform policy.
resource "vault_approle_auth_backend_role" "terraform_local" {
  backend        = vault_auth_backend.approle.path
  role_name      = "terraform-local"
  token_policies = [vault_policy.terraform.name]
  token_ttl      = 1200
  token_max_ttl  = 3600

  # secret_id_ttl bounds a new secret_id's life (PET-687). It applies to secret_ids minted
  # after the apply; scripts/rotate-approle-secret-id.sh replaces the ones in use.
  # The CIDR lists come from var.approle_operator_cidrs (the LAN by default, PET-885).
  secret_id_ttl         = var.approle_secret_id_ttl
  secret_id_bound_cidrs = var.approle_operator_cidrs
  token_bound_cidrs     = var.approle_operator_cidrs
}

# The run's claims from GitHub's signed token, copied into each token's metadata (CHG-0029, PET-1261). Each
# audit line and SSH sign of a mapped role then names run_id, so the run ledger can join a credential to
# the change and the tap that started it. scripts/vault-config-guard.py accepts exactly this map. A claim a
# run lacks, such as environment on a job with no environment, is left out of the metadata.
# Unmapped, because the protected apply cannot change them: the two apply paths' own roles (the Mac applies
# those) and plane_ci, tracker_ci and infra_reconcile, whose sub bindings the protected gate refuses.
locals {
  github_run_claims = {
    run_id       = "run_id"
    run_attempt  = "run_attempt"
    sha          = "sha"
    event_name   = "event_name"
    environment  = "environment"
    workflow_ref = "workflow_ref"
  }
}

# JWT auth for GitHub Actions OIDC. Mounted at a non-default path (`jwt-github`)
# so a future second JWT issuer can coexist. type=jwt validates the Actions OIDC
# token against GitHub's discovery URL.
resource "vault_jwt_auth_backend" "github" {
  path               = "jwt-github"
  type               = "jwt"
  oidc_discovery_url = "https://token.actions.githubusercontent.com"
  bound_issuer       = "https://token.actions.githubusercontent.com"
}

# github-actions role → ci-read policy. role_type MUST be "jwt": the provider
# default is "oidc", and bound_audiences is required for jwt-type roles.
#
# CLAIM BINDING — MAIN-PUSH ONLY (PET-104; was two-sub under PET-29). We bind the
# OIDC `sub` to EXACTLY the one event that legitimately needs homelab creds:
#   - push to main → sub = "repo:<repo>:ref:refs/heads/main"   (apply-on-merge)
# The `pull_request` sub was REMOVED. This is a PUBLIC repo and the apply runner is
# self-hosted inside the homelab, so minting backend/provider creds on a PR run
# (which executes PR-controlled terraform/workflow code) put arbitrary code next to
# live creds. The PR job is now a GitHub-HOSTED, no-Vault fmt/validate
# (.github/workflows/terraform.yml), so nothing on a PR needs — or may mint — a token
# here. Main-only, like the other deploy roles below.
#
# bound_claims_type = "string" → EXACT match (not glob): each claim is a fixed string
# with no wildcard.
#
# NOTE (sibling exposure, separate issue): media-ci below binds only its main-push sub
# now (PET-163), so the exposure this note described is down to nothing here. colatro-ci
# carried the same shape and is simply gone — removed with the rest of Co-latro in
# PET-366. Kept as a marker: if a future role binds `pull_request` on this backend, the
# SAME org-scoped runner (PET-79) serves it, and that is the risk to weigh.
resource "vault_jwt_auth_backend_role" "github_actions" {
  backend           = vault_jwt_auth_backend.github.path
  role_name         = "github-actions"
  role_type         = "jwt"
  user_claim        = "actor"
  claim_mappings    = local.github_run_claims
  bound_audiences   = [var.github_oidc_audience]
  bound_claims_type = "string"
  # ⚠ BOUND TO THE FILE AND THE EVENT, NOT ONLY THE BRANCH (PET-675). It bound only
  # sub, and a workflow_dispatch on main sends the same sub as a push to main, so any
  # workflow on main could mint this role. That was safe only while every workflow on
  # main runs reviewed code. A dispatched job that checks out a PR head breaks that,
  # so the role names terraform.yml and push, as claude-247-deploy does. Claims, not
  # sub, because sub cannot name a file and the id-based migration (PET-360) changes it.
  bound_claims = {
    repository   = var.github_repo
    ref          = "refs/heads/main"
    event_name   = "push"
    workflow_ref = "${var.github_repo}/.github/workflows/terraform.yml@refs/heads/main"
  }
  token_policies = [vault_policy.ci_read.name]
  token_ttl      = 900
}

# media-ci role → media-ci policy. Same JWT backend, separate role so petedio-
# media-iac CI gets ONLY the media-ci policy (minio/proxmox/lxc-ssh + services/
# media), never the broader iac ci-read scope. MAIN-PUSH ONLY (PET-163; was
# two-sub): the pull_request sub was dropped now that media-iac's PR job is a
# GitHub-hosted, no-Vault validate (terraform.yml split) — nothing on a PR needs
# or may mint media-ci. Matches the github-actions role above.
resource "vault_jwt_auth_backend_role" "media_ci" {
  backend           = vault_jwt_auth_backend.github.path
  role_name         = "media-ci"
  role_type         = "jwt"
  user_claim        = "actor"
  claim_mappings    = local.github_run_claims
  bound_audiences   = [var.github_oidc_audience]
  bound_claims_type = "string"
  # workflow_ref pins terraform.yml, the only workflow in petedio-media-iac that mints this
  # role, so no other workflow on main can read its secrets (PET-724).
  bound_claims = {
    sub          = "repo:${var.media_repo}:ref:refs/heads/main"
    workflow_ref = "${var.media_repo}/.github/workflows/terraform.yml@refs/heads/main"
  }
  token_policies = [vault_policy.media_ci.name]
  token_ttl      = 900
  token_max_ttl  = 900
}


# media-dash-cd → the petedio-media-control repo's deploy.yml (PET-355).
#
# ⚠ Bound on `repository` + `ref`, NOT on `sub`. petedio-media-control was created in
# 2026-09 and so emits the ID-QUALIFIED subject
# (`repo:PeteDio-Labs@<org-id>/petedio-media-control@<repo-id>:ref:...`), which no literal
# sub binding can match — the failure mode PET-360 spent a day on, where every mint failed
# and the workflow still reported green. repository + ref is exactly as tight: this repo,
# pushes to main only (a PR run carries ref=refs/pull/N/merge and is excluded).
# pete-bot-cd role -> pete-bot-cd policy (PET-375). The pete-bot repo's deploy.yml
# builds the standalone binary and runs configure-pete-bot.yml against media-dash-237.
# Main-push only: a PR run carries ref=refs/pull/N/merge and is excluded.
resource "vault_jwt_auth_backend_role" "pete_bot_cd" {
  backend           = vault_jwt_auth_backend.github.path
  role_name         = "pete-bot-cd"
  role_type         = "jwt"
  user_claim        = "actor"
  claim_mappings    = local.github_run_claims
  bound_audiences   = [var.github_oidc_audience]
  bound_claims_type = "string"
  # workflow_ref pins deploy.yml, the only workflow in pete-bot that mints this role, so
  # no other workflow on main can read the SSH key. event_name stays open: deploy.yml runs
  # on push and on workflow_dispatch.
  bound_claims = {
    repository   = var.pete_bot_repo
    ref          = "refs/heads/main"
    workflow_ref = "${var.pete_bot_repo}/.github/workflows/deploy.yml@refs/heads/main"
  }
  token_policies = [vault_policy.pete_bot_cd.name]
  token_ttl      = 900
  token_max_ttl  = 900
}

# media-updates role → media-updates policy (PET-395). pete-bot's /update dispatches
# petedio-media-iac's media-updates.yml, and this is the only role that workflow mints.
#
# ⚠ BOUND TO THE WORKFLOW AND THE EVENT, NOT ONLY THE REPO. repository + ref alone would
# let any workflow on media-iac's main mint it, terraform.yml included. workflow_ref pins
# the file and event_name pins workflow_dispatch, so a push or a schedule cannot mint it.
# It binds claims rather than sub, as pete-bot-cd does, because the id-based subject
# migration (PET-360) changes sub.
resource "vault_jwt_auth_backend_role" "media_updates" {
  backend           = vault_jwt_auth_backend.github.path
  role_name         = "media-updates"
  role_type         = "jwt"
  user_claim        = "actor"
  claim_mappings    = local.github_run_claims
  bound_audiences   = [var.github_oidc_audience]
  bound_claims_type = "string"
  bound_claims = {
    repository   = var.media_repo
    ref          = "refs/heads/main"
    event_name   = "workflow_dispatch"
    workflow_ref = "${var.media_repo}/.github/workflows/media-updates.yml@refs/heads/main"
  }
  token_policies = [vault_policy.media_updates.name]
  token_ttl      = 900
  token_max_ttl  = 900
}

resource "vault_jwt_auth_backend_role" "media_dash_cd" {
  backend           = vault_jwt_auth_backend.github.path
  role_name         = "media-dash-cd"
  role_type         = "jwt"
  user_claim        = "actor"
  claim_mappings    = local.github_run_claims
  bound_audiences   = [var.github_oidc_audience]
  bound_claims_type = "string"
  # workflow_ref pins deploy.yml, the only workflow in the media-control repo that mints this
  # role. event_name stays open: deploy.yml runs on push and on workflow_dispatch.
  bound_claims = {
    repository   = var.media_control_repo
    ref          = "refs/heads/main"
    workflow_ref = "${var.media_control_repo}/.github/workflows/deploy.yml@refs/heads/main"
  }
  token_policies = [vault_policy.media_dash_cd.name]
  token_ttl      = 900
  token_max_ttl  = 900
}

# search-cd role → search-cd policy. petedio-search's deploy.yml compiles the binary on the
# runner and runs configure-search.yml against ollama-246 on every push to main, so a deploy no
# longer waits on an operator running scripts/deploy-search.sh. workflow_ref pins deploy.yml, the
# only workflow in that repo that mints this role. event_name admits the two triggers deploy.yml
# has, push and workflow_dispatch, and nothing else.
resource "vault_jwt_auth_backend_role" "search_cd" {
  backend           = vault_jwt_auth_backend.github.path
  role_name         = "search-cd"
  role_type         = "jwt"
  user_claim        = "actor"
  claim_mappings    = local.github_run_claims
  bound_audiences   = [var.github_oidc_audience]
  bound_claims_type = "string"
  bound_claims = {
    repository   = var.search_repo
    ref          = "refs/heads/main"
    event_name   = "push,workflow_dispatch"
    workflow_ref = "${var.search_repo}/.github/workflows/deploy.yml@refs/heads/main"
  }
  token_policies = [vault_policy.search_cd.name]
  token_ttl      = 900
  token_max_ttl  = 900
}

# vault-snapshot role → vault-snapshot policy (PET-109). The raft-snapshot systemd timer
# on .223 (Ansible role vault-snapshot) logs in with this AppRole to take + upload a
# snapshot. Short token TTL — the job runs in seconds and re-auths each run; the secret_id
# is seeded out-of-band on the host (operator, root-only file). See the resilience runbook.
resource "vault_approle_auth_backend_role" "vault_snapshot" {
  backend        = vault_auth_backend.approle.path
  role_name      = "vault-snapshot"
  token_policies = [vault_policy.vault_snapshot.name]
  token_ttl      = 300
  token_max_ttl  = 600
}

# plane-ci role → plane-ci policy. Replaces the GitHub↔Linear auto-advance that was
# uninstalled 2026-08-13; Plane's own GitHub integration is a paid feature and is not
# in the self-hosted Community Edition, so CI moves work-item state itself.
#
# TWO SUBJECTS, and both are needed:
#   * ...:pull_request        → plane-sync.yml (pull_request_target: open/ready/merge)
#   * ...:ref:refs/heads/main → plane-reconcile.yml (nightly schedule runs on main)
#
# Binding the pull_request subject is the thing PET-104 forbade for ci-read. It is
# acceptable HERE, and only here, because vault_policy.plane_ci reads exactly one
# secret whose worst case is a wrong issue status. Read that policy's comment before
# touching this role.
resource "vault_jwt_auth_backend_role" "plane_ci" {
  backend           = vault_jwt_auth_backend.github.path
  role_name         = "plane-ci"
  role_type         = "jwt"
  user_claim        = "actor"
  bound_audiences   = [var.github_oidc_audience]
  bound_claims_type = "string"
  # BOTH SUBJECT FORMS PER REPO — see the variable's comment and infra_reconcile's.
  # GitHub is migrating repos to immutable, id-based subjects; a role bound only to
  # the name form silently stops matching the moment a repo migrates, and plane-sync
  # reports green while moving nothing. Emitting both is direction-agnostic.
  bound_claims = {
    sub = join(",", flatten([
      for name, id in var.plane_repos : [
        "repo:PeteDio-Labs/${name}:ref:refs/heads/main",
        "repo:PeteDio-Labs/${name}:pull_request",
        "repo:PeteDio-Labs@${var.github_org_id}/${name}@${id}:ref:refs/heads/main",
        "repo:PeteDio-Labs@${var.github_org_id}/${name}@${id}:pull_request",
      ]
    ]))
  }
  token_policies = [vault_policy.plane_ci.name]
  token_ttl      = 300
  token_max_ttl  = 300
}

# deploy-tracker role → deploy-tracker policy. The deploy- prefix lets the gated vault-config apply
# create it (vault-config-apply.tf grants sys/policies/acl/deploy-*). petedio-pm's tracker job lists waiting lab-write taps and
# open PRs across the org. MAIN ONLY, never a `pull_request` subject: it reads a GitHub App key.
# Both subject forms, for the same reason as infra-reconcile below.
resource "vault_jwt_auth_backend_role" "tracker_ci" {
  backend           = vault_jwt_auth_backend.github.path
  role_name         = "deploy-tracker"
  role_type         = "jwt"
  user_claim        = "actor"
  bound_audiences   = [var.github_oidc_audience]
  bound_claims_type = "string"
  bound_claims = {
    sub = join(",", [
      "repo:PeteDio-Labs/petedio-pm:ref:refs/heads/main",
      "repo:PeteDio-Labs@${var.github_org_id}/petedio-pm@${var.github_repo_id_pm}:ref:refs/heads/main",
      "repo:PeteDio-Labs/callosum:ref:refs/heads/main",
      "repo:PeteDio-Labs@${var.github_org_id}/callosum@${var.github_repo_id_pm}:ref:refs/heads/main",
    ])
  }
  token_policies = [vault_policy.tracker_ci.name]
  token_ttl      = 300
  token_max_ttl  = 300
}

# infra-reconcile role → infra-reconcile policy (PET-294). The nightly job in
# petedio-vault diffs `pct list` against the vault's own host notes and files drift
# as Plane work items.
#
# MAIN-PUSH ONLY, and that is the whole security argument. It holds a Proxmox
# credential, so it must never be mintable from a `pull_request` subject the way
# plane-ci is — see the policy comment and PET-104. One repo, one subject: the
# vault is the register being verified, so its own CI is what verifies it.
resource "vault_jwt_auth_backend_role" "infra_reconcile" {
  backend           = vault_jwt_auth_backend.github.path
  role_name         = "infra-reconcile"
  role_type         = "jwt"
  user_claim        = "actor"
  bound_audiences   = [var.github_oidc_audience]
  bound_claims_type = "string"
  # ⚠ BOTH SUBJECT FORMS, and that is not belt-and-braces.
  #
  # GitHub is migrating repositories to IMMUTABLE, ID-BASED OIDC subjects. A
  # migrated repo stops sending
  #     repo:PeteDio-Labs/petedio-vault:ref:refs/heads/main
  # and starts sending
  #     repo:PeteDio-Labs@268380060/petedio-vault@1312503638:ref:refs/heads/main
  # so a role bound only to the name form can never match again. Read the live
  # prefix with:
  #     gh api /repos/PeteDio-Labs/<repo>/actions/oidc/customization/sub
  #
  # petedio-vault has already migrated. That is why infra-reconcile could not mint
  # a token — and because the job only WARNED on failure, it reported success
  # nightly while checking nothing (PET-317). Binding both forms means a role
  # keeps working across the migration in either direction, with no wildcards:
  # a glob here would loosen the one control that stops another repo minting a
  # Proxmox credential.
  bound_claims = {
    sub = join(",", [
      "repo:PeteDio-Labs/petedio-vault:ref:refs/heads/main",
      "repo:PeteDio-Labs@${var.github_org_id}/petedio-vault@${var.github_repo_id_vault}:ref:refs/heads/main",
    ])
  }
  token_policies = [vault_policy.infra_reconcile.name]
  token_ttl      = 300
}


# claude-247-deploy role → claude-247-deploy policy (PET-515). petedio-iac's
# ansible-claude-247.yml deploys 247's claude-code role from the homelab runner, and this is
# the only role that workflow mints.
#
# ⚠ BOUND TO THE WORKFLOW AND THE EVENT, NOT ONLY THE REPO, as media-updates is. repository +
# ref alone would let any workflow on this repo's main mint it, and this policy reads four
# App private keys. workflow_ref pins the file and event_name pins workflow_dispatch, so a
# push, a schedule or a pull request cannot mint it. A pull_request run fails both ref and
# event_name, which keeps the PET-104 rule that no PR run on this public repo mints a homelab
# token. It binds claims rather than sub because the id-based subject migration (PET-360)
# changes sub, and sub cannot name the workflow file.
#
# APPLY THIS BEFORE THE FIRST DISPATCH. Until the role exists in Vault, the workflow's login
# fails with a 403 and the play never runs.
resource "vault_jwt_auth_backend_role" "claude_247_deploy" {
  backend           = vault_jwt_auth_backend.github.path
  role_name         = "claude-247-deploy"
  role_type         = "jwt"
  user_claim        = "actor"
  claim_mappings    = local.github_run_claims
  bound_audiences   = [var.github_oidc_audience]
  bound_claims_type = "string"
  bound_claims = {
    repository   = var.github_repo
    ref          = "refs/heads/main"
    event_name   = "workflow_dispatch"
    workflow_ref = "${var.github_repo}/.github/workflows/ansible-claude-247.yml@refs/heads/main"
  }
  token_policies = [vault_policy.claude_247_deploy.name]
  token_ttl      = 900
}

# lab-action-read role → lab-action-read policy (PET-861). lab-action.yml runs lab-verify.sh or
# lab-updates.sh on the homelab runner when a thread dispatches it, with no approval, because both
# scripts only check. The policy signs one SSH role whose certificate works only from the runners.
#
# ⚠ BOUND TO THE WORKFLOW AND THE EVENT, as claude-247-deploy is. workflow_ref pins the file and
# event_name pins workflow_dispatch, so a push, a schedule or a pull request cannot mint it, and no
# other workflow on main can either. A dispatch needs write access, so a fork cannot start one.
# Writes get their own role in a later phase, bound to the `lab-write` environment, which waits
# on Pedro's approval in GitHub.
resource "vault_jwt_auth_backend_role" "lab_action_read" {
  backend           = vault_jwt_auth_backend.github.path
  role_name         = "lab-action-read"
  role_type         = "jwt"
  user_claim        = "actor"
  claim_mappings    = local.github_run_claims
  bound_audiences   = [var.github_oidc_audience]
  bound_claims_type = "string"
  bound_claims = {
    repository   = var.github_repo
    ref          = "refs/heads/main"
    event_name   = "workflow_dispatch"
    workflow_ref = "${var.github_repo}/.github/workflows/lab-action.yml@refs/heads/main"
  }
  token_policies = [vault_policy.lab_action_read.name]
  token_ttl      = 900
}

# terraform-plan role → ci-read policy (PET-866). terraform-plan.yml plans a same-repo pull
# request on the homelab runner and comments the result, so a thread reads the plan and Pedro
# does not run it by hand.
#
# ⚠ THIS ROLE HANDS A PULL REQUEST'S TERRAFORM THE SAME READ CREDENTIALS THE APPLY JOB HOLDS.
# PET-104 removed the pull_request subject from github-actions for that reason, so the binding
# below is not a pull_request subject. The workflow is triggered by `workflow_run`, which runs the
# copy of terraform-plan.yml on main with ref=refs/heads/main, so a PR cannot edit the steps that
# hold the token. workflow_ref pins that file and event_name pins workflow_run, so a push, a
# schedule, a dispatch or a pull_request run mints nothing. The pull request's code is checked
# out into a separate directory, and scripts/tf-plan-guard.py refuses to plan any change that
# adds a provisioner, an external or http data source, a non-local source or a lock-file change.
# It binds claims rather than sub because the id-based subject migration (PET-360) changes sub.
#
# APPLY THIS BEFORE THE FIRST PLAN. Until the role exists in Vault, the workflow's login fails
# with a 403, the run is red, and the comment says the plan did not run.
resource "vault_jwt_auth_backend_role" "terraform_plan" {
  backend           = vault_jwt_auth_backend.github.path
  role_name         = "terraform-plan"
  role_type         = "jwt"
  user_claim        = "actor"
  claim_mappings    = local.github_run_claims
  bound_audiences   = [var.github_oidc_audience]
  bound_claims_type = "string"
  bound_claims = {
    repository   = var.github_repo
    ref          = "refs/heads/main"
    event_name   = "workflow_run"
    workflow_ref = "${var.github_repo}/.github/workflows/terraform-plan.yml@refs/heads/main"
  }
  token_policies = [vault_policy.ci_read.name]
  token_ttl      = 900
}

# deploy-terraform-plan: terraform-plan.yml's narrow role (2026-11-07 audit), with the
# deploy-terraform-plan policy, which has no read of kv/iac/lxc-ssh. The name starts with `deploy-`
# so the gated apply may create it.
#
# ⚠ IT BINDS A DIFFERENT WORKFLOW FILE, terraform-plan-pr.yml, on purpose. The gated apply cannot
# delete the terraform-plan role above, which still carries ci-read. Once the workflow is renamed
# to terraform-plan-pr.yml and uses this role, no token a run mints can match the old role's
# workflow_ref, so the old role is unreachable without a reviewed merge that recreates a file
# named terraform-plan.yml. Delete the old role the next time a Mac apply runs for another reason.
resource "vault_jwt_auth_backend_role" "deploy_terraform_plan" {
  backend           = vault_jwt_auth_backend.github.path
  role_name         = "deploy-terraform-plan"
  role_type         = "jwt"
  user_claim        = "actor"
  claim_mappings    = local.github_run_claims
  bound_audiences   = [var.github_oidc_audience]
  bound_claims_type = "string"
  bound_claims = {
    repository   = var.github_repo
    ref          = "refs/heads/main"
    event_name   = "workflow_run"
    workflow_ref = "${var.github_repo}/.github/workflows/terraform-plan-pr.yml@refs/heads/main"
  }
  token_policies = [vault_policy.terraform_plan.name]
  token_ttl      = 900
  token_max_ttl  = 900
}

# deploy-media-plan: petedio-media-iac's terraform-plan-pr.yml role. It plans a same-repo pull
# request's media Terraform on the homelab runner and comments the result.
#
# ⚠ BOUND TO THE WORKFLOW AND THE EVENT, as deploy-terraform-plan is. workflow_run runs main's copy
# of the file, so a pull request cannot change which code mints this role. The role reads only
# kv/iac/minio and kv/iac/proxmox (policies.tf). The gated apply's guard allowlists petedio-iac
# alone, so a Mac `apply-vault-config.sh` creates this role.
resource "vault_jwt_auth_backend_role" "deploy_media_plan" {
  backend           = vault_jwt_auth_backend.github.path
  role_name         = "deploy-media-plan"
  role_type         = "jwt"
  user_claim        = "actor"
  claim_mappings    = local.github_run_claims
  bound_audiences   = [var.github_oidc_audience]
  bound_claims_type = "string"
  bound_claims = {
    repository   = var.media_repo
    ref          = "refs/heads/main"
    event_name   = "workflow_run"
    workflow_ref = "${var.media_repo}/.github/workflows/terraform-plan-pr.yml@refs/heads/main"
  }
  token_policies = [vault_policy.deploy_media_plan.name]
  token_ttl      = 900
  token_max_ttl  = 900
}

# llm-gateway on 237 (llm-gateway#5): reads kv/services/anthropic and nothing else. Both CIDR lists pin
# the login and every token to 237, so a secret_id copied off the host logs in nowhere else. A secret_id
# lives for var.approle_secret_id_ttl. When it ends, the gateway reports vault_denied to Loki and the
# hosted lanes switch off until scripts/seed-llm-gateway-anthropic.sh mints a new one.
resource "vault_approle_auth_backend_role" "llm_gateway" {
  backend               = vault_auth_backend.approle.path
  role_name             = "llm-gateway"
  token_policies        = [vault_policy.llm_gateway.name]
  token_ttl             = 600
  token_max_ttl         = 1800
  secret_id_ttl         = var.approle_secret_id_ttl
  secret_id_bound_cidrs = ["192.168.50.237/32"]
  token_bound_cidrs     = ["192.168.50.237/32"]
}
