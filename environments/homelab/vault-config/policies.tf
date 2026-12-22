# Least-privilege policies for the KV v2 engine (mounts.tf). KV v2 splits the API:
# secret values live under kv/data/<path> and listing/metadata under
# kv/metadata/<path>. All three policies are READ + LIST only — no create/update/
# delete — so a leaked token can read scoped secrets but never mutate the store.
#
# PET-112: each policy's kv/metadata LIST grant is scoped to the SAME top-level
# prefixes it can read (iac/poker/admin/services), not a blanket kv/metadata/*.
# A blanket grant let any leaked CI token enumerate every secret PATH NAME across
# tenants (e.g. `vault kv list kv/` showing poker/admin/services). Per-prefix list
# keeps same-tenant listing working while removing cross-tenant name enumeration;
# `vault kv list kv/` (= LIST kv/metadata/) is no longer permitted.

# ci-read: the policy GitHub Actions gets via the JWT/OIDC role. Narrow read scope
# limited to the secrets CI actually needs (Proxmox/MinIO/LXC-SSH creds + kv/poker/db).
#
# NO kv/admin/* GRANT (PET-702, audit H4). That prefix holds the Vault root token and the
# unseal material, and nothing here reads it: the one named path, kv/admin/db, belonged to
# the Co-latro admin database that PET-366 destroyed. This policy, `terraform` and `ansible`
# all carried the grant until PET-702. Add one named path with its own comment if a read
# ever needs it, never the prefix.
#
# NO kv/poker/* GRANT (security audit, 2026-11-07). The postgresql provider reads its server-wide admin
# credential from kv/admin/postgres since PET-691, and no Terraform in environments/homelab
# reads kv/poker/* any more. The copy at kv/poker/db is still in Vault; delete it after this
# applies. This policy and `terraform` carried the grant until then.
resource "vault_policy" "ci_read" {
  name = "ci-read"

  policy = <<-EOT
    # water-fast (LXC 243). Scoped to the single secret, NOT kv/data/services/* — CI only
    # needs this one, and the wider prefix would hand every service's credentials to the
    # apply job. Required before var.waterfast_db_ready can flip to true: the gated
    # ephemeral read in waterfast.tf runs as ci-read on apply-on-merge, and without this
    # grant that apply fails with a permission denied on a path it can see but not read.
    path "kv/data/services/water-fast" {
      capabilities = ["read"]
    }

    # plane (LXC 235). Same single-secret scoping as water-fast above: the gated
    # ephemeral read in databases.tf runs as ci-read on apply-on-merge, so without this
    # grant the apply fails with a permission denied on a path it can SEE but not read.
    # This must land BEFORE the merge that adds `plane = {}` to databases.tf.
    path "kv/data/db/plane" {
      capabilities = ["read"]
    }

    path "kv/data/iac/proxmox" {
      capabilities = ["read"]
    }

    path "kv/data/iac/minio" {
      capabilities = ["read"]
    }

    path "kv/data/iac/lxc-ssh" {
      capabilities = ["read"]
    }

    path "kv/data/iac/cloudflare" {
      capabilities = ["read"]
    }

    path "kv/data/iac/authentik" {
      capabilities = ["read"]
    }

    # The postgresql provider's server-wide admin credential (PET-691). One named path
    # under kv/admin, never the prefix (PET-702).
    path "kv/data/admin/postgres" {
      capabilities = ["read"]
    }

    path "kv/metadata/iac/*" {
      capabilities = ["list"]
    }

    path "kv/metadata/db/*" {
      capabilities = ["list"]
    }
  EOT
}

# deploy-terraform-plan: what terraform-plan.yml may read (security audit, 2026-11-07). That workflow runs
# a same-repo pull request's HCL on the homelab runner, so it gets the least that a plan needs.
# It is ci-read without kv/iac/lxc-ssh, which holds the root key of every LXC: the workflow does
# not read it, because the proxmox provider logs in over the SSH agent and the public key that
# feeds `initialization[0].user_account` is in ignore_changes (modules/proxmox-lxc), so a
# placeholder gives the same plan. Add a path here only with a comment naming the plan step that
# reads it.
#
# The name starts with `deploy-` so the gated apply (vault-config-apply.tf) may create it, and
# scripts/vault-config-guard.py pins it to this exact path set (PINNED_POLICIES): a change that
# adds a path is refused there. Keep the two lists equal.
resource "vault_policy" "terraform_plan" {
  name = "deploy-terraform-plan"

  policy = <<-EOT
    path "kv/data/iac/minio" {
      capabilities = ["read"]
    }

    path "kv/data/iac/proxmox" {
      capabilities = ["read"]
    }

    path "kv/data/iac/cloudflare" {
      capabilities = ["read"]
    }

    path "kv/data/iac/authentik" {
      capabilities = ["read"]
    }

    # The postgresql provider's admin credential, and the per-database owner passwords that
    # databases.tf reads as ephemeral resources.
    path "kv/data/admin/postgres" {
      capabilities = ["read"]
    }

    path "kv/data/db/plane" {
      capabilities = ["read"]
    }

    # databases.tf still declares waterfast until iac#651 merges.
    path "kv/data/services/water-fast" {
      capabilities = ["read"]
    }
  EOT
}

# terraform: local/CI Terraform runs read all infra + poker secrets.
resource "vault_policy" "terraform" {
  name = "terraform"

  policy = <<-EOT
    path "kv/data/iac/*" {
      capabilities = ["read"]
    }

    # The postgresql provider's server-wide admin credential (PET-691). One named path
    # under kv/admin, never the prefix (PET-702).
    path "kv/data/admin/postgres" {
      capabilities = ["read"]
    }

    path "kv/metadata/iac/*" {
      capabilities = ["list"]
    }
  EOT
}

# ansible-247: the AppRole policy that claude-ops on claude-247 logs in with (PET-674).
# Pedro asked on 2026-10-19 for 247 to run the deploy scripts the way the Mac does, from
# .secrets/ansible.{role_id,secret_id}.
#
# EXACT PATHS, NO LIST, NO APP KEYS: the PET-531 boundary the claude-ops policy below keeps.
# Each path is one that an AppRole deploy script reads and that holds no GitHub App key:
#   deploy-backup-store.sh     kv/services/backup-health
#   deploy-minio-data.sh       kv/iac/minio-data-root
#   deploy-plane.sh            kv/db/plane, kv/services/plane, kv/services/plane-claude,
#                              kv/services/plane-<member>
#   deploy-resume-builder.sh   kv/services/resume-builder
# Those scripts run on 247. These stay on the Mac, by design:
#   deploy-claude-247.sh  reads four App keys (claude-*); see the claude-ops exclusions.
#   deploy-codex-248.sh   reads kv/services/codex-review-app, the Codex reviewer's App key.
#   deploy-uptime-kuma.sh needs macOS `security`.
#   deploy-pete-bot.sh, deploy-search.sh, deploy-media-dash.sh log in with
#     an admin token, not this AppRole.
# NEVER kv/admin/*: the root token and the unseal material live there.
#
# A deploy script that moves to 247, or a Plane member added to MCP_MEMBERS in
# deploy-plane.sh, needs its path here. That is a reviewable diff, by design.
resource "vault_policy" "ansible_247" {
  name = "ansible-247"

  policy = <<-EOT
    path "kv/data/db/plane" {
      capabilities = ["read"]
    }

    path "kv/data/iac/minio-data-root" {
      capabilities = ["read"]
    }

    path "kv/data/services/backup-health" {
      capabilities = ["read"]
    }

    path "kv/data/services/plane" {
      capabilities = ["read"]
    }

    path "kv/data/services/plane-claude" {
      capabilities = ["read"]
    }

    path "kv/data/services/plane-sonia" {
      capabilities = ["read"]
    }

    path "kv/data/services/plane-tom" {
      capabilities = ["read"]
    }

    path "kv/data/services/resume-builder" {
      capabilities = ["read"]
    }

    path "kv/data/services/water-fast" {
      capabilities = ["read"]
    }
  EOT
}

# ansible: host-config runs read infra + service secrets.
resource "vault_policy" "ansible" {
  name = "ansible"

  policy = <<-EOT
    path "kv/data/iac/*" {
      capabilities = ["read"]
    }

    path "kv/data/services/*" {
      capabilities = ["read"]
    }

    # A deny beats the wildcard above. These two secrets edit the lab's Cloudflare settings,
    # and no Ansible play reads them: the keys.yml apply job and the seed scripts reach them
    # through their own roles. PET-994.
    path "kv/data/services/keys-cloudflare" {
      capabilities = ["deny"]
    }

    path "kv/data/services/failover-dns" {
      capabilities = ["deny"]
    }

    # kv/db/* — the per-database owner passwords declared in databases.tf.
    #
    # WHY ANSIBLE NEEDS THIS AT ALL. Until Plane, every database password was consumed
    # only by Terraform (ci-read) — Ansible never rendered a connection string, because
    # the apps holding one either got it from a kv/services/<app> secret or built it on
    # the box. services/configure-plane.yml is the first play to render a DATABASE_URL, so
    # scripts/deploy-plane.sh must read kv/db/plane under this policy. Without it the
    # deploy dies at "permission denied" on a path it can see but not read — the same
    # failure mode the ci-read comment warns about, one policy over.
    #
    # Scoped to the kv/db/ prefix only. It does NOT widen to poker/* or iac/*.
    path "kv/data/db/*" {
      capabilities = ["read"]
    }

    path "kv/metadata/iac/*" {
      capabilities = ["list"]
    }

    path "kv/metadata/services/*" {
      capabilities = ["list"]
    }

    path "kv/metadata/db/*" {
      capabilities = ["list"]
    }
  EOT
}

# media-ci: the policy the petedio-media-iac GitHub Actions gets via its own JWT/
# OIDC role (auth.tf, role media-ci). Scoped to exactly what media TF init/plan +
# Ansible need: the shared iac backend/provider creds (minio/proxmox/lxc-ssh) and
# the media-only service secret. NOT given poker/* or cloudflare/* — those are
# unrelated to the media stack.
resource "vault_policy" "media_ci" {
  name = "media-ci"

  policy = <<-EOT
    path "kv/data/iac/minio" {
      capabilities = ["read"]
    }

    path "kv/data/iac/proxmox" {
      capabilities = ["read"]
    }

    path "kv/data/iac/lxc-ssh" {
      capabilities = ["read"]
    }

    path "kv/data/services/media/*" {
      capabilities = ["read"]
    }

    # ⚠ EXCEPT the dashboard's own secret, which is NOT a media-stack credential.
    # kv/services/media/dashboard holds mtrace's dedicated SSH private key (PET-355), and
    # that key is root on six media containers. The glob above was written before anything
    # existed under this prefix, so seeding the dashboard there silently widened media-ci
    # from "read the media stack's secrets" to "hold root on the media stack".
    #
    # Vault resolves the MOST SPECIFIC path first — an exact match beats a glob — so this
    # deny wins over the rule above it regardless of ordering. Verified against a live
    # token carrying this policy, not assumed.
    path "kv/data/services/media/dashboard" {
      capabilities = ["deny"]
    }

    path "kv/metadata/iac/*" {
      capabilities = ["list"]
    }

    path "kv/metadata/services/media/*" {
      capabilities = ["list"]
    }
  EOT
}


# media-dash-cd: the petedio-media-control repo's CD role (PET-355) — deploy.yml compiles
# the mtrace binary and installs it plus its systemd unit on media-dash-237 on merge (the
# runner SSHes in). Least-privilege: ONLY the ansible SSH key (to reach 237) and the app's
# own service secret. Mirrors pete-bot-cd. Apply BEFORE the CD workflow lands or the
# first run 403s.
#
# ⚠ IT IS DELIBERATELY NOT GIVEN THE *arr API KEYS, and that is the whole security story
# of PET-355. The ticket budgeted for holding seven credentials centrally; the transport
# that shipped does not need them, because the curl runs ON each host — a key is read from
# that host's own config, used on its own loopback, and only the RESPONSE crosses the LAN.
# Centralising them would have been a REGRESSION bought with this ticket's own budget.
#
# ⚠ And it could never have been complete anyway: qBittorrent's WebUI is unreachable from
# off-box no matter what credential you hold. Docker SNATs host-origin traffic to the
# bridge gateway, which falls outside `WebUI\AuthSubnetWhitelistEnabled`, so the only way
# in is `docker exec` inside the netns — over SSH. A design that put the *arr keys in Vault
# would still have needed the SSH key for the download client.
#
# So the one credential held centrally is the one that genuinely exists: the SSH key, plus
# the dashboard's own API token.
# pete-bot-cd: the Discord surface's deploy (PET-375). Narrower than media-dash-cd on
# purpose — pete-bot reads only its own credentials, and nothing else.
#
# ⚠ pete-bot-cd no longer reads kv/data/services/media/dashboard. That path held mtrace's
# whole secret, api_token included, so this role could also read mtrace's SSH private key —
# root on six media hosts. pete-bot#26 drops every mtrace call, so PET-518 drops the read.
resource "vault_policy" "pete_bot_cd" {
  name = "pete-bot-cd"

  policy = <<-EOT
    path "kv/data/services/pete-bot" {
      capabilities = ["read"]
    }

    path "kv/metadata/services/pete-bot" {
      capabilities = ["list"]
    }

    # The MinIO key for the daily copy of the reports database (PET-868), scoped to the `pete-bot`
    # bucket on 245. Optional: an absent path leaves the copy off, and /health says so.
    path "kv/data/services/pete-bot-reports-backup" {
      capabilities = ["read"]
    }

    # The Synapse bot's token (CHG-0014, PET-1004): the Discord app that carries Claude's messages to
    # Pedro. The hub reads it at deploy time to post through that bot. Optional: an absent path
    # leaves the hub on Reflex's own bot. scripts/seed-synapse-bot-token.sh writes it.
    path "kv/data/services/synapse-bot" {
      capabilities = ["read"]
    }

    # lab-agent shares 237 and this play (PET-670): its ask bearer, its Vault token and its
    # read-only Proxmox token.
    path "kv/data/services/lab-agent" {
      capabilities = ["read"]
    }

    path "kv/data/services/lab-agent-pve" {
      capabilities = ["read"]
    }

    # The Plane token for lab-agent's get_plane_item tool (PET-672). Optional: an absent path
    # leaves the tool off.
    path "kv/data/services/lab-agent-plane" {
      capabilities = ["read"]
    }

    # lab-agent's petedio-search bearer, for the search_knowledge tool (PET-745). Optional: an
    # absent path leaves the tool off. A copy of one caller token, so pete-bot-cd never reads
    # kv/services/search itself.
    path "kv/data/services/lab-agent-search" {
      capabilities = ["read"]
    }

    # Hippocampus's `claude` bearer for the lab MCP journal tools (PET-1158, CHG-0005). Optional: an absent
    # path leaves the tools off. The path also holds the `tidy` bearer, which the deploy never exports: the
    # step names one key. Chosen over a copy path so no seed script (a Mac step) is needed.
    path "kv/data/services/hippocampus" {
      capabilities = ["read"]
    }

    # lab-agent's mtrace caller token and Bazarr key, for the media assistant (PET-869). Optional:
    # an absent path leaves the assistant off. A copy of one caller token, so pete-bot-cd never
    # reads kv/services/media/dashboard itself.
    path "kv/data/services/lab-agent-media" {
      capabilities = ["read"]
    }

    # media-doctor's caller bearer (PET-976), the read-only media diagnosis that lab-agent's ask_doctor calls.
    # Optional: an absent path leaves it uninstalled. The play fails a deploy that would drop an installed
    # token, so this read has to be granted before the deploy workflow asks for it.
    path "kv/data/services/lab-agent-doctor" {
      capabilities = ["read"]
    }

    # llm-gateway's bearer (PET-964), the model queue and audit that lab-agent and pete-bot call.
    # Optional: an absent path leaves it uninstalled. The play fails a deploy that would drop an
    # installed token, so this read has to be granted before the deploy workflow asks for it.
    path "kv/data/services/llm-gateway" {
      capabilities = ["read"]
    }

    # The same bearer as the key manager mints it (PET-986): keys.yml writes and rotates
    # kv/callers/internal/llm-gateway-shared, field token. deploy.yml reads this path first and keeps
    # kv/services/llm-gateway ask_token as the fallback. One exact name, read only: the guard's
    # INTERNAL_READS table allows pete-bot-cd this key and no other under kv/callers.
    path "kv/data/callers/internal/llm-gateway-shared" {
      capabilities = ["read"]
    }

    # The read-only petedio-workspace-mirror App, for lab-agent's petedio-vault fetches.
    # Deploy keys are disabled org-wide; petedio-search reads the vault the same way (PET-542).
    path "kv/data/services/claude-workspace-mirror" {
      capabilities = ["read"]
    }

    # Signs one 30-minute SSH certificate for root on 237, in place of the deploy key (ssh.tf).
    path "${vault_mount.ssh_client_signer.path}/sign/${vault_ssh_secret_backend_role.pete_bot_deploy.name}" {
      capabilities = ["update"]
    }
  EOT
}

# lab-agent-presence: what lab-agent's check_secrets tool may read (PET-667, PET-670).
# KV v2 METADATA under services/, and nothing under kv/data/. It can show that a secret
# exists, its versions and when each was written. It cannot read a value or a field name.
#
# ⚠ NO ROLE MINTS THIS. scripts/seed-lab-agent.sh creates one periodic, orphan token with
# this policy alone, and lab-agent renews it twice a day. A token that lapses fails
# lab-agent's `secrets` health check; the seed's --rotate-vault-token replaces it.
resource "vault_policy" "lab_agent_presence" {
  name = "lab-agent-presence"

  policy = <<-EOT
    path "kv/metadata/services/" {
      capabilities = ["list"]
    }

    path "kv/metadata/services/*" {
      capabilities = ["read", "list"]
    }

    # The seed mints the token with -no-default-policy, so renewal is granted here. The
    # default policy's other grants (cubbyhole, lookup, wrapping) are not needed.
    path "auth/token/renew-self" {
      capabilities = ["update"]
    }
  EOT
}

# media-updates: what pete-bot's update workflow may read (PET-395). The Ansible SSH key
# and nothing else: not MinIO, not Proxmox, not mtrace's key. media-ci carries those for
# Terraform; an update run needs none of them.
resource "vault_policy" "media_updates" {
  name = "media-updates"

  policy = <<-EOT
    path "kv/data/iac/lxc-ssh" {
      capabilities = ["read"]
    }
  EOT
}

resource "vault_policy" "media_dash_cd" {
  name = "media-dash-cd"

  policy = <<-EOT
    path "kv/data/services/media/dashboard" {
      capabilities = ["read"]
    }
  EOT
}

# search-cd: petedio-search's deploy (PET-526). The two reads scripts/deploy-search.sh makes by
# hand, the service's own tokens and the workspace-mirror GitHub App it reads the vault with
# (PET-542), and the right to sign one SSH certificate for ollama-246. It no longer reads the shared
# kv/iac/lxc-ssh key (PET-771).
resource "vault_policy" "search_cd" {
  name = "search-cd"

  policy = <<-EOT
    path "kv/data/services/search" {
      capabilities = ["read"]
    }

    path "kv/data/services/claude-workspace-mirror" {
      capabilities = ["read"]
    }

    # Recall's bearer for the gateway's embeddings door (thalamus#16).
    path "kv/data/services/search-thalamus" {
      capabilities = ["read"]
    }

    path "${vault_mount.ssh_client_signer.path}/sign/${vault_ssh_secret_backend_role.search_deploy.name}" {
      capabilities = ["update"]
    }
  EOT
}

# vault-snapshot: the policy the automated raft-snapshot timer on .223 uses (PET-109).
# Exactly two narrow reads — take a raft snapshot, and read the MinIO svcacct creds it
# uploads with. Nothing else: a leaked snapshot token can back Vault up and read the
# snapshot-upload creds, but cannot read any app/infra secret in kv/.
resource "vault_policy" "vault_snapshot" {
  name = "vault-snapshot"

  policy = <<-EOT
    # Take an integrated-storage (raft) snapshot.
    path "sys/storage/raft/snapshot" {
      capabilities = ["read"]
    }

    # Read the scoped MinIO svcacct creds used to upload the snapshot to the
    # vault-snapshots bucket (seeded out-of-band by the operator — see the runbook).
    path "kv/data/services/vault-snapshots" {
      capabilities = ["read"]
    }
  EOT
}

# plane-ci: the ONLY policy a PR-triggered run may hold. Deliberately one path.
#
# WHY IT IS THIS NARROW. plane-sync.yml runs on `pull_request_target`, whose OIDC
# subject (`...:pull_request`) is the SAME one an ordinary `pull_request` presents —
# so a PR can mint this token. PET-104 removed that subject from ci-read precisely
# because ci-read reaches Proxmox, MinIO, Cloudflare and Authentik. This policy is
# the safe counterpart: its entire blast radius is "can change a work item's state
# and post a comment".
#
# ⚠️ NEVER add a second path here, and never attach ci-read to the plane-ci role.
# The moment this policy can read anything infrastructural, PET-104's exposure is
# back and it is reachable from any fork's pull request.
resource "vault_policy" "plane_ci" {
  name = "plane-ci"

  policy = <<-EOT
    path "kv/data/services/plane" {
      capabilities = ["read"]
    }
  EOT
}

# infra-reconcile: reads the cluster and files drift as work items (PET-294).
#
# This is deliberately NOT a second path on plane-ci. The warning above is exact —
# plane-ci is mintable from a `pull_request` subject, so anything infrastructural
# added there is reachable from a fork's PR, which is precisely the PET-104 exposure.
#
# The safe counterpart is a separate policy on a MAIN-ONLY role: the reconciler runs
# from `schedule` on petedio-vault's default branch, whose subject
# (`...:ref:refs/heads/main`) no fork can present. Same split plane-reconcile relies on.
#
# Blast radius: read the Proxmox token (which is itself read-only against the cluster)
# and the Plane PAT. It cannot write to either — the reconciler files work items and
# never touches infrastructure.
resource "vault_policy" "infra_reconcile" {
  name = "infra-reconcile"

  policy = <<-EOT
    path "kv/data/iac/proxmox" {
      capabilities = ["read"]
    }
    path "kv/data/services/plane" {
      capabilities = ["read"]
    }
  EOT
}

# deploy-tracker: reads the petedio-tracker-read GitHub App identity so petedio-pm's tracker job can
# mint an installation token. That App holds read permissions only (actions, checks, pull_requests,
# statuses, metadata), so a compromised job cannot write to GitHub. MAIN-ONLY role: see
# vault_jwt_auth_backend_role.tracker_ci.
resource "vault_policy" "tracker_ci" {
  name = "deploy-tracker"

  policy = <<-EOT
    path "kv/data/services/tracker-app" {
      capabilities = ["read"]
    }
  EOT
}

# claude-247-deploy: what ansible-claude-247.yml may read to deploy 247's claude-code role
# (PET-515). Exact paths, read only: no glob and no list, because the workflow reads named
# fields from named paths and never needs to enumerate anything. The `ansible` AppRole that
# deploy-claude-247.sh uses reads kv/data/services/*; this role reads the six paths below
# and no more. The work loop's App and the Plane PAT left this policy with the loop (PET-547).
resource "vault_policy" "claude_247_deploy" {
  name = "claude-247-deploy"

  policy = <<-EOT
    # The read-only App that delivers petedio-workspace to 247 (PET-493). Optional.
    path "kv/data/services/claude-workspace-mirror" {
      capabilities = ["read"]
    }

    # The App a session on 247 pushes petedio-vault with (PET-498). Optional.
    path "kv/data/services/claude-vault-push" {
      capabilities = ["read"]
    }

    # The App a session on 247 pushes branches and opens PRs with (PET-507). Optional.
    path "kv/data/services/claude-code-push" {
      capabilities = ["read"]
    }

    # claude-ops's own GitHub App, for Pedro's Remote Control sessions (PET-531). Optional.
    path "kv/data/services/claude-ops-github" {
      capabilities = ["read"]
    }

    # 247's PVEAuditor token for the Proxmox API (PET-510). Optional.
    path "kv/data/services/claude-247-pve" {
      capabilities = ["read"]
    }

    # The Ansible SSH key the play reaches 247 with.
    path "kv/data/iac/lxc-ssh" {
      capabilities = ["read"]
    }
  EOT
}

# claude-ops: the policy behind auth.tf's claude-ops token role, minted by
# scripts/seed-claude-ops-vault-token.sh onto claude-247 for claude-ops, Pedro's Remote
# Control identity (PET-531). READ only, on 24 named secrets — no list, no
# create/update/delete, and no App keys.
# One more read sits outside that count: `kv/data/handoff/claude-ops-token`, claude-ops's own
# re-issued token (PET-1024, claude-ops-reissue.tf).
#
# Pedro's decision: exact paths, not a wildcard glob, and no `kv/metadata/*` grant either.
# Every `kv/data/<path>` below is one secret the Mac's own scripts already read
# (deploy-claude-247.sh, apply-vault-config.sh, seed-*.sh) or write there — never a GitHub
# App's private key. `vault kv get` on a named path needs no `list`, and nothing in
# `ansible/roles/claude-code` or `scripts/seed-claude-ops-*` calls `vault kv list` or reads
# `kv/metadata/*`, so claude-ops can read exactly these 24 secrets and cannot discover, list
# or enumerate any other name under `services/`, `iac/` or `db/`.
#
# The Mac's seed-* scripts write these paths from the Mac with the admin token;
# deploy-claude-247.sh reads them through its own AppRole login
# (scripts/deploy-claude-247.sh), never the admin token. Neither path goes through this
# policy — this is what claude-ops itself may read once a token minted against it lands on
# 247.
#
# Deliberately excluded by name, and not by omission — each is another App's private key,
# and the separation between the Apps is the point:
#   kv/services/claude-code-push        — the code-push App (PET-507)
#   kv/services/claude-loop             — the retired work loop's App (PET-399, PET-547)
#   kv/services/claude-vault-push       — the vault-push App (PET-498)
#   kv/services/claude-workspace-mirror — the workspace-mirror App (PET-480/493)
#   kv/services/claude-ops-github       — claude-ops's OWN App key. claude-ops reads it from
#                                          disk on 247 (~/.config/claude-ops-github/), never
#                                          from Vault, so it is not in this policy either.
#   kv/services/agent-loop              — the retired agent fleet (PET-265); no session reads it.
#
# A new secret needs a policy change to be readable here, and that is by design: adding a
# path is a reviewable diff, not a standing grant that widens itself.
#
# ⚠ NO STANDING ROOT ON 247, THE NODES OR THE CORE LXCs (PET-725). Three paths left this policy
# because each one is a route to root on 247 itself, which lets a session read the break-glass
# Vault token out of the operator's shell (PET-714):
#   kv/iac/lxc-ssh          — root on every Terraform LXC, 247, Vault 223 and runner 232
#   kv/iac/proxmox          — Terraform's PVEVMAdmin token, which includes a guest console
#   kv/iac/github-runner-pat — registers a runner that can pick up the jobs that mint
#                              claude-247-deploy, which reads lxc-ssh
# Root on hosts is break-glass: the breakglass-247 policy reads kv/data/*, so Pedro's unlocked
# shell on 247 reaches all three. Do not add any of them back here.
#
# ⚠ MEDIA ROOT STAYS STANDING, BY DESIGN. kv/services/media/dashboard below holds mtrace's SSH
# private key, root on six media LXCs, and claude-ops holds its own id_ed25519_media with the
# same reach. Those LXCs are unprivileged and reach neither 247 nor a node, so neither key
# reaches the break-glass token. A media root grant that reaches further belongs in break-glass.
#
# ⚠ NEVER kv/data/admin/*. Every other broad-scoped policy in this file (ci-read, terraform,
# ansible) read kv/data/admin/* until PET-702, and that prefix is where the Vault ROOT TOKEN and the
# unseal material are documented (vault/Systems/vault-and-secrets.md) — exactly what Pedro's
# decision for PET-531 rules out landing on 247 by any path. Granting it here would make a
# renewing token on 247 equivalent to the one credential this whole design exists to keep
# off that host. If a future need requires one specific kv/data/admin/<x> path, add that
# ONE path with its own comment — never widen this to kv/data/admin/*.
resource "vault_policy" "claude_ops" {
  name = "claude-ops"

  policy = <<-EOT
    # claude-ops's own re-issued token, written by the tapped claude-ops-reissue workflow
    # (claude-ops-reissue.tf). claude-ops-vault-renew on 247 reads it with the token it holds,
    # so a re-issue needs no SSH to 247. It grants nothing claude-ops lacks: the value is a
    # token with this same policy.
    path "kv/data/handoff/claude-ops-token" {
      capabilities = ["read"]
    }

    path "kv/data/db/plane" {
      capabilities = ["read"]
    }

    path "kv/data/iac/authentik" {
      capabilities = ["read"]
    }

    path "kv/data/iac/cloudflare" {
      capabilities = ["read"]
    }

    path "kv/data/iac/minio" {
      capabilities = ["read"]
    }

    path "kv/data/iac/minio-data-root" {
      capabilities = ["read"]
    }

    path "kv/data/iac/minio-root" {
      capabilities = ["read"]
    }

    path "kv/data/services/authentik" {
      capabilities = ["read"]
    }

    path "kv/data/services/backup-health" {
      capabilities = ["read"]
    }

    path "kv/data/services/claude-247-pve" {
      capabilities = ["read"]
    }

    path "kv/data/services/cloudflare" {
      capabilities = ["read"]
    }

    path "kv/data/services/media/dashboard" {
      capabilities = ["read"]
    }

    path "kv/data/services/media/qbittorrent" {
      capabilities = ["read"]
    }

    path "kv/data/services/minio-obsidian" {
      capabilities = ["read"]
    }

    path "kv/data/services/pete-bot" {
      capabilities = ["read"]
    }

    path "kv/data/services/plane" {
      capabilities = ["read"]
    }

    path "kv/data/services/qbittorrent" {
      capabilities = ["read"]
    }

    path "kv/data/services/registry" {
      capabilities = ["read"]
    }

    path "kv/data/services/search" {
      capabilities = ["read"]
    }

    path "kv/data/services/tailscale" {
      capabilities = ["read"]
    }

    path "kv/data/services/uptime-kuma" {
      capabilities = ["read"]
    }

    path "kv/data/services/vault-snapshots" {
      capabilities = ["read"]
    }
  EOT
}

# deploy-media-plan: what petedio-media-iac's terraform-plan-pr.yml may read. The MinIO keys for the
# state backend and the Proxmox API token, and nothing else. It has no read of kv/iac/lxc-ssh (root
# on every LXC): the plan uses a placeholder public key, because modules/proxmox-lxc ignores changes
# to initialization[0].user_account. Add a path here only with a comment naming the plan step that
# reads it.
resource "vault_policy" "deploy_media_plan" {
  name = "deploy-media-plan"

  policy = <<-EOT
    path "kv/data/iac/minio" {
      capabilities = ["read"]
    }

    path "kv/data/iac/proxmox" {
      capabilities = ["read"]
    }
  EOT
}

# llm-gateway's own login (llm-gateway#5). With LLM_ANTHROPIC_ENABLED on, the gateway on 237 reads the
# hosted Anthropic key itself, at runtime, so a Vault seal at 02:45 or a key rotation needs no redeploy.
# EXACTLY ONE PATH, read only. The key lives at kv/services/anthropic (api_key), which no other policy reads.
# Applies from the Mac with the other privileged policies: the gated apply refuses a policy of this name.
resource "vault_policy" "llm_gateway" {
  name = "llm-gateway"

  policy = <<-EOT
    path "kv/data/services/anthropic" {
      capabilities = ["read"]
    }
  EOT
}
