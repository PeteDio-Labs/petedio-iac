# Audit device (PET-109). Vault is the platform root of trust (CI creds, DB passwords,
# Cloudflare tokens, SSH keys) but recorded nothing about who read/wrote which secret.
# A file audit device writes a hashed JSON line per request to the 223 host; rotation is
# handled by logrotate (vault/configure-vault.yml) with SIGHUP so Vault reopens the file.
#
# ⚠️ TWO ORDERING/SAFETY RULES — see docs/runbooks/vault-resilience.md:
#   1. The file_path dir (/opt/vault/logs) must EXIST and be writable by the `vault` user
#      BEFORE this resource is applied — run vault/configure-vault.yml first, or the enable fails.
#   2. Once any audit device is enabled, Vault is FAIL-CLOSED: if it cannot write to a
#      configured device it stops serving requests. Keep the disk healthy; rotation must
#      reopen (SIGHUP), never leave the path unwritable.
#
# log_raw defaults false, so secret values are HMAC-hashed in the log, not plaintext.
resource "vault_audit" "file" {
  type = "file"

  options = {
    file_path = "/opt/vault/logs/vault_audit.log"
  }
}

# A second device, to syslog (the vault-audit-watch role). journald attributes the lines to
# vault.service, and the journal shipper on 223 already sends that unit to Loki in full. So
# each audit line leaves the Vault host within seconds, and a timer on the metrics host reads
# them for privileged writes nobody tapped. Nothing on 223 changes: no file mode, no reader.
#
# Vault serves a request when at least one audit device records it. The file device above stays
# the record of last resort, and a refused syslog write alone does not stop Vault. Two limits
# follow. This copy is best effort: journald drops lines above its rate limit, so a flood can
# lose lines here that the file still holds. And a syslog socket that blocks, as opposed to
# one that refuses, can stall a request, as a full disk under the file device can.
#
# The lines carry what the file device carries: values are HMAC-hashed, never plaintext.
resource "vault_audit" "syslog" {
  type = "syslog"
  path = "syslog"

  options = {
    tag      = "vault-audit"
    facility = "AUTH"
  }
}
