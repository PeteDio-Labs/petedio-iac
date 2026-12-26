#!/usr/bin/env python3
"""Refuse a vault-config plan that a person must apply by hand (PET: gated vault-config apply).

  vault-config-guard.py plan.json [--expect-digest HEX] [--digest-out FILE]
  vault-config-guard.py --static DIR

plan.json is `terraform show -json tfplan`. The guard exits 0 only when every change in the plan
is one the gated workflow may apply, and it prints what it examined: how many resource changes it
read, which it allowed, and a digest of the allowed set. The apply job re-plans and passes the plan
job's digest to --expect-digest, so what Pedro approved is what applies.

The gate is deny by default:
  * Only a create or update. Any delete or replace is refused.
  * Only the types in ALLOWED_TYPES. Any other type is refused.
  * Never a protected address, such as the apply role itself or the break-glass policy.
  * A policy name must be one the apply token can write: deploy-*, plane-ci or secrets-register.
  * A policy is parsed, not searched. parse_policy() accepts only stanzas of
    `path "<path>" { capabilities = [...] }` and full-line comments, and refuses the whole policy
    on anything else, so the text the guard reads is the text Vault reads.
  * A policy path has no wildcard and is one of: a read its table row lists (KV_READS,
    PINNED_POLICIES, CD_POLICIES, INTERNAL_READS), or the SSH signing role of the policy's own
    name. kv grants are read and list only. Everything else is refused. No rule derives a grant
    from a name alone, so a new read is a new table row, which a reviewer reads.
  * A JWT role is read attribute by attribute. An attribute the guard does not know must be unset.
    The role attaches the policy of its own name and no other. It binds the allowlisted
    repository, main only, one workflow file on main, and a token life of 900 seconds or less.
    An update may not drop a bound claim or widen its event or environment. A pull_request
    subject is for the plane-ci role alone.
  * The configuration holds only vault_* resources and the vault provider: no provisioner, no data
    source and no module, because any of them runs code while the job holds the apply token.
    --static DIR checks the same on the .tf files before Terraform runs at all.
  * An SSH role pins source-address to the two runners, a ttl of 1800 seconds or less, and no
    caller override of critical options or extensions. It signs user certificates only.
A refused change stays a Mac step (scripts/apply-vault-config.sh).

  vault-config-guard.py plan.json --protected [--expect-digest HEX] [--digest-out FILE]

--protected is the second gate, for vault-config-protected-apply.yml (PET-1028). That workflow
applies what the first gate refuses, after Pedro approves the `vault-admin` environment. Its rules
are in examine_protected(). In short: no delete and no replace; nothing that stays on the Mac (the
two apply paths' own policies and roles, break-glass, the sign-in mounts, MFA, the SSH CA); and no
change that would let a token made by this path change those things later.
"""
import hashlib
import json
import re
import sys

ALLOWED_TYPES = {"vault_policy", "vault_jwt_auth_backend_role", "vault_ssh_secret_backend_role"}
# Matched against the address with any module prefix removed, so a module cannot hide a name.
PROTECTED_ADDR = re.compile(
    r"(vault_policy|vault_jwt_auth_backend_role)\.(vault_config_\w+|breakglass\w*|claude_ops\w*|keys_\w+|cf_logs_\w+)(\[.*\])?\Z"
    r"|vault_ssh_secret_backend_role\.(lab_runner|pedro)(\[.*\])?\Z"
)
MODULE_PREFIX = re.compile(r"^(module\.[^.\[]+(\[[^\]]*\])?\.)+")
# The names the apply token may write (vault-config-apply.tf, sys/policies/acl/...). A name outside
# this set plans "ok" and then fails 403 mid-apply, after the earlier changes already landed.
POLICY_NAME_WRITABLE = re.compile(r"(plane-ci|secrets-register|pete-bot-cd|deploy-[a-z0-9-]+)\Z")
SSH_ROLE_NAME = re.compile(r"deploy-[a-z0-9-]+\Z")
PRIVILEGED_POLICIES = {
    "vault-config-apply", "vault-config-plan", "vault-config-watch", "breakglass-247", "terraform", "ansible", "ansible-247",
    "ci-read", "claude-ops", "claude-247-deploy", "lab-action-read", "lab-window", "lab-window-watch", "root",
}
ROLE_BIND_KEYS = ("repository", "sub", "workflow_ref")
# A policy this path may write can grant only these. Everything else (kv/admin, kv/iac, any other
# mount) is a path the guard cannot call safe, so it goes through scripts/apply-vault-config.sh.
KV_GRANT = re.compile(r"kv/(data|metadata)/(services|db)/([a-z0-9][a-z0-9_-]*)((?:/[a-z0-9][a-z0-9_-]*)*)\Z")
SAFE_CAPS = {"read", "list"}
# A deploy-* policy may read one internal key the key manager minted, by exact name.
# keys.yml writes kv/callers/internal/<name>; the service's deploy role reads it. The edge
# tokens (kv/callers/edge) stay a Mac step, and so does any glob on this prefix.
INTERNAL_GRANT = re.compile(r"kv/(data|metadata)/callers/internal/([a-z][a-z0-9-]{1,30})\Z")
# A policy the gated apply may create with paths outside KV_GRANT. The guard pins each one to an
# exact path set: the policy may drop a path but never add one, and grants read only. A change to
# this table is a change to this file, which a reviewer reads.
PINNED_POLICIES = {
    "deploy-terraform-plan": {
        "kv/data/iac/minio", "kv/data/iac/proxmox", "kv/data/iac/cloudflare", "kv/data/iac/authentik",
        "kv/data/admin/postgres", "kv/data/db/plane", "kv/data/services/water-fast",
    },
    "deploy-media-plan": {"kv/data/iac/minio", "kv/data/iac/proxmox"},
    # staging-249 reads the one service token Caddy sends on /api/ (PET-942), beside its App key.
    "deploy-staging-249": {"kv/data/services/staging-app", "kv/data/callers/edge/staging"},
}
# A hand-named deploy policy the gated apply may update, pinned to its exact path set. Every path
# must be in the set or be one internal key (INTERNAL_GRANT), so the policy may drop a path or
# gain a minted key but never gain another service's secret. The role that mints it stays a
# Mac step, and so does the apply token's write on the name (vault-config-apply.tf).
CD_POLICIES = {
    "pete-bot-cd": {
        "kv/data/services/pete-bot", "kv/metadata/services/pete-bot",
        "kv/data/services/pete-bot-reports-backup", "kv/data/services/lab-agent",
        "kv/data/services/lab-agent-pve", "kv/data/services/lab-agent-plane",
        "kv/data/services/lab-agent-search", "kv/data/services/lab-agent-media",
        "kv/data/services/hippocampus",
        "kv/data/services/lab-agent-doctor", "kv/data/services/llm-gateway",
        "kv/data/services/llm-gateway-coder", "kv/data/services/llm-gateway-mcp-lab",
        "kv/data/services/claude-workspace-mirror", "kv/data/services/synapse-bot",
        "ssh-client-signer/sign/deploy-pete-bot",
        "kv/data/services/trace-ingest",
    },
}
# The one internal key each policy may read. A policy not listed reads none. A new consumer is a
# line here, which a reviewer reads (PET-993 review).
INTERNAL_READS = {"pete-bot-cd": {"llm-gateway-shared"}}
# What each policy may read under kv, as the path below kv/data/ (the metadata side follows).
# This is the whole allowlist: no rule derives a read from a policy's name, because a name is
# free to choose and a secret is not. A read for a new service is a new row, which a reviewer reads.
KV_READS = {
    "plane-ci": {"services/plane"},
    "secrets-register": {"services/secrets-register"},
    "deploy-plane": {"db/plane", "services/plane", "services/plane-claude", "services/plane-tom", "services/plane-sonia"},
    "deploy-metrics": {"services/lab-watchdog", "services/hub-notify"},
    "deploy-lab-watchdog": {"services/lab-watchdog", "services/aws-watchdog", "services/hub-notify"},
    "deploy-codex-248": {"services/codex-review-app", "services/codex-plane", "services/pete-bot"},
    "deploy-backup-store": {"services/backup-health"},
    "deploy-uptime-kuma": {"services/uptime-kuma", "services/pete-bot", "services/backup-health"},
    "deploy-tracker": {"services/tracker-app"},
    "deploy-hippocampus": {"services/hippocampus"},
    "deploy-mcp-portal-sync": {"services/mcp-portal-sync"},
    "deploy-mcp-portal-sync-reflex": {"services/mcp-portal-sync"},
    "deploy-aws-plan": {"services/aws-ci/dashboard-plan", "services/aws-ci/portfolio-plan", "services/aws-ci/authentik-plan", "services/aws-ci/collector-plan", "services/aws-ci/trace-plan"},
    "deploy-offsite-watchdog": {"services/aws-watchdog", "services/aws-ci/offsite-watchdog-apply"},
    "deploy-aws-apply": {"services/aws-ci/dashboard-apply", "services/aws-ci/portfolio-apply", "services/aws-ci/authentik-apply", "services/aws-ci/collector-apply", "services/aws-ci/trace-apply"},
    "deploy-barrier": {"services/barrier", "services/barrier-grants"},
    "deploy-medulla": set(),
}
# A role attaches the policy of its own name and no other, so a role cannot collect policies.
# A role outside this table binds petedio-iac only, by repository, ref and one workflow file.
# A row names the other repositories a role may bind; such a role may bind by subject alone.
ORG = "PeteDio-Labs"
ALLOWED_REPOS = {"PeteDio-Labs/petedio-iac"}
ROLE_PINS = {
    "deploy-tracker": {"PeteDio-Labs/petedio-pm", "PeteDio-Labs/callosum"},  # both names while petedio-pm is renamed
    # Claude's home deploys from its own repository (PET-1152).
    "deploy-hippocampus": {"PeteDio-Labs/hippocampus"},
    "deploy-media-plan": {"PeteDio-Labs/petedio-media-iac"},
    # pete-bot's own workflow syncs the MCP portal after each deploy, with no cross-repository token.
    "deploy-mcp-portal-sync-reflex": {"PeteDio-Labs/reflex"},
    "deploy-medulla": {"PeteDio-Labs/medulla"},
    "deploy-barrier": {"PeteDio-Labs/reflex"},
}
# The policies that may sign the SSH role of their own name. A name alone earns no signing grant:
# an SSH role of that name may already exist and open a host.
SSH_SIGNERS_OWN = {
    "deploy-plane", "deploy-minio-data", "deploy-metrics", "deploy-lab-watchdog", "deploy-codex-248",
    "deploy-backup-store", "deploy-staging-249", "deploy-uptime-kuma", "deploy-hippocampus",
    "deploy-medulla",
    "deploy-barrier",
}
AUDIENCES = ["https://github.com/PeteDio-Labs"]
# Claims that say who mints a role. An update may not change them: re-pointing a role at another
# workflow file is a new role, and a new role is judged with no history to lean on.
FIXED_CLAIMS = ("repository", "ref", "workflow_ref")
# These roles may bind any repository in the org and a pull_request subject: plane-ci reads one
# secret, and its worst case is a wrong work-item state.
PR_ROLES = {"plane-ci"}
# Claims an update may not widen: a role that waits for an approval, or for one event, keeps doing so.
NARROWING_CLAIMS = ("environment", "event_name")
ROLE_NAME = re.compile(r"(plane-ci|secrets-register|deploy-[a-z0-9-]+)\Z")
SUB = re.compile(r"repo:PeteDio-Labs(?:@\d+)?/([a-z0-9][a-z0-9-]*)(?:@\d+)?:(ref:refs/heads/main|pull_request)\Z")
WORKFLOW_REF = re.compile(r"(PeteDio-Labs/[a-z0-9][a-z0-9-]*)/\.github/workflows/[A-Za-z0-9._-]+\.ya?ml@refs/heads/main\Z")
MAX_TTL = 900
SSH_SOURCES = "192.168.50.232/32,192.168.50.233/32"


# Vault's capability names. A word outside this set is refused, not ignored.
CAPABILITIES = {"create", "read", "update", "patch", "delete", "list", "sudo", "deny", "subscribe", "recover"}
TOKEN = re.compile(r'(?P<ws>[ \t]+)|(?P<str>"[^"\\\n]*")|(?P<word>[a-z_]+)|(?P<sym>[{}\[\]=,])')
PATH_OK = re.compile(r"[A-Za-z0-9_-]+(/[A-Za-z0-9_.-]+)*\Z")


def parse_policy(text):
    """Parse a policy in the one grammar the gated path accepts.

    Returns ([(path, [capability, ...])], "") or ([], reason). The grammar is stanzas of
    `path "<path>" { capabilities = ["<cap>", ...] }` and full-line # or // comments. Any other
    character, token or order refuses the whole policy: a nested map, a second attribute, a block
    comment, a heredoc, a trailing comment, an escape, a wildcard or a path given twice. A policy
    the guard cannot read in full is a policy it has not read.
    """
    if not isinstance(text, str):
        return [], "policy text is not known"
    for ch in text:
        if ch not in "\n\t" and not " " <= ch <= "~":
            return [], "policy has a character outside printable ASCII, tab and newline"
    toks = []
    for n, line in enumerate(text.split("\n"), 1):
        if line.lstrip(" \t").startswith(("#", "//")):
            continue
        pos = 0
        while pos < len(line):
            m = TOKEN.match(line, pos)
            if not m:
                return [], f"line {n}: the guard reads only path stanzas with one capabilities list and full-line comments"
            pos = m.end()
            if m.lastgroup != "ws":
                toks.append((m.lastgroup, m.group(m.lastgroup), n))
    out, seen, i = [], set(), 0

    def take(kind, value=None):
        nonlocal i
        if i < len(toks) and toks[i][0] == kind and (value is None or toks[i][1] == value):
            i += 1
            return toks[i - 1][1]
        return None

    while i < len(toks):
        line = toks[i][2]
        bad = [], f"line {line}: not a `path \"<path>\" {{ capabilities = [...] }}` stanza"
        if take("word", "path") is None:
            return bad
        path = take("str")
        if path is None or take("sym", "{") is None or take("word", "capabilities") is None \
                or take("sym", "=") is None or take("sym", "[") is None:
            return bad
        path, caps = path[1:-1], []
        while True:
            cap = take("str")
            if cap is None:
                break
            caps.append(cap[1:-1])
            if take("sym", ",") is None:
                break
        if take("sym", "]") is None or take("sym", "}") is None:
            return bad
        if not PATH_OK.match(path) or ".." in path:
            return [], f'policy path "{path}" has a wildcard, an escape or a form the guard does not accept'
        if path in seen:
            return [], f'policy path "{path}" appears twice'
        seen.add(path)
        if not caps or set(caps) - CAPABILITIES:
            return [], f'policy path "{path}" has no capability or a capability Vault does not define'
        out.append((path, caps))
    return out, ""


def policy_problems(text, name=None):
    name = str(name or "")
    stanzas, refused = parse_policy(text)
    if refused:
        return [refused]
    pinned, cd_set = PINNED_POLICIES.get(name), CD_POLICIES.get(name)
    p, internal = [], set()
    for path, caps in stanzas:
        capset = set(caps)
        kv, key = KV_GRANT.match(path), INTERNAL_GRANT.match(path)
        if path == f"ssh-client-signer/sign/{name}" and name in SSH_SIGNERS_OWN \
                or cd_set is not None and path in cd_set and path.startswith("ssh-client-signer/sign/"):
            if capset != {"update"}:
                p.append(f'policy path "{path}": a signing path takes update and nothing else')
            continue
        if not path.startswith("kv/"):
            p.append(f'policy path "{path}" is outside what the gated apply may grant; a policy signs only the role of its own name, and only with a row in SSH_SIGNERS_OWN')
            continue
        if capset - SAFE_CAPS:
            p.append(f'policy path "{path}": only read and list may be granted on kv')
        if key:
            internal.add(key.group(2))
            if key.group(2) not in INTERNAL_READS.get(name, set()):
                p.append(f'policy path "{path}": {name} may not read internal key {key.group(2)}; list it in INTERNAL_READS in the guard')
        elif cd_set is not None:
            if path not in cd_set:
                p.append(f'policy path "{path}" is not in {name}\'s pinned set')
        elif pinned is not None and path in pinned:
            pass
        elif kv:
            below = f"{kv.group(2)}/{kv.group(3)}{kv.group(4)}"
            if below not in KV_READS.get(name, set()):
                p.append(f'policy path "{path}": {name} has no row for {below} in KV_READS in the guard')
        else:
            p.append(f'policy path "{path}": only kv/data|metadata/(services|db)/<name> may be granted')
    if len(internal) > 1:
        p.append(f"policy reads {len(internal)} internal keys; the gated apply allows at most one")
    return p


# Every attribute of a role is either read by a rule below or must be unset. A provider release
# that adds an attribute adds it unset, so this fails closed on a field nobody has judged.
def unset(v):
    return v is None or v is False or (type(v) in (int, float) and v == 0) or v == "" or v == [] or v == {}


def seconds(v):
    """A whole number of seconds from an int or a string of digits, else None. A bool is not a number."""
    if type(v) is int:
        return v
    if isinstance(v, str) and v.isascii() and v.isdigit():
        return int(v)
    return None


JWT_READ = {"id", "backend", "role_name", "role_type", "user_claim", "token_policies", "bound_claims",
            "bound_claims_type", "bound_audiences", "token_ttl", "token_max_ttl", "token_no_default_policy",
            "token_type", "claim_mappings"}
# claim_mappings copies claims of GitHub's signed token into the Vault token's metadata, so every audit line and SSH
# sign names the run that made it (CHG-0029, PET-1261). The guard accepts exactly this map, or none. A mapping writes
# alias metadata, which a templated policy could read, so no other source claim or target key may appear.
RUN_CLAIMS = {"run_id": "run_id", "run_attempt": "run_attempt", "sha": "sha", "event_name": "event_name",
              "environment": "environment", "workflow_ref": "workflow_ref"}


def claim_mapping_problems(after, before=None):
    m = after.get("claim_mappings")
    if unset(m):
        if (before or {}).get("claim_mappings") == RUN_CLAIMS:
            return ["claim_mappings is removed; an update may not drop the run stamp from a role"]
        return []
    if m == RUN_CLAIMS:
        return []
    return [f"claim_mappings must be the run map {sorted(RUN_CLAIMS)} or unset, not {m!r}"]
# allowed_user_key_config only narrows which keys a caller may present, so any value is safe.
# port is read only to be ignored: Vault uses it for OTP and dynamic roles, and this guard requires key_type ca. The
# provider cannot be made to plan it as known, because 0 is its own zero value for "not set" (run 50678516298).
SSH_READ = {"id", "backend", "name", "key_type", "allowed_users", "default_user", "allow_user_certificates",
            "allow_user_key_ids", "default_critical_options", "allowed_critical_options", "allowed_extensions",
            "ttl", "max_ttl", "allowed_user_key_config", "algorithm_signer", "not_before_duration", "port"}
SSH_SIGNERS = (None, "", "default", "rsa-sha2-256", "rsa-sha2-512")


def unread_problems(after, read, unknown):
    p = []
    for k in sorted(set(after) | set(unknown or {})):
        if k in read:
            continue
        if has_unknown((unknown or {}).get(k)):
            p.append(f"{k} is unknown until apply, and the guard requires it unset")
        elif not unset(after.get(k)):
            p.append(f"{k} is set, and the guard does not read it; it must be unset")
    return p


def values(v):
    """Vault reads a comma-separated bound claim as a list and accepts any one entry."""
    return [x for x in str(v).split(",")]


def role_problems(after, before=None, unknown=None):
    p = unread_problems(after, JWT_READ, unknown) + claim_mapping_problems(after, before)
    name = str(after.get("role_name") or "")
    if not ROLE_NAME.match(name):
        p.append("role_name must be plane-ci, secrets-register or deploy-<name>")
    if after.get("backend") != "jwt-github" or after.get("role_type") != "jwt" or after.get("user_claim") != "actor":
        p.append("role must be a jwt role on jwt-github with user_claim actor")
    if after.get("token_type") not in (None, "", "default"):
        p.append("token_type must be default")
    pols = after.get("token_policies")
    if pols is None:
        p.append("token_policies is not known at plan time")
    pols = [str(x) for x in (pols or [])]
    if pols != [name]:
        p.append(f"role {name or '?'} must attach the policy of its own name and no other; it attaches {sorted(pols)}")
    pr_role = name in PR_ROLES
    pinned = ROLE_PINS.get(name)
    repos = pinned if pinned is not None else ALLOWED_REPOS

    def repo_ok(repo):
        return repo in repos or pr_role and re.match(ORG + r"/[a-z0-9][a-z0-9-]*\Z", repo) is not None

    if after.get("bound_claims_type", "string") != "string":
        p.append("bound_claims_type must be string (no glob matching)")
    claims = after.get("bound_claims") or {}
    was = (before or {}).get("bound_claims") or {}
    for k in sorted(set(was) - set(claims)):
        p.append(f"bound_claims.{k} is removed; an update may not drop a claim the role binds")
    for k in NARROWING_CLAIMS:
        if k in was and k in claims and set(values(claims[k])) - set(values(was[k])):
            p.append(f"bound_claims.{k} gains an entry; an update may not widen it")
    if before is not None:
        for k in FIXED_CLAIMS + (() if pr_role else ("sub",)):
            if k in claims and str(claims[k]) != str(was.get(k)):
                p.append(f"bound_claims.{k} changes; an update may not change who mints a role")
    for k, v in claims.items():
        if re.search(r"[*?]", str(v)) or not str(v).isascii() or re.search(r"\s", str(v)):
            p.append(f"bound_claims.{k} contains a wildcard, a space or a non-ASCII character")
    if after.get("bound_audiences") != AUDIENCES:
        p.append(f"bound_audiences must be exactly {AUDIENCES}")
    if "repository" not in claims and "sub" not in claims:
        p.append("role binds neither repository nor sub, so the guard cannot tell which repository mints it")
    if "repository" in claims:
        bad = [x for x in values(claims["repository"]) if not repo_ok(x)]
        if bad:
            p.append(f"bound_claims.repository has entries this role may not bind: {bad[:3]}")
    if "ref" in claims and str(claims["ref"]) != "refs/heads/main":
        p.append("bound_claims.ref must be refs/heads/main")
    if "workflow_ref" in claims:
        m = WORKFLOW_REF.match(str(claims["workflow_ref"]))
        if not m or not repo_ok(m.group(1)):
            p.append("bound_claims.workflow_ref must be one workflow file on main in a repository this role may bind")
    if "sub" in claims:
        bad = []
        for x in values(claims["sub"]):
            m = SUB.match(x)
            if not m or not repo_ok(f"{ORG}/{m.group(1)}"):
                bad.append(x)
            elif m.group(2) == "pull_request" and not pr_role:
                bad.append(x + " (a pull_request subject is for the plane-ci role alone)")
        if bad:
            p.append(f"bound_claims.sub has entries this role may not bind: {bad[:3]}")
    if "sub" not in claims or not (pr_role or pinned is not None):
        # A subject names a branch, so any workflow on it could mint the role. Only a role with a
        # row may bind by subject alone; every other role names its ref and its one workflow file.
        if "ref" not in claims:
            p.append("role binds no ref, so a branch other than main could mint it")
        if "workflow_ref" not in claims:
            p.append("role binds no workflow_ref, so any workflow on main could mint it")
    # Both must be set: with no token_max_ttl a holder renews the token up to the mount's maximum.
    for k in ("token_ttl", "token_max_ttl"):
        v = seconds(after.get(k))
        if v is None or not 0 < v <= MAX_TTL:
            p.append(f"{k} must be set to 1..{MAX_TTL} seconds")
    return p


def ssh_role_problems(after, unknown=None):
    name, users = str(after.get("name") or ""), str(after.get("allowed_users") or "")
    p = unread_problems(after, SSH_READ, unknown)
    if after.get("backend") != "ssh-client-signer":
        p.append("ssh role must be on ssh-client-signer")
    if not SSH_ROLE_NAME.match(name):
        p.append("ssh role name must match deploy-<name>")
    if users != name or users != str(after.get("default_user") or ""):
        p.append("ssh role allowed_users and default_user must both equal the role name (no list, no glob)")
    if after.get("key_type") != "ca" or not after.get("allow_user_certificates"):
        p.append("ssh role must be key_type ca with allow_user_certificates")
    if after.get("allow_user_key_ids"):
        p.append("ssh role must not allow user key ids")
    if (after.get("default_critical_options") or {}) != {"source-address": SSH_SOURCES}:
        p.append(f"ssh role default_critical_options must be exactly source-address={SSH_SOURCES}")
    if str(after.get("allowed_critical_options") or "") != "petedio-no-overrides":
        p.append("ssh role allowed_critical_options must be petedio-no-overrides (no caller override)")
    if str(after.get("allowed_extensions") or ""):
        p.append("ssh role allowed_extensions must be empty")
    if after.get("algorithm_signer") not in SSH_SIGNERS:
        p.append("ssh role algorithm_signer must be default, rsa-sha2-256 or rsa-sha2-512")
    if after.get("not_before_duration") not in (None, "", 0, "0", 30, "30"):
        p.append("ssh role not_before_duration must be unset or 30 seconds")
    for k in ("ttl", "max_ttl"):
        v = seconds(after.get(k))
        if v is None or not 0 < v <= 1800:
            p.append(f"ssh role {k} must be 1..1800 seconds")
    return p


# Attributes whose value the guard reads. If Terraform cannot know one at plan time, the guard
# cannot judge it, and a hash of an unresolved value approves nothing.
CHECKED = {
    "vault_policy": ("name", "policy"),
    "vault_jwt_auth_backend_role": ("role_name", "backend", "role_type", "user_claim", "token_type", "token_policies", "bound_claims", "bound_claims_type", "bound_audiences", "token_ttl", "token_max_ttl", "claim_mappings"),
    "vault_ssh_secret_backend_role": ("name", "backend", "allowed_users", "default_user", "key_type", "allow_user_certificates",
                                      "default_critical_options", "allowed_critical_options", "allowed_extensions",
                                      "ttl", "max_ttl"),
}


def has_unknown(v):
    """after_unknown marks a list as [false] when every element is known. Only a true counts."""
    if isinstance(v, dict):
        return any(has_unknown(x) for x in v.values())
    if isinstance(v, list):
        return any(has_unknown(x) for x in v)
    return v is True


NAME_ATTR = {"vault_policy": "name", "vault_jwt_auth_backend_role": "role_name", "vault_ssh_secret_backend_role": "name",
             "vault_approle_auth_backend_role": "role_name", "vault_token_auth_backend_role": "role_name",
             "vault_audit": "path"}


def duplicate_names(plan):
    """(type, name) pairs that more than one address holds, counting unchanged resources too.

    A Vault write is an upsert. A create at a second address under a live role's name would
    replace that role, and the rules would judge it as a new role with no claims to keep.
    """
    seen, dup = {}, set()
    for rc in plan.get("resource_changes", []):
        attr = NAME_ATTR.get(rc.get("type"))
        for side in ("before", "after"):
            name = (rc.get("change", {}).get(side) or {}).get(attr) if attr else None
            if isinstance(name, str):
                if seen.setdefault((rc["type"], name), rc["address"]) != rc["address"]:
                    dup.add((rc["type"], name))
    return dup


def examine(plan):
    allowed, refused, noop = [], [], 0
    dup = duplicate_names(plan)
    for rc in plan.get("resource_changes", []):
        acts = rc["change"]["actions"]
        if acts in (["no-op"], ["read"]):
            noop += 1
            continue
        addr, typ = rc["address"], rc["type"]
        why = []
        if acts not in (["create"], ["update"]):
            why.append(f"actions {acts}: the gated apply takes a create or an update and nothing else")
        if typ not in ALLOWED_TYPES:
            why.append(f"type {typ} is not in the allowed set")
        if PROTECTED_ADDR.match(MODULE_PREFIX.sub("", addr)):
            why.append("protected address")
        after = rc["change"].get("after") or {}
        unknown = rc["change"].get("after_unknown") or {}
        if has_unknown(rc["change"].get("after_sensitive")):
            why.append("a value is marked sensitive, so the approver would not see what changes")
        if (typ, after.get(NAME_ATTR.get(typ))) in dup:
            why.append(f"{typ} name {after.get(NAME_ATTR.get(typ))!r} is declared at more than one address; "
                       "a second write under a live name replaces it with no history")
        for attr in CHECKED.get(typ, ()):
            if has_unknown(unknown.get(attr)):
                why.append(f"{attr} is unknown until apply, so the guard cannot read it")
        if not why and typ == "vault_policy":
            if not POLICY_NAME_WRITABLE.match(str(after.get("name") or "")):
                why.append(
                    f"policy name {after.get('name')!r} is outside what the apply token may write "
                    "(deploy-*, plane-ci, secrets-register); use scripts/apply-vault-config.sh"
                )
            if not unset(after.get("namespace")) or has_unknown(unknown.get("namespace")):
                why.append("policy sets a namespace")
            if after.get("name") in PRIVILEGED_POLICIES:
                why.append(f"policy {after.get('name')} is privileged; change it with scripts/apply-vault-config.sh")
            why += policy_problems(after.get("policy"), after.get("name"))
        if not why and typ == "vault_jwt_auth_backend_role":
            why += role_problems(after, rc["change"].get("before"), unknown)
        if not why and typ == "vault_ssh_secret_backend_role":
            why += ssh_role_problems(after, unknown)
        (refused if why else allowed).append((rc, why))
    return allowed, refused, noop


# ---- The protected gate (PET-1028) -------------------------------------------------------------
# What vault-config-protected-apply.yml may write. Everything else in the root stays a Mac step.
# The gate fails closed: a type, an attribute, a policy construct or a path it does not read is a
# refusal, and a refusal is a Mac step, never a pass.
PROTECTED_TYPES = {"vault_policy", "vault_jwt_auth_backend_role", "vault_ssh_secret_backend_role",
                   "vault_approle_auth_backend_role", "vault_token_auth_backend_role", "vault_audit"}
# Addresses no workflow changes: both apply paths' own policies and roles, and break-glass.
MAC_ONLY_ADDR = re.compile(r"[a-z_]+\.(vault_config_\w+|vault_protected_\w+|breakglass\w*)(\[.*\])?\Z"
                           r"|vault_ssh_secret_backend_role\.(lab_runner|pedro)(\[.*\])?\Z")
# Vault lowercases a policy name and a role name, so `Vault-Config-Apply` is `vault-config-apply`.
# Every name is therefore lowercase here before it is compared, and a name that is not is refused.
NAME_OK = re.compile(r"[a-z0-9][a-z0-9._-]{0,62}\Z")
# `default` rides on every token, so a change to it is a change to every caller.
MAC_ONLY_NAME = re.compile(r"(root|default.*|vault-config.*|vault-protected.*|breakglass.*)\Z")
MAC_ONLY_SSH = {"lab-runner", "pedro"}
READ_CAPS = {"read", "list", "deny"}
# The one secret mount. A grant under it is what most policies are for, and the plan log prints it.
SECRET_MOUNTS = {"kv"}
# The kv v2 API's second segment. A path names one, so the guard knows which secret it reaches.
KV_SUBS = ("data", "metadata", "delete", "undelete", "destroy", "subkeys")
# kv/admin holds the root token and the unseal material (policies.tf). A path that could match
# anything under it is root, whatever the capability, and stays a Mac step.
KV_ADMIN = "admin"
# What any token may do to itself.
SELF_GRANTS = {"auth/token/renew-self": {"update"}, "auth/token/revoke-self": {"update"},
               "auth/token/lookup-self": {"read", "update"}, "sys/capabilities-self": {"update"},
               "sys/leases/renew": {"update"}}
# Reads that hand out the whole store. A read of one needs a row, like a write.
DANGER_READS = (("sys", "storage"), ("sys", "raw"), ("sys", "pprof"), ("cubbyhole",), ("identity", "oidc"))
# policy name -> {path: capabilities}. Outside kv, a grant of more than read, list or deny is a
# grant that can change who may do what in Vault or mint a credential. Each one main holds is a
# row here. A new one is a new row in the same pull request, which a reviewer reads.
PROTECTED_GRANTS = {
    "claude-ops-reissue": {"auth/token/create/claude-ops": {"update"}},
    "secrets-register": {"auth/token/lookup-accessor": {"update"}},
    "vault-snapshot": {"sys/storage/raft/snapshot": {"read"}},
    # The unattended patch window signs the lab-runner certificate on a schedule (lab-window.yml).
    # The tap on the vault-admin environment is what lets this row apply; it never applies untapped.
    # The window also signs lab-patch, whose certificate runs one forced command (PET-1260).
    "lab-window": {"ssh-client-signer/sign/lab-runner": {"update"}, "ssh-client-signer/sign/lab-patch": {"update"}},
    # The node probes sign lab-read, whose certificate runs the same forced command (PET-1258).
    "lab-action-read": {"ssh-client-signer/sign/lab-read": {"update"}},
    # petedio-search's deploy signs one certificate, for the principal that opens ollama-246 (PET-771).
    "search-cd": {"ssh-client-signer/sign/search-deploy": {"update"}},
}
# A policy a role may GAIN here although it grants more than reads, by exact name, path and
# capability. Attaching is judged strictly, so a row in PROTECTED_GRANTS alone does not let a role
# take the policy. Each row names the one role that may hold it in lab-window.tf's own comment, and
# a reviewer reads a new row.
ATTACH_GRANTS = {
    "lab-window": {"ssh-client-signer/sign/lab-runner": {"update"}, "ssh-client-signer/sign/lab-patch": {"update"}},
    # Claude's home deploy signs one certificate, for the principal that opens LXC 253 only (PET-1152).
    "deploy-hippocampus": {"ssh-client-signer/sign/deploy-hippocampus": {"update"}},
    # The log tap deploys from its own repository and signs one certificate, for the principal that opens LXC 254 (PET-1203).
    "deploy-medulla": {"ssh-client-signer/sign/deploy-medulla": {"update"}},
}
# Policies whose signing row above never travels: a later edit gets the strict reading too, reads plus
# these rows and nothing else (PET-1357).
STRICT_GRANTS = ("lab-action-read", "search-cd")
# Who may hold a policy while it uses its PROTECTED_GRANTS row, as (kind, role name). Checked against
# every role the plan shows, changed or not, so the row and the holder are judged together.
GRANT_HOLDERS = {
    "claude-ops-reissue": set(),
    "deploy-hippocampus": {("jwt", "deploy-hippocampus")},
    "deploy-medulla": {("jwt", "deploy-medulla")},
    "lab-action-read": {("jwt", "lab-action-read")},
    "lab-window": {("jwt", "lab-window"), ("jwt", "lab-window-dispatch")},
    "search-cd": {("jwt", "search-cd")},
    "secrets-register": {("jwt", "secrets-register")},
    "vault-snapshot": {("approle", "vault-snapshot")},
}
# Who may gain such a policy: these JWT roles, each by name, with its exact claims. A name alone is
# not enough, because the guard judges a policy by its name and would otherwise hand root signing to
# any role that attached it. An AppRole, a token role or a JWT role with other claims is refused.
# lab-window signs in on the schedule event. lab-window-dispatch is a second role for the dispatch
# event Reflex sends at the slot, because an update may not widen a role's event_name.
_LAB_WINDOW_CLAIMS = {
    "repository": "PeteDio-Labs/petedio-iac",
    "ref": "refs/heads/main",
    "workflow_ref": "PeteDio-Labs/petedio-iac/.github/workflows/lab-window.yml@refs/heads/main",
}
ATTACH_ROLES = {
    "lab-window": [
        ("lab-window", dict(_LAB_WINDOW_CLAIMS, event_name="schedule")),
        ("lab-window-dispatch", dict(_LAB_WINDOW_CLAIMS, event_name="workflow_dispatch")),
    ],
    "deploy-hippocampus": [
        ("deploy-hippocampus", {
            "repository": "PeteDio-Labs/hippocampus",
            "ref": "refs/heads/main",
            "workflow_ref": "PeteDio-Labs/hippocampus/.github/workflows/deploy.yml@refs/heads/main",
            "event_name": "push,workflow_dispatch",
        }),
    ],
    "deploy-medulla": [
        ("deploy-medulla", {
            "repository": "PeteDio-Labs/medulla",
            "ref": "refs/heads/main",
            "workflow_ref": "PeteDio-Labs/medulla/.github/workflows/deploy.yml@refs/heads/main",
            "event_name": "push,workflow_dispatch",
        }),
    ],
}
GITHUB_OWNERS = ("PeteDio-Labs", "petedillo")
PROTECTED_MAX_TTL = 86400
P_SEG = re.compile(r"[A-Za-z0-9_.-]+\Z")
P_LAST = re.compile(r"[A-Za-z0-9_.-]*\*?\Z")
P_KEYS_LIST = ("required_parameters",)
P_KEYS_MAP = ("allowed_parameters", "denied_parameters")
P_KEYS_STR = ("min_wrapping_ttl", "max_wrapping_ttl")


def overlaps(path, prefix):
    """True when a policy path could match something at or under the prefix (a tuple of segments).

    Vault reads `+` as any one segment and a trailing `*` as any ending.
    """
    segs = path.split("/")
    for i, want in enumerate(prefix):
        if i >= len(segs):
            return False
        seg = segs[i]
        if seg == "+":
            continue
        if "*" in seg:
            head = seg.split("*", 1)[0]
            return want.startswith(head) or head.startswith(want)
        if seg != want:
            return False
    return True


def read_policy(text, limits=None):
    """Read a protected policy. Returns ({path: set(capabilities)}, "") or ({}, reason).

    With limits (a dict), it also records each path's parameter and wrapping attributes as the
    tokens read, so the plan log can show a limit that changes.

    The same strict tokens as parse_policy(), with what a protected policy needs added: a `+`
    segment, a trailing `*`, and the parameter attributes. Everything else refuses the whole
    policy, because each of these made Vault 2.0.1 grant something a looser reader missed: the
    legacy `policy = "write"` attribute, a quoted attribute name, a leading slash, a comment after
    code, an escape in a string, a second capabilities list.
    """
    if not isinstance(text, str):
        return {}, "policy text is not known"
    import unicodedata
    toks = []
    for n, line in enumerate(text.split("\n"), 1):
        if line.lstrip(" \t").startswith(("#", "//")):
            # A comment may hold any printing character (this root's comments have arrows and
            # dashes). It may not hold a control or a line-separator character, which a parser
            # could read as the end of the comment. Vault's parser also reads `${` ... `}`
            # inside a string without regard to quotes or line ends, so a string holding `${`
            # could run on into a later comment line and end there, with real stanzas after it.
            # No string here may hold a dollar sign or a brace (below), which closes that. A
            # comment may not hold a dollar sign either, as a margin.
            if "$" in line:
                return {}, f"line {n}: a comment holds a dollar sign"
            if any(ch != "\t" and unicodedata.category(ch) in ("Cc", "Cf", "Zl", "Zp") for ch in line):
                return {}, f"line {n}: a comment holds a control or line-separator character"
            continue
        if any(ch != "\t" and not " " <= ch <= "~" for ch in line):
            return {}, f"line {n}: a character outside printable ASCII and tab"
        pos = 0
        while pos < len(line):
            m = TOKEN.match(line, pos)
            if not m:
                return {}, f"line {n}: the guard reads path stanzas and full-line comments only (no comment after code, no escape, no heredoc)"
            pos = m.end()
            if m.lastgroup == "str" and any(ch in m.group("str") for ch in "${}"):
                return {}, f"line {n}: a string holds a dollar sign or a brace (Vault reads a dollar sign and a brace as an interpolation that ignores quotes)"
            if m.lastgroup != "ws":
                toks.append((m.lastgroup, m.group(m.lastgroup), n))
    out, i = {}, 0

    def take(kind, value=None):
        nonlocal i
        if i < len(toks) and toks[i][0] == kind and (value is None or toks[i][1] == value):
            i += 1
            return toks[i - 1][1]
        return None

    def strings():
        if take("sym", "[") is None:
            return None
        got = []
        while True:
            v = take("str")
            if v is None:
                break
            got.append(v[1:-1])
            if take("sym", ",") is None:
                break
        return got if take("sym", "]") is not None else None

    while i < len(toks):
        line = toks[i][2]
        bad = {}, f"line {line}: not a `path \"<path>\" {{ capabilities = [...] }}` stanza the guard reads"
        if take("word", "path") is None:
            return bad
        path = take("str")
        if path is None or take("sym", "{") is None:
            return bad
        path, caps, spans, mark = path[1:-1], None, [], None
        while True:
            if mark is not None and toks[mark][1] != "capabilities":
                spans.append(" ".join(t[1] for t in toks[mark:i]))
            if take("sym", "}") is not None:
                break
            mark = i
            key = take("word")
            if key is None or take("sym", "=") is None:
                return bad
            if key == "capabilities":
                if caps is not None:
                    return {}, f'policy path "{path}" has two capabilities lists'
                caps = strings()
                if caps is None:
                    return bad
            elif key in P_KEYS_LIST:
                if strings() is None:
                    return bad
            elif key in P_KEYS_MAP:
                if take("sym", "{") is None:
                    return bad
                while take("sym", "}") is None:
                    if take("str") is None or take("sym", "=") is None or strings() is None:
                        return bad
            elif key in P_KEYS_STR:
                if take("str") is None:
                    return bad
            else:
                return {}, f'policy path "{path}": attribute {key!r} is not one the guard reads (the legacy `policy` attribute grants by itself)'
        segs = path.split("/")
        if not path or ".." in path or "." in segs or not all(seg == "+" or P_SEG.match(seg) for seg in segs[:-1]) \
                or not (segs[-1] == "+" or P_LAST.match(segs[-1])) or (len(segs) > 1 and not segs[0]) or path == "":
            return {}, f'policy path "{path}" has a leading slash, a wildcard that is not a `+` segment or a trailing `*`, or a character the guard does not accept'
        if path.rstrip("/") in {p.rstrip("/") for p in out}:
            return {}, f'policy path "{path}" appears twice'
        if not caps or set(caps) - CAPABILITIES:
            return {}, f'policy path "{path}" has no capability or a capability Vault does not define'
        out[path] = set(caps)
        if limits is not None and spans:
            limits[path] = "; ".join(sorted(spans))
    return out, ""


def protected_policy_problems(text, name, attach=False, role_ok=False):
    """Why a policy's text is refused. With attach, the stricter reading for a policy a role gains:
    secrets and plain reads only, with no row and no certificate signing."""
    stanzas, refused = read_policy(text)
    if refused:
        return [refused]
    p, rows = [], PROTECTED_GRANTS.get(str(name), {})
    for path, caps in sorted(stanzas.items()):
        segs = path.split("/")
        if caps == {"deny"}:
            continue
        if segs[0] == "+" or "*" in segs[0]:
            # `k*` and `+/data/admin/x` reach kv/admin without naming kv. No rule below reads a
            # mount it cannot name, so a wildcard there is refused whatever follows it.
            p.append(f'policy path "{path}" has a wildcard where the mount name goes, so it could match any mount, kv/admin included')
            continue
        if segs[0] in SECRET_MOUNTS:
            if attach and not caps <= READ_CAPS:
                p.append(f'policy path "{path}" grants {sorted(caps - READ_CAPS)} on secrets')
                continue
            if any(overlaps(path, (segs[0], sub, KV_ADMIN)) for sub in KV_SUBS):
                p.append(f'policy path "{path}" could match {segs[0]}/<api>/{KV_ADMIN}, which holds the root token and the unseal '
                         "material; that is root by another name and stays a Mac step")
            elif (len(segs) < 2 or segs[1] not in KV_SUBS) and not caps <= READ_CAPS:
                p.append(f'policy path "{path}" writes under {segs[0]}/ outside {list(KV_SUBS)} (the mount\'s own settings)')
            continue
        if attach:
            if (caps <= READ_CAPS and not any(overlaps(path, pre) for pre in DANGER_READS)) \
                    or (SELF_GRANTS.get(path) and caps <= SELF_GRANTS[path]) \
                    or (role_ok and ATTACH_GRANTS.get(str(name), {}).get(path) == caps) \
                    or (role_ok and str(name) in STRICT_GRANTS and rows.get(path) == caps):
                continue
            p.append(f'policy path "{path}" grants {sorted(caps)} outside {sorted(SECRET_MOUNTS)}')
            continue
        if rows.get(path) == caps:
            continue
        if caps <= READ_CAPS:
            if caps == {"deny"} or not any(overlaps(path, pre) for pre in DANGER_READS):
                continue
            p.append(f'policy path "{path}": a read that could hand out the store or another token\'s secrets; '
                     f'{name!r} has no such row in PROTECTED_GRANTS in the guard')
            continue
        if SELF_GRANTS.get(path) and caps <= SELF_GRANTS[path]:
            continue
        if len(segs) == 3 and segs[:2] == ["ssh-client-signer", "sign"] and SSH_ROLE_NAME.match(segs[2]) and caps == {"update"}:
            continue
        p.append(f'policy path "{path}" grants {sorted(caps - READ_CAPS)} outside {sorted(SECRET_MOUNTS)}. Such a grant can change who may do '
                 f'what in Vault or mint a credential, and {name!r} has no such row in PROTECTED_GRANTS in the guard')
    return p


def _names(v):
    return [str(x) for x in v] if isinstance(v, list) else ([] if v in (None, "") else [str(v)])


ROLE_TYPES = {"vault_jwt_auth_backend_role": ("jwt", "token_policies"),
              "vault_approle_auth_backend_role": ("approle", "token_policies"),
              "vault_token_auth_backend_role": ("token", "allowed_policies")}


def holder_problems(plan, name, text):
    """Why a policy may not use its grant row: a role outside GRANT_HOLDERS holds it in this plan."""
    stanzas, refused = read_policy(text)
    rows = set(PROTECTED_GRANTS.get(str(name), {})) | set(ATTACH_GRANTS.get(str(name), {}))
    if refused or not set(stanzas) & rows:
        return []
    others = set()
    for rc in plan.get("resource_changes", []):
        if rc.get("type") in ROLE_TYPES:
            kind, attr = ROLE_TYPES[rc["type"]]
            # Both sides: a role that drops the policy in this plan still holds it until that write lands.
            for side in ("before", "after"):
                role = rc["change"].get(side) or {}
                holder = (kind, str(role.get("role_name") or ""))
                if str(name) in _names(role.get(attr)) and holder not in GRANT_HOLDERS.get(str(name), set()):
                    others.add(holder)
    return [f"policy {name!r} uses a granted row while {kind} role {role!r} holds it, and GRANT_HOLDERS "
            "does not list that role" for kind, role in sorted(others)]


def attach_role_ok(policy, role):
    """True when `role` is one of the roles ATTACH_ROLES names for `policy`. role is (kind, name, claims)."""
    wanted = ATTACH_ROLES.get(policy)
    if not wanted or not role:
        return False
    kind, name, claims = role
    return kind == "jwt" and any(name == n and claims == c for n, c in wanted)


def attach_problems(gained, texts, role=None):
    """Why a role may not gain these policies here.

    A policy's text is judged when the policy changes. A role that attaches a policy main already
    holds would hand its grants to a new caller with no such judgement, so the same reader judges
    it again here, strictly: the policy has to be declared in this root, and it may grant secrets
    under kv (never kv/admin) and plain reads, nothing else.
    """
    p = []
    for n in sorted(set(gained)):
        if n not in texts:
            p.append(f"attached policy {n!r} is not a vault_policy in this plan, so the guard cannot read what the role would gain")
            continue
        why = protected_policy_problems(texts[n], n, attach=True, role_ok=attach_role_ok(n, role))
        if why:
            p.append(f"the role gains policy {n!r}, which grants more than secrets and reads ({why[0]}); "
                     "handing that to a caller is a Mac step")
    return p


def _fixed_ttl_problems(after, before, create, attrs):
    """A token life is set, a day or less, and an update never raises or unsets it."""
    p = []
    for attr in attrs:
        n = 0 if unset(after.get(attr)) else seconds(after.get(attr))
        was = 0 if unset((before or {}).get(attr)) else seconds((before or {}).get(attr))
        if n is None or was is None or n < 0 or n > PROTECTED_MAX_TTL:
            p.append(f"{attr} is {after.get(attr)!r}; a role changed here gives a token of a day or less")
        elif n == 0 and (create or was):
            p.append(f"{attr} is not set, so the mount's default would decide the token's life")
        elif not create and was and n > was:
            p.append(f"{attr} rises from {was} to {n}; an update may shorten a token's life and not lengthen it")
    return p


def name_problems(what, names):
    p = []
    for n in names:
        if not NAME_OK.match(n):
            p.append(f"{what} {n!r} is not a lowercase name; Vault lowercases names, so the guard reads lowercase only")
        elif MAC_ONLY_NAME.match(n):
            p.append(f"{what} {n!r} is Mac-only")
    return p


JWT_P_READ = JWT_READ
JWT_P_CLAIMS = {"repository", "ref", "workflow_ref", "sub", "event_name", "environment"}
P_REPO = re.compile(r"(%s)/[A-Za-z0-9][A-Za-z0-9._-]*\Z" % "|".join(GITHUB_OWNERS))
P_WORKFLOW = re.compile(r"(%s)/[A-Za-z0-9][A-Za-z0-9._-]*/\.github/workflows/[A-Za-z0-9._-]+\.ya?ml@refs/heads/main\Z" % "|".join(GITHUB_OWNERS))
# A sub of main only. A pull_request or environment sub lets any branch of the repository sign in.
P_SUB = re.compile(r"repo:(%s)/[A-Za-z0-9][A-Za-z0-9._-]*:ref:refs/heads/main\Z" % "|".join(GITHUB_OWNERS))
# The claims that say who signs in. An update may not move them: a role pointed at another
# repository or workflow is a new caller under an old name.
P_IDENTITY = ("repository", "ref", "workflow_ref", "sub")
APPROLE_READ = {"id", "backend", "role_name", "role_id", "token_policies", "token_ttl", "token_max_ttl", "secret_id_ttl",
                "secret_id_bound_cidrs", "token_bound_cidrs", "bind_secret_id", "secret_id_num_uses", "token_num_uses",
                "token_type", "token_no_default_policy"}
TOKEN_ROLE_READ = {"id", "backend", "role_name", "allowed_policies", "orphan", "renewable", "token_period",
                   "token_explicit_max_ttl", "token_type", "token_no_default_policy"}
AUDIT_READ = {"id", "type", "path", "options", "description"}
AUDIT_FILE = re.compile(r"/opt/vault/logs/[a-z0-9][a-z0-9._-]*\.log\Z")
# SSH role attributes the provider fills in when the code leaves them out. Vault's own default applies, so
# an unknown value is accepted only when the configuration does not set the attribute.
SSH_COMPUTED = ("algorithm_signer", "allowed_domains_template", "not_before_duration")
AUDIT_OPTIONS = {"file": {"file_path", "mode", "format", "prefix"}, "syslog": {"tag", "facility", "format", "prefix"}}


def _narrows(was, now):
    """True when a bound claim keeps only values it already had, and keeps at least one."""
    kept = set(values(now))
    return "" not in kept and kept <= set(values(was))


def _nets(v):
    import ipaddress
    out = []
    for x in _names(v):
        try:
            out.append(ipaddress.ip_network(x, strict=False))
        except ValueError:
            return None
    return out


def protected_jwt_problems(after, before, unknown, create, texts):
    p = unread_problems(after, JWT_P_READ, unknown) + claim_mapping_problems(after, before)
    for attr in JWT_P_READ - {"id"}:
        if has_unknown((unknown or {}).get(attr)):
            p.append(f"{attr} is unknown until apply, so the guard cannot read it")
    pols = _names(after.get("token_policies"))
    p += name_problems("role name", [str(after.get("role_name") or "")]) + name_problems("attached policy", pols)
    if not pols:
        p.append("the role attaches no policy")
    if after.get("backend") != "jwt-github" or after.get("role_type") != "jwt" or after.get("user_claim") != "actor":
        p.append("the role must be a jwt role on jwt-github with user_claim actor (the web sign-in role stays a Mac step)")
    if after.get("token_type") not in (None, "", "default"):
        p.append("token_type must be default")
    if after.get("bound_audiences") != AUDIENCES:
        p.append(f"bound_audiences is {after.get('bound_audiences')!r}, not {AUDIENCES}")
    if after.get("bound_claims_type") != "string":
        p.append("bound_claims_type is not string, so a claim could match by pattern")
    p += _fixed_ttl_problems(after, before, create, ("token_ttl", "token_max_ttl"))
    p += attach_problems(set(pols) - set(_names((before or {}).get("token_policies"))), texts,
                         ("jwt", str(after.get("role_name") or ""), after.get("bound_claims")))
    claims = after.get("bound_claims") if isinstance(after.get("bound_claims"), dict) else {}
    was = (before or {}).get("bound_claims") or {}
    # Every claim must match for a sign-in, so a claim the role did not bind before only narrows it,
    # and so does a list that loses a value. Anything else moves who signs in. A removed claim is
    # refused below, and the value of an added claim is judged with the rest.
    for k in P_IDENTITY:
        if not create and k in was and k in claims and was[k] != claims[k] and not _narrows(was[k], claims[k]):
            p.append(f"bound_claims.{k} changes; an update may not move who signs in. That is a Mac step")
    extra = sorted(set(claims) - JWT_P_CLAIMS)
    if extra:
        p.append(f"bound_claims has keys the guard does not read: {extra}")
    for k in sorted(set(was) - set(claims)):
        p.append(f"bound_claims.{k} is removed; an update may not drop a claim the role binds")
    for k in NARROWING_CLAIMS:
        if k in was and k in claims and not set(values(claims[k])) <= set(values(was[k])):
            p.append(f"bound_claims.{k} gains a value; an update may narrow it and not widen it")
    for v in values(claims["repository"]) if "repository" in claims else []:
        if not P_REPO.match(v):
            p.append(f"bound_claims.repository value {v!r} is not one repository of {list(GITHUB_OWNERS)}")
    by_file = "workflow_ref" in claims and claims.get("ref") == "refs/heads/main" \
        and all(P_WORKFLOW.match(v) for v in values(claims["workflow_ref"]))
    by_sub = "sub" in claims and all(P_SUB.match(v) for v in values(claims["sub"]))
    if "repository" not in claims and not by_sub:
        p.append("bound_claims names no repository")
    if not (by_file or by_sub):
        p.append("the role must bind ref refs/heads/main with a workflow file on main, or a sub of this organization; "
                 "a repository alone lets any branch and any workflow sign in")
    if "workflow_ref" in claims and not all(P_WORKFLOW.match(v) for v in values(claims["workflow_ref"])):
        p.append(f"bound_claims.workflow_ref has a value that is not a workflow file on main in {list(GITHUB_OWNERS)}")
    if "sub" in claims and not by_sub:
        p.append(f"bound_claims.sub has a value outside {list(GITHUB_OWNERS)}, or one that is not main")
    if "ref" in claims and claims["ref"] != "refs/heads/main":
        p.append("bound_claims.ref is not refs/heads/main")
    return p


def protected_approle_problems(after, before, unknown, create, texts, in_code=False):
    p = unread_problems(after, APPROLE_READ, unknown)
    for attr in APPROLE_READ - {"id", "role_id"}:
        if has_unknown((unknown or {}).get(attr)):
            p.append(f"{attr} is unknown until apply, so the guard cannot read it")
    pols = _names(after.get("token_policies"))
    p += name_problems("role name", [str(after.get("role_name") or "")]) + name_problems("attached policy", pols)
    if not pols:
        p.append("the role attaches no policy")
    if after.get("backend") != "approle":
        p.append("the role must be on the approle mount")
    if after.get("bind_secret_id") is not True:
        p.append("bind_secret_id is not true, so a role id alone would sign in")
    known_id = not has_unknown((unknown or {}).get("role_id"))
    if create and (in_code is not False or (known_id and not unset(after.get("role_id")))):
        p.append("role_id is set in code, or the guard cannot read the resource's configuration; Vault makes it")
    if not create and (not known_id or after.get("role_id") != (before or {}).get("role_id")):
        p.append("role_id changes")
    if after.get("token_type") not in (None, "", "default"):
        p.append("token_type must be default")
    p += _fixed_ttl_problems(after, before, create, ("token_ttl", "token_max_ttl"))
    p += attach_problems(set(pols) - set(_names((before or {}).get("token_policies"))), texts)
    # What bounds a secret id made later (PET-687). An update may tighten these and not loosen them.
    for attr in ("secret_id_ttl", "secret_id_num_uses", "token_num_uses"):
        n = 0 if unset(after.get(attr)) else seconds(after.get(attr))
        was = 0 if unset((before or {}).get(attr)) else seconds((before or {}).get(attr))
        if n is None or was is None or n < 0:
            p.append(f"{attr} is not a whole number")
        elif not create and was and not 0 < n <= was:
            p.append(f"{attr} goes from {was} to {n}; an update may not unset or raise what bounds a secret id")
    for attr in ("secret_id_bound_cidrs", "token_bound_cidrs"):
        now, old = _nets(after.get(attr)), _nets((before or {}).get(attr))
        if now is None:
            p.append(f"{attr} holds a value that is not a network")
        elif not now:
            p.append(f"{attr} is empty; an AppRole changed here signs in from named addresses only")
        elif any(not n.is_private or n.prefixlen < 16 for n in now):
            p.append(f"{attr} holds a public network or one wider than a /16")
        elif old and not all(any(n.version == o.version and n.subnet_of(o) for o in old) for n in now):
            p.append(f"{attr} gains an address; an update may narrow it and not widen it")
    return p


def protected_token_role_problems(after, before, unknown, create, texts):
    p = unread_problems(after, TOKEN_ROLE_READ, unknown)
    for attr in TOKEN_ROLE_READ - {"id"}:
        if has_unknown((unknown or {}).get(attr)):
            p.append(f"{attr} is unknown until apply, so the guard cannot read it")
    pols = _names(after.get("allowed_policies"))
    p += name_problems("role name", [str(after.get("role_name") or "")]) + name_problems("allowed policy", pols)
    if not pols:
        p.append("a token role with no allowed_policies lets its caller ask for any policy the caller holds")
    if not create and not set(pols) <= set(_names((before or {}).get("allowed_policies"))):
        p.append("allowed_policies gains a policy; whoever may mint from this role would get it. That is a Mac step")
    if create:
        p += attach_problems(pols, texts)
    # A token minted from the role lives no longer than these say. An update may not loosen them.
    cap, was_cap = (0 if unset(x.get("token_explicit_max_ttl")) else seconds(x.get("token_explicit_max_ttl")) for x in (after, before or {}))
    per, was_per = (0 if unset(x.get("token_period")) else seconds(x.get("token_period")) for x in (after, before or {}))
    if cap is None or per is None or was_cap is None or was_per is None:
        p.append("token_explicit_max_ttl or token_period is not a whole number of seconds")
    elif cap < 0 or per < 0:
        p.append("token_explicit_max_ttl or token_period is negative")
    elif not create and (bool(after.get("orphan")) != bool((before or {}).get("orphan"))
                         or (bool(after.get("renewable")) and (before or {}).get("renewable") is False)):
        p.append("orphan changes or renewable turns on; they decide how long a minted token can live")
    elif create and not 0 < cap <= 7776000:
        p.append("a token role made here sets token_explicit_max_ttl, 90 days or less")
    elif not create and ((was_cap and not 0 < cap <= was_cap) or per > was_per):
        p.append("token_explicit_max_ttl is removed or raised, or token_period rises; an update may not lengthen a token's life")
    if after.get("token_type") not in (None, "", "default", "default-service", "service"):
        p.append("token_type must be default or service")
    return p


def protected_audit_problems(after, unknown):
    p = unread_problems(after, AUDIT_READ, unknown)
    if has_unknown((unknown or {}).get("options")) or has_unknown((unknown or {}).get("type")) or has_unknown((unknown or {}).get("path")):
        p.append("the device's type, path or options are unknown until apply")
    typ, opts = after.get("type"), after.get("options") if isinstance(after.get("options"), dict) else {}
    if typ not in AUDIT_OPTIONS:
        p.append(f"audit device type {typ!r}: only {sorted(AUDIT_OPTIONS)} (a socket device sends the log off the host)")
        return p
    extra = sorted(set(opts) - AUDIT_OPTIONS[typ])
    if extra:
        p.append(f"audit options the guard does not read: {extra} (log_raw and hmac_accessor decide whether secrets are logged in clear)")
    if typ == "file":
        if not AUDIT_FILE.match(str(opts.get("file_path") or "")):
            p.append("file_path must be a .log file directly under /opt/vault/logs/ (a path elsewhere could overwrite a file or reach a reader)")
        if str(opts.get("mode") or "0600") not in ("0600", "600"):
            p.append("mode must be 0600; the audit log holds every request")
    if not unset(opts.get("prefix")):
        p.append("prefix is not set here; it would stop each line being JSON")
    if str(opts.get("format") or "json") != "json":
        p.append("audit format must be json")
    if not NAME_OK.match(str(after.get("path") or typ)):
        p.append("the device's path is not a lowercase name")
    return p


def sets_in_code(plan, addr, attr):
    """True when the resource's configuration sets attr, False when it does not, None when the
    plan holds no configuration for the address (the caller refuses on None)."""
    for r in ((plan.get("configuration") or {}).get("root_module") or {}).get("resources") or []:
        if r.get("address") == re.sub(r"\[.*\]\Z", "", addr):
            return attr in (r.get("expressions") or {})
    return None


DROP_READ = {"vault_jwt_auth_backend_role": JWT_P_READ, "vault_approle_auth_backend_role": APPROLE_READ,
             "vault_token_auth_backend_role": TOKEN_ROLE_READ}


def examine_protected(plan):
    """The second gate. Returns (allowed, refused, noop) as examine() does."""
    allowed, refused, noop = [], [], 0
    dup = duplicate_names(plan)
    # Every policy this root declares, changed or not, by name: what a role would gain by attaching it.
    texts = {}
    for rc in plan.get("resource_changes", []):
        if rc.get("type") == "vault_policy" and rc["change"]["actions"] != ["delete"]:
            a, u = rc["change"].get("after") or {}, rc["change"].get("after_unknown") or {}
            if isinstance(a.get("name"), str):
                texts[a["name"]] = None if has_unknown(u.get("policy")) else a.get("policy")
    for rc in plan.get("resource_changes", []):
        acts = rc["change"]["actions"]
        if acts in (["no-op"], ["read"]):
            noop += 1
            continue
        addr, typ = rc["address"], rc["type"]
        after = rc["change"].get("after") or {}
        before = rc["change"].get("before") or {}
        unknown = rc["change"].get("after_unknown") or {}
        create = acts == ["create"]
        why = []
        if acts not in (["create"], ["update"]):
            why.append(f"actions {acts}: the protected apply takes a create or an update and nothing else")
        if typ not in PROTECTED_TYPES:
            why.append(f"type {typ} stays a Mac step (sign-in mounts, MFA, the SSH CA, secret mounts, quotas)")
        if MAC_ONLY_ADDR.match(MODULE_PREFIX.sub("", addr)):
            why.append("this address stays a Mac step")
        if has_unknown(rc["change"].get("after_sensitive")):
            why.append("a value is marked sensitive, so the approver would not see what changes")
        name = after.get(NAME_ATTR.get(typ)) if typ in NAME_ATTR else after.get("role_name", after.get("name"))
        if (typ, name) in dup:
            why.append(f"{typ} name {name!r} is declared at more than one address")
        if not unset(after.get("namespace")) or has_unknown(unknown.get("namespace")):
            why.append("sets a namespace")
        key = NAME_ATTR.get(typ, "role_name" if "role_name" in after else "path" if typ == "vault_audit" else "name")
        if not create and before.get(key) != after.get(key):
            why.append("an update may not rename the resource")
        # A setting the guard does not read may be what holds a role in (bound_subject,
        # token_bound_cidrs, disallowed_policies). An update that drops one is refused.
        if not create and typ in DROP_READ:
            gone = sorted(k for k, v in before.items() if k not in DROP_READ[typ] and not unset(v) and unset(after.get(k)))
            if gone:
                why.append(f"the update drops {gone}, which the guard does not read and which may be what narrows the role")
        if not create and before.get("token_no_default_policy") is True and after.get("token_no_default_policy") is not True:
            why.append("token_no_default_policy turns off, so the role's tokens would gain the default policy")
        if why:
            pass
        elif typ == "vault_policy":
            if has_unknown(unknown.get("policy")) or has_unknown(unknown.get("name")):
                why.append("the policy or its name is unknown until apply")
            else:
                why += unread_problems(after, {"id", "name", "policy"}, unknown)
                if has_unknown(unknown.get("allow_overwrite")):
                    why.append("set `allow_overwrite = false` in the resource, then this create can apply here")
                why += name_problems("policy name", [str(name or "")])
                why += protected_policy_problems(after.get("policy"), name)
                why += holder_problems(plan, name, after.get("policy"))
                if name in ATTACH_GRANTS or name in STRICT_GRANTS:
                    # A role already holds this policy and signs with it on a schedule. A later edit
                    # gets the strict reading too: reads plus the one pinned row, nothing else.
                    why += protected_policy_problems(after.get("policy"), name, attach=True, role_ok=True)
        elif typ == "vault_jwt_auth_backend_role":
            why += protected_jwt_problems(after, before, unknown, create, texts)
        elif typ == "vault_approle_auth_backend_role":
            why += protected_approle_problems(after, before, unknown, create, texts, sets_in_code(plan, addr, "role_id"))
        elif typ == "vault_token_auth_backend_role":
            why += protected_token_role_problems(after, before, unknown, create, texts)
        elif typ == "vault_ssh_secret_backend_role":
            # The first gate's rules, unchanged: a deploy-<name> role for the two runners.
            # A value unknown until apply is one the guard and the approver never read.
            # port is the one exception: it is read to be ignored, because a ca role never uses it.
            # So is each SSH_COMPUTED attribute that the code leaves out.
            computed = {k for k in SSH_COMPUTED if sets_in_code(plan, addr, k) is False}
            judged = {k: v for k, v in unknown.items() if k not in computed}
            hidden = sorted(k for k, v in judged.items() if k not in ("id", "port") and has_unknown(v))
            if hidden:
                why.append(f"{hidden} unknown until apply, so the guard cannot read them")
            why += ssh_role_problems(after, judged)
        elif typ == "vault_audit":
            if not create:
                why.append("an audit device is added here and never changed")
            why += protected_audit_problems(after, unknown)
        (refused if why else allowed).append((rc, why))
    return allowed, refused, noop


def config_problems(plan):
    """Refuse a configuration that can run code or reach beyond Vault while the job holds a token.

    resource_changes says what the plan writes to Vault. It does not show a provisioner, which runs
    a command on the runner at apply, or a data source, which runs at plan. The guard therefore
    reads the configuration the plan was made from, and a plan without one is refused.
    """
    conf = plan.get("configuration")
    if not isinstance(conf, dict) or not isinstance(conf.get("root_module"), dict):
        return ["the plan holds no configuration, so the guard cannot tell what it runs"], 0
    p = []
    providers = conf.get("provider_config") or {}
    extra = sorted(set(providers) - {"vault"})
    if extra:
        p.append(f"configuration uses providers other than vault: {extra}")
    vault = providers.get("vault") or {}
    if vault.get("full_name") != VAULT_PROVIDER:
        p.append(f"the vault provider is {vault.get('full_name')!r}, not {VAULT_PROVIDER}")
    if vault.get("expressions"):
        p.append(f"the vault provider is configured in code ({sorted(vault['expressions'])}); it takes its address and token from the job")
    root = conf["root_module"]
    if root.get("module_calls"):
        p.append(f"configuration calls modules: {sorted(root['module_calls'])}")
    res = root.get("resources") or []
    for r in res:
        addr = r.get("address")
        if r.get("mode") != "managed":
            p.append(f"{addr}: a data source runs at plan time; this root declares none")
        if not str(r.get("type") or "").startswith("vault_"):
            p.append(f"{addr}: only vault_* resources belong in this root")
        if r.get("provider_config_key") != "vault":
            p.append(f"{addr}: uses provider {r.get('provider_config_key')!r}")
        if r.get("provisioners"):
            p.append(f"{addr}: a provisioner runs a command while the job holds the apply token")
    return p, len(res)


VAULT_PROVIDER = "registry.terraform.io/hashicorp/vault"
# The files that decide which provider binary runs, where the state lives and where the token
# goes. Each is pinned by SHA-256, so a change to one is a change to this file too. To bump the
# provider, update the lock file and its hash here in one reviewed PR.
PINNED_FILES = {
    "versions.tf": "74654a4eed17c0073d9dbf5aa240c58f093fd964fd832710f739ea5b04afecfe",
    "providers.tf": "1728c96cd2a2908735c1e0aeb72605f8a134a8f1618ad933f9a2bf5f69d87eed",
    "backend.tf": "dce65c05bac08878408a20ea3195a6d23b561f028b4c8c72d9fa5e9bc265d310",
    ".terraform.lock.hcl": "584ab35e382c18a94d8df0acf2a87b4f5e95bd21629ebb0719512a8c7fd08999",
}
OTHER_FILES = {"README.md"}
STATIC_REFUSE = (
    (re.compile(r'\bprovisioner\b'), "a provisioner"),
    (re.compile(r'\bconnection\s*\{'), "a connection block"),
    (re.compile(r'\bdata\s+"'), "a data source"),
    (re.compile(r'\bmodule\s+"'), "a module"),
    (re.compile(r'\bresource\s+"(?!vault_)'), "a resource that is not vault_*"),
    (re.compile(r'\bephemeral\s+"'), "an ephemeral resource"),
    (re.compile(r'\bterraform\s*\{'), "a terraform block outside the pinned files"),
    (re.compile(r'\bprovider\s+"'), "a provider block outside the pinned files"),
    (re.compile(r'\bbackend\s+"'), "a backend outside the pinned files"),
    (re.compile(r'\b(file|filebase64|filebase64sha\d+|filesha\d+|filemd5|templatefile|fileset|fileexists|pathexpand|abspath)\s*\('),
     "a function that reads the runner's files"),
)


def static_problems(directory):
    """Read the root's files before Terraform runs. Returns (problems, files read).

    Terraform loads a provider and runs a data source while it plans, and in the apply job that is
    while the job holds the approved token. A check on the finished plan comes too late for either,
    so this reads the directory first:

      * Every entry is a .tf file, the lock file or the README. A plugin directory, a CLI config
        file, a variables file or a JSON-syntax file is refused.
      * The files in PINNED_FILES match their hashes: they choose the provider, the backend and the
        provider's settings.
      * No other file holds a line that STATIC_REFUSE matches.

    The line check is a tripwire, not a parser. It skips full-line comments and otherwise refuses
    a keyword wherever it stands, which is the safe direction. config_problems() reads the parsed
    configuration afterwards.
    """
    import os
    p, read = [], 0
    names = sorted(os.listdir(directory))
    for fn in sorted(set(PINNED_FILES) - set(names)):
        p.append(f"{fn}: a pinned file is missing")
    for fn in names:
        path = os.path.join(directory, fn)
        if os.path.islink(path) or not os.path.isfile(path):
            p.append(f"{fn}: not a regular file; the gated root holds .tf files, the lock file and the README only")
            continue
        if fn in PINNED_FILES:
            with open(path, "rb") as fh:
                if hashlib.sha256(fh.read()).hexdigest() != PINNED_FILES[fn]:
                    p.append(f"{fn}: differs from the text the guard pins; change it and its hash in PINNED_FILES in one reviewed PR")
            read += fn.endswith(".tf")
            continue
        if fn in OTHER_FILES:
            continue
        if not fn.endswith(".tf") or fn.endswith("_override.tf") or fn == "override.tf":
            p.append(f"{fn}: the gated root holds .tf files, the lock file and the README only")
            continue
        read += 1
        with open(path, encoding="utf-8", errors="replace") as fh:
            for n, line in enumerate(fh, 1):
                if line.lstrip().startswith(("#", "//")):
                    continue
                for pat, what in STATIC_REFUSE:
                    if pat.search(line):
                        p.append(f"{fn}:{n}: {what}; it can run code or move a credential while the job holds a token")
    return p, read


def digest(allowed):
    rows = sorted(
        (rc["address"], rc["change"]["actions"], rc["change"].get("after"), rc["change"].get("after_sensitive"))
        for rc, _ in allowed
    )
    return hashlib.sha256(json.dumps(rows, sort_keys=True, default=str).encode()).hexdigest()


def _stanzas(text):
    """Path -> capabilities for the diff, from the same parser the rules use. None = unreadable."""
    if not text:
        return {}
    stanzas, refused = parse_policy(text)
    if refused:
        limits = {}
        loose, refused = read_policy(text, limits)
        return None if refused else {path: ",".join(sorted(caps)) + (f" [{limits[path]}]" if limits.get(path) else "")
                                     for path, caps in sorted(loose.items())}
    return None if refused else {path: ",".join(sorted(caps)) for path, caps in stanzas}


# The protected gate prints values, not only names: the approver reads this log before the tap,
# and a role's attributes and a device's options are not secrets (a sensitive value is refused).
SHOW_VALUES = False


def show_diff(rc):
    ch = rc["change"]
    before, after = ch.get("before") or {}, ch.get("after") or {}
    sens = ch.get("after_sensitive") or {}
    for k in sorted(set(before) | set(after)):
        if sens.get(k) or before.get(k) == after.get(k):
            continue
        if k == "bound_claims":
            b, a = before.get(k) or {}, after.get(k) or {}
            for ck in sorted(set(a) | set(b)):
                bs, as_ = set(str(b.get(ck, "")).split(",")) - {""}, set(str(a.get(ck, "")).split(",")) - {""}
                for v in sorted(as_ - bs):
                    print(f"      + bound_claims.{ck}: {v}")
                for v in sorted(bs - as_):
                    print(f"      - bound_claims.{ck}: {v}")
        elif k == "policy":
            bp, ap = _stanzas(before.get(k)), _stanzas(after.get(k)) or {}
            if bp is None:
                print("      policy: the text in Vault is outside the guard's grammar, so every stanza after the change is listed")
                bp = {}
            for path in sorted(set(ap) | set(bp)):
                if bp.get(path) != ap.get(path):
                    print(f"      policy path {path}: {bp.get(path, '-')} -> {ap.get(path, '-')}")
        elif k == "token_policies":
            print(f"      ~ {k}: {before.get(k)} -> {after.get(k)}")
        elif SHOW_VALUES:
            print(f"      ~ {k}: {json.dumps(before.get(k), sort_keys=True, default=str)} -> {json.dumps(after.get(k), sort_keys=True, default=str)}")
        else:
            print(f"      ~ {k} changed")


def main(argv):
    if not argv:
        print(__doc__)
        return 2
    if argv[0] == "--static":
        if len(argv) != 2:
            print(__doc__)
            return 2
        problems, read = static_problems(argv[1])
        for w in problems:
            print(f"  REFUSED  {w}")
        if problems or read == 0:
            print(f"guard: static check refused after reading {read} .tf files: {len(problems)} problem(s). Nothing was planned.")
            return 1
        print(f"guard: static check read {read} .tf files and {len(PINNED_FILES)} pinned files: no provisioner, data source, module, "
              "non-vault resource, file read or unpinned provider setting")
        return 0
    with open(argv[0]) as fh:
        plan = json.load(fh)
    expect = argv[argv.index("--expect-digest") + 1] if "--expect-digest" in argv else None
    out = argv[argv.index("--digest-out") + 1] if "--digest-out" in argv else None
    protected = "--protected" in argv
    global SHOW_VALUES
    SHOW_VALUES = protected
    allowed, refused, noop = (examine_protected if protected else examine)(plan)
    total = len(plan.get("resource_changes", []))
    conf_bad, conf_read = config_problems(plan)
    print(f"guard: examined {total} resource changes: {len(allowed)} to apply, {len(refused)} refused, {noop} unchanged")
    print(f"guard: examined {conf_read} configured resources: {len(conf_bad)} problem(s)")
    for w in conf_bad:
        print(f"  REFUSED  configuration: {w}")
    for rc, _ in allowed:
        print(f"  ok  {rc['address']} {rc['change']['actions']}")
        show_diff(rc)
    for rc, why in refused:
        print(f"  REFUSED  {rc['address']} {rc['change']['actions']}")
        for w in why:
            print(f"      {w}")
    d = digest(allowed)
    print(f"plan-digest: {d}")
    if out:
        open(out, "w").write(d)
    if refused or conf_bad:
        print("guard: refused. These changes need scripts/apply-vault-config.sh on a trusted machine."
              + ("" if protected else " A change this gate refuses by type or name may pass vault-config-protected-apply.yml."))
        return 1
    if expect and expect != d:
        print(f"guard: the plan changed since it was approved (expected {expect}, got {d}). Nothing applied.")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
