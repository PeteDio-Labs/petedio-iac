# SSH certificate authority (PET-771): per-role SSH access, signed by Vault.
#
# WHY. Every CD role shared one key, kv/iac/lxc-ssh, which opens root on every Terraform LXC,
# 247, Vault 223 and runner 232 (audit H6). Pedro chose Vault-signed certificates on 2026-10-27
# over FreeIPA, an authentik LDAP outpost and per-role static keys.
#
# HOW IT WORKS. A caller sends its public key to ssh-client-signer/sign/<role>. Vault returns a
# certificate that names one or more principals and expires after the role's TTL. A host trusts
# the CA through TrustedUserCAKeys and lists, per local user, which principals may log in as
# that user (roles/ssh-ca). A host verifies a certificate offline, so no host calls Vault.
#
# WHAT IT DOES NOT DO. Revocation is by short TTL, not a revocation list. Vault seals nightly, so
# nothing is signed while it is sealed: a scheduled caller fails loudly on a sealed Vault.
#
# The CA private key is generated inside Vault and never leaves it. The state holds only the
# public key.

resource "vault_mount" "ssh_client_signer" {
  path        = "ssh-client-signer"
  type        = "ssh"
  description = "SSH user certificate authority, one signing role per identity (PET-771)."

  # Bounds every role's TTL below. No role here needs more than Pedro's hour.
  max_lease_ttl_seconds = 3600

  # Vault holds the only copy of the CA private key. Destroying the mount destroys the key, and
  # every host would have to trust a new one. To retire the CA on purpose, remove both
  # lifecycle blocks in a reviewed PR first; scripts/apply-vault-config.sh --allow-destroy
  # cannot override prevent_destroy.
  lifecycle {
    prevent_destroy = true
  }
}

resource "vault_ssh_secret_backend_ca" "client_signer" {
  backend              = vault_mount.ssh_client_signer.path
  generate_signing_key = true
  key_type             = "ssh-ed25519"

  # The break-glass token applies this file, and its policy gains config/* and roles/* in the
  # same apply. Vault reads a policy on every request, so the grant counts once it is written.
  depends_on = [vault_policy.breakglass_247]

  lifecycle {
    prevent_destroy = true
  }
}

# inventory-read: the PET-770 CVE collector on 237. It logs in as the non-root user
# `inventory`, which has no sudo, and reads package and version lists. The source-address
# critical option makes a leaked certificate useless from anywhere but 237. No pty, no
# forwarding: the collector runs commands, it never opens a shell.
resource "vault_ssh_secret_backend_role" "inventory_read" {
  backend  = vault_mount.ssh_client_signer.path
  name     = "inventory-read"
  key_type = "ca"

  depends_on = [vault_policy.breakglass_247]

  allow_user_certificates = true
  allowed_users           = "inventory-read"
  default_user            = "inventory-read"
  allow_user_key_ids      = false

  allowed_extensions = ""
  default_extensions = {}

  # ⚠ NOT EMPTY, AND NOT "source-address". Vault reads an empty list as "any option", and a
  # request that names any critical option replaces the defaults below instead of adding to
  # them (calculateCriticalOptions in builtin/logical/ssh/path_issue_sign.go). So a signer
  # could drop the /32 either way. This list names one option that does not exist: a request
  # for source-address is refused, and a request for this name gives a certificate that sshd
  # refuses, because sshd rejects an unknown critical option.
  allowed_critical_options = "petedio-no-overrides"
  default_critical_options = {
    "source-address" = "192.168.50.237/32"
  }

  ttl     = "1800"
  max_ttl = "1800"

  allowed_user_key_config {
    type    = "ed25519"
    lengths = [0]
  }
}

# pedro: Pedro's own key (Termius on the phone, or the Mac), root on every host that lists the
# principal. Signed only from the break-glass token (breakglass.tf), so a root certificate
# needs Pedro's password and TOTP, the way root SSH already does since PET-725.
#
# One hour, the break-glass token's own life. source-address is the LAN, the .86 mesh and the
# tailnet's CGNAT range, not one host: the phone arrives through the pete-pi-1 subnet router,
# which rewrites its address to the router's LAN address, the Mac or 247 arrive from the LAN,
# and plex-gpu 236 sees callers from the mesh. A lifted certificate is then root only from
# inside those three networks, for at most an hour.
resource "vault_ssh_secret_backend_role" "pedro" {
  backend  = vault_mount.ssh_client_signer.path
  name     = "pedro"
  key_type = "ca"

  depends_on = [vault_policy.breakglass_247]

  allow_user_certificates = true
  allowed_users           = "pedro"
  default_user            = "pedro"
  allow_user_key_ids      = false

  allowed_extensions = "permit-pty"
  default_extensions = {
    "permit-pty" = ""
  }

  # The same sentinel as inventory-read, for the same reason: no request can drop the default.
  allowed_critical_options = "petedio-no-overrides"
  default_critical_options = {
    "source-address" = "192.168.50.0/24,192.168.86.0/24,100.64.0.0/10"
  }

  ttl     = "3600"
  max_ttl = "3600"

  allowed_user_key_config {
    type    = "ed25519"
    lengths = [0]
  }
}

# lab-runner (PET-861): the lab-action.yml job on runner 232 signs a fresh key per run and reads the
# nodes with it, so lab-verify.sh and lab-updates.sh run without a paste-in prompt. The nodes map
# this principal to root (roles/ssh-ca, group_vars for the node groups), because both scripts run
# `pct exec`. source-address pins the certificate to the two runners, 232 and 233, because both
# carry the homelab label and GitHub can give the job to either. The TTL outlives one run only. No
# pty and no forwarding: the scripts run commands and never open a shell.
resource "vault_ssh_secret_backend_role" "lab_runner" {
  backend  = vault_mount.ssh_client_signer.path
  name     = "lab-runner"
  key_type = "ca"

  depends_on = [vault_policy.breakglass_247]

  allow_user_certificates = true
  allowed_users           = "lab-runner"
  default_user            = "lab-runner"
  allow_user_key_ids      = false

  allowed_extensions = ""
  default_extensions = {}

  # The same sentinel as inventory-read, for the same reason: no request can drop the default.
  allowed_critical_options = "petedio-no-overrides"
  default_critical_options = {
    "source-address" = "192.168.50.220/32,192.168.50.232/32,192.168.50.233/32"
  }

  ttl     = "1800"
  max_ttl = "1800"

  allowed_user_key_config {
    type    = "ed25519"
    lengths = [0]
  }
}

# lab-read (PET-1258, CHG-0030): the read actions of lab-action.yml log in to the nodes as the lab-read
# account, not as root. The certificate forces /usr/local/sbin/lab-read-ssh, which runs only the
# fixed Proxmox reads in ansible/roles/lab-read, so a stolen certificate cannot run a shell or write.
# The principals file on each node forces the same command (inventory group_vars). source-address and
# the TTL match lab-runner. lab-runner stays signable by lab-action-read until every read action has
# moved here; scripts/lab-action.sh lists which ones have.
resource "vault_ssh_secret_backend_role" "lab_read" {
  backend  = vault_mount.ssh_client_signer.path
  name     = "lab-read"
  key_type = "ca"

  allow_user_certificates = true
  allowed_users           = "lab-read"
  default_user            = "lab-read"
  allow_user_key_ids      = false

  allowed_extensions = ""
  default_extensions = {}

  # The same sentinel as lab-runner: no request can drop or replace the defaults.
  allowed_critical_options = "petedio-no-overrides"
  default_critical_options = {
    "source-address" = "192.168.50.220/32,192.168.50.232/32,192.168.50.233/32"
    "force-command"  = "/usr/local/sbin/lab-read-ssh"
  }

  ttl     = "1800"
  max_ttl = "1800"

  allowed_user_key_config {
    type    = "ed25519"
    lengths = [0]
  }
}

# lab-patch (PET-1260, CHG-0030): the weekly patch window logs in to the nodes as the lab-patch account,
# not as root. The certificate forces the same /usr/local/sbin/lab-read-ssh, which runs lab-patch for
# this account: list guests, read the backup gate, and run security-patch.sh in one running guest. A
# stolen certificate cannot run a shell, stop a guest or read a secret. lab-window signs it; lab-runner
# stays in the lab-window policy until scripts/lab-action.sh switches the window to lab-patch.
resource "vault_ssh_secret_backend_role" "lab_patch" {
  backend  = vault_mount.ssh_client_signer.path
  name     = "lab-patch"
  key_type = "ca"

  allow_user_certificates = true
  allowed_users           = "lab-patch"
  default_user            = "lab-patch"
  allow_user_key_ids      = false

  allowed_extensions = ""
  default_extensions = {}

  # The same sentinel as lab-runner: no request can drop or replace the defaults.
  allowed_critical_options = "petedio-no-overrides"
  default_critical_options = {
    "source-address" = "192.168.50.220/32,192.168.50.232/32,192.168.50.233/32"
    "force-command"  = "/usr/local/sbin/lab-read-ssh"
  }

  ttl     = "1800"
  max_ttl = "1800"

  allowed_user_key_config {
    type    = "ed25519"
    lengths = [0]
  }
}

# search-deploy (PET-526): the petedio-search deploy.yml job on runner 232 or 233 signs a fresh key per
# run and connects to ollama-246 as root with it, so the deploy no longer reads the shared
# kv/iac/lxc-ssh key that opens root on every Terraform LXC (audit H6). Only ollama-246 lists this
# principal in root's principals file (host_vars/ollama-246.yml), so the certificate opens that one
# host. source-address pins it to the two runners, as lab-runner does. The TTL outlives one deploy
# only. No pty and no forwarding: the play runs commands and never opens a shell.
resource "vault_ssh_secret_backend_role" "search_deploy" {
  backend  = vault_mount.ssh_client_signer.path
  name     = "search-deploy"
  key_type = "ca"

  depends_on = [vault_policy.breakglass_247]

  allow_user_certificates = true
  allowed_users           = "search-deploy"
  default_user            = "search-deploy"
  allow_user_key_ids      = false

  allowed_extensions = ""
  default_extensions = {}

  # The same sentinel as inventory-read, for the same reason: no request can drop the default.
  allowed_critical_options = "petedio-no-overrides"
  default_critical_options = {
    "source-address" = "192.168.50.232/32,192.168.50.233/32"
  }

  ttl     = "1800"
  max_ttl = "1800"

  allowed_user_key_config {
    type    = "ed25519"
    lengths = [0]
  }
}

# deploy-pete-bot (PET-375 follow-up): the pete-bot repo's deploy.yml job on runner 232 or 233 signs a
# fresh key per run and connects to media-dash-237 as root with it, so the deploy stops reading the
# long-lived deploy_ssh_private_key from kv/services/pete-bot. Only 237 lists this principal in
# root's principals file (host_vars/media-dash-237.yml), so the certificate opens that one host.
# Same shape as search-deploy above: source-address pins it to the two runners, the TTL is 30
# minutes, and there is no pty and no forwarding.
resource "vault_ssh_secret_backend_role" "pete_bot_deploy" {
  backend  = vault_mount.ssh_client_signer.path
  name     = "deploy-pete-bot"
  key_type = "ca"

  depends_on = [vault_policy.breakglass_247]

  allow_user_certificates = true
  allowed_users           = "deploy-pete-bot"
  default_user            = "deploy-pete-bot"
  allow_user_key_ids      = false

  allowed_extensions = ""
  default_extensions = {}

  allowed_critical_options = "petedio-no-overrides"
  default_critical_options = {
    "source-address" = "192.168.50.232/32,192.168.50.233/32"
  }

  ttl     = "1800"
  max_ttl = "1800"

  allowed_user_key_config {
    type    = "ed25519"
    lengths = [0]
  }
}

# Signs one role and reads nothing else. Attach it to the login that a role's caller uses. The
# collector's AppRole on 237 lands with PET-770, bound to 237's /32 like ansible-247.
resource "vault_policy" "ssh_sign_inventory_read" {
  name = "ssh-sign-inventory-read"

  policy = <<-EOT
    path "${vault_mount.ssh_client_signer.path}/sign/${vault_ssh_secret_backend_role.inventory_read.name}" {
      capabilities = ["update"]
    }
  EOT
}

# Signs lab-runner and lab-read (PET-1258), and lists policy and role NAMES for the drift check in lab-verify.sh (PET-894).
# The lists return names only: reading a policy body or a role needs a separate grant this policy
# lacks. The lab-action-read JWT role (auth.tf) carries it.
resource "vault_policy" "lab_action_read" {
  name = "lab-action-read"

  policy = <<-EOT
    path "${vault_mount.ssh_client_signer.path}/sign/${vault_ssh_secret_backend_role.lab_runner.name}" {
      capabilities = ["update"]
    }

    path "${vault_mount.ssh_client_signer.path}/sign/${vault_ssh_secret_backend_role.lab_read.name}" {
      capabilities = ["update"]
    }

    path "sys/policies/acl" {
      capabilities = ["list"]
    }

    path "auth/jwt-github/role" {
      capabilities = ["list"]
    }

    path "auth/approle/role" {
      capabilities = ["list"]
    }
  EOT
}

output "ssh_ca_public_key" {
  description = "The CA public key roles/ssh-ca installs. Hosts read it from Vault, not from here."
  value       = vault_ssh_secret_backend_ca.client_signer.public_key
}

# lab-window policy and role: the unattended weekly guest patch (lab-window.yml).
#
# ⚠ THIS ROLE APPLIES A WRITE WITH NO TAP. lab-action-read signs the lab-runner certificate for
# `workflow_dispatch` only, and the apply behind it waits for Pedro on the lab-write environment.
# This role signs the same certificate for the `schedule` event, so a scheduled run reaches the
# nodes with root. Three limits hold it:
#   1. workflow_ref pins lab-window.yml on main and event_name pins `schedule`, so a push, a
#      dispatch, a pull request or another workflow mints nothing.
#   2. lab-window.yml runs `scripts/lab-action.sh playbook_window`, which can run only
#      base/patch-guests.yml with VMIDs from scripts/lab-window-batches.txt, and refuses any run
#      whose GITHUB_WORKFLOW_REF is another file.
#   3. A change to lab-window.yml, lab-window-batches.txt, lab-action.sh or patch-guests.yml is a
#      trust-boundary change and needs a clean high review before it merges.
# The policy also reads one KV path, for the failure message's notify token. It lists nothing.
resource "vault_policy" "lab_window" {
  name = "lab-window"

  policy = <<-EOT
    path "${vault_mount.ssh_client_signer.path}/sign/${vault_ssh_secret_backend_role.lab_runner.name}" {
      capabilities = ["update"]
    }

    path "${vault_mount.ssh_client_signer.path}/sign/${vault_ssh_secret_backend_role.lab_patch.name}" {
      capabilities = ["update"]
    }

    path "kv/data/services/secrets-register" {
      capabilities = ["read"]
    }
  EOT
}

resource "vault_jwt_auth_backend_role" "lab_window" {
  backend           = vault_jwt_auth_backend.github.path
  role_name         = "lab-window"
  role_type         = "jwt"
  user_claim        = "actor"
  claim_mappings    = local.github_run_claims
  bound_audiences   = [var.github_oidc_audience]
  bound_claims_type = "string"
  bound_claims = {
    repository   = var.github_repo
    ref          = "refs/heads/main"
    event_name   = "schedule"
    workflow_ref = "${var.github_repo}/.github/workflows/lab-window.yml@refs/heads/main"
  }
  token_policies = [vault_policy.lab_window.name]
  token_ttl      = 900
  token_max_ttl  = 900
}

# lab-window-dispatch: the same policy, for the dispatch event. GitHub starts a schedule run hours late,
# so Reflex (pete-bot on 237) dispatches lab-window.yml at the slot instead. The run still picks its
# batch from the clock, never from the dispatch: a dispatch outside a slot plans `none` and signs
# nothing. It is a second role because an update to lab-window may not widen its event_name.
resource "vault_jwt_auth_backend_role" "lab_window_dispatch" {
  backend           = vault_jwt_auth_backend.github.path
  role_name         = "lab-window-dispatch"
  role_type         = "jwt"
  user_claim        = "actor"
  claim_mappings    = local.github_run_claims
  bound_audiences   = [var.github_oidc_audience]
  bound_claims_type = "string"
  bound_claims = {
    repository   = var.github_repo
    ref          = "refs/heads/main"
    event_name   = "workflow_dispatch"
    workflow_ref = "${var.github_repo}/.github/workflows/lab-window.yml@refs/heads/main"
  }
  token_policies = [vault_policy.lab_window.name]
  token_ttl      = 900
  token_max_ttl  = 900
}

# lab-window-watch: the Tuesday watch in lab-window.yml reads run history and sends one message. It
# needs the notify token and nothing else, so it does not get the role that signs root certificates.
resource "vault_policy" "lab_window_watch" {
  name = "lab-window-watch"

  policy = <<-EOT
    path "kv/data/services/secrets-register" {
      capabilities = ["read"]
    }
  EOT
}

resource "vault_jwt_auth_backend_role" "lab_window_watch" {
  backend           = vault_jwt_auth_backend.github.path
  role_name         = "lab-window-watch"
  role_type         = "jwt"
  user_claim        = "actor"
  claim_mappings    = local.github_run_claims
  bound_audiences   = [var.github_oidc_audience]
  bound_claims_type = "string"
  bound_claims = {
    repository   = var.github_repo
    ref          = "refs/heads/main"
    event_name   = "schedule"
    workflow_ref = "${var.github_repo}/.github/workflows/lab-window.yml@refs/heads/main"
  }
  token_policies = [vault_policy.lab_window_watch.name]
  token_ttl      = 600
  token_max_ttl  = 600
}
