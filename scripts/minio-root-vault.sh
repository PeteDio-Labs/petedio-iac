# shellcheck shell=bash
# minio-root-vault.sh — sourced, not run. Reads the .221 MinIO root credential from Vault (PET-918).
# Sets MROOT_U and MROOT_P from kv/iac/minio-root when they are empty. It prints nothing.
# A failed read leaves them empty, so the caller's own prompt or error still applies.
minio_root_from_vault() {
  [ -n "${MROOT_U:-}" ] || MROOT_U="$(vault kv get -field=root_user kv/iac/minio-root 2>/dev/null || true)"
  [ -n "${MROOT_P:-}" ] || MROOT_P="$(vault kv get -field=root_password kv/iac/minio-root 2>/dev/null || true)"
}
