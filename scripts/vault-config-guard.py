#!/usr/bin/env python3
"""Refuse a vault-config plan that a person must apply by hand (PET: gated vault-config apply).

  vault-config-guard.py plan.json [--expect-digest HEX] [--digest-out FILE]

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
  * A policy path has no wildcard and is one of: the policy's own service secret, a read its table
    row lists (SERVICE_READS, PINNED_POLICIES, CD_POLICIES, INTERNAL_READS), or the SSH signing
    role of the policy's own name. kv grants are read and list only. Everything else is refused.
  * A JWT role is read attribute by attribute. An attribute the guard does not know must be unset.
    The role binds the allowlisted repository, main only, a workflow file on main, and a token_ttl
    of 900 seconds or less. A pull_request subject is for a role whose only policy is plane-ci.
  * An SSH role pins source-address to the two runners, a ttl of 1800 seconds or less, and no
    caller override of critical options or extensions. It signs user certificates only.
A refused change stays a Mac step (scripts/apply-vault-config.sh).
"""
import hashlib
import json
import re
import sys

ALLOWED_TYPES = {"vault_policy", "vault_jwt_auth_backend_role", "vault_ssh_secret_backend_role"}
PROTECTED_ADDR = re.compile(
    r"^(vault_policy|vault_jwt_auth_backend_role)\.(vault_config_\w+|breakglass\w*|claude_ops\w*|keys_\w+|cf_logs_\w+)(\[.*\])?$"
    r"|^vault_ssh_secret_backend_role\.(lab_runner|pedro)(\[.*\])?$"
)
# A JWT role may attach only these policies, or the policies it already had. The set is an
# allowlist: a policy added to vault-config later is not attachable until a reviewed PR lists it.
ROLE_POLICY_ALLOW = re.compile(r"(plane-ci|secrets-register|deploy-[a-z0-9-]+)\Z")
# The names the apply token may write (vault-config-apply.tf, sys/policies/acl/...). A name outside
# this set plans "ok" and then fails 403 mid-apply, after the earlier changes already landed.
POLICY_NAME_WRITABLE = re.compile(r"(plane-ci|secrets-register|pete-bot-cd|deploy-[a-z0-9-]+)\Z")
SSH_ROLE_NAME = re.compile(r"deploy-[a-z0-9-]+\Z")
PRIVILEGED_POLICIES = {
    "vault-config-apply", "vault-config-plan", "vault-config-watch", "breakglass-247", "terraform", "ansible", "ansible-247",
    "ci-read", "claude-ops", "claude-247-deploy", "lab-action-read", "root",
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
        "kv/data/services/lab-agent-doctor", "kv/data/services/llm-gateway",
        "kv/data/services/claude-workspace-mirror", "ssh-client-signer/sign/deploy-pete-bot",
    },
}
# The one internal key each policy may read. A policy not listed reads none. A new consumer is a
# line here, which a reviewer reads (PET-993 review).
INTERNAL_READS = {"pete-bot-cd": {"llm-gateway-shared"}}
# A policy reads its own service secret by name: deploy-<n>, or <n>, reads kv/.../services/<n>
# and kv/.../db/<n>. Any other service's secret needs a row here, which a reviewer reads. The
# value is the path below services/, so a child path is listed in full.
SERVICE_READS = {
    "plane-ci": {"plane"},
    "deploy-plane": {"plane-claude", "plane-tom", "plane-sonia"},
    "deploy-metrics": {"lab-watchdog"},
    "deploy-lab-watchdog": {"aws-watchdog"},
    "deploy-codex-248": {"codex-review-app", "codex-plane", "pete-bot"},
    "deploy-backup-store": {"backup-health"},
    "deploy-uptime-kuma": {"pete-bot", "backup-health"},
    "deploy-tracker": {"tracker-app"},
    "deploy-aws-plan": {"aws-ci/dashboard-plan", "aws-ci/portfolio-plan", "aws-ci/authentik-plan"},
    "deploy-aws-apply": {"aws-ci/dashboard-apply", "aws-ci/portfolio-apply", "aws-ci/authentik-apply"},
}
# Service secrets that open more than their own service. The own-name rule never grants them,
# so no policy name can claim one. Only a SERVICE_READS row does.
HIGH_VALUE_SERVICES = {"failover-dns", "keys-cloudflare", "aws-watchdog", "cloudflare-logs", "aws-ci"}
# A role outside this table binds petedio-iac only. A row pins both the repositories a role may
# bind and the policies it may attach, so a role for another repository cannot gain a policy.
ORG = "PeteDio-Labs"
ALLOWED_REPOS = {"PeteDio-Labs/petedio-iac"}
ROLE_PINS = {
    "deploy-tracker": {"repos": {"PeteDio-Labs/petedio-pm"}, "policies": {"deploy-tracker"}},
    "deploy-media-plan": {"repos": {"PeteDio-Labs/petedio-media-iac"}, "policies": {"deploy-media-plan"}},
}
# A role whose only policy is one of these may bind any repository in the org and a pull_request
# subject: plane-ci reads one secret, and its worst case is a wrong work-item state.
PR_POLICIES = {"plane-ci"}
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


def own_service(name):
    """The service a policy is named for: deploy-plane and plane both own `plane`."""
    return name[len("deploy-"):] if name.startswith("deploy-") else name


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
        if path == f"ssh-client-signer/sign/{name}" and SSH_ROLE_NAME.match(name) \
                or cd_set is not None and path in cd_set and path.startswith("ssh-client-signer/sign/"):
            if capset != {"update"}:
                p.append(f'policy path "{path}": a signing path takes update and nothing else')
            continue
        if not path.startswith("kv/"):
            p.append(f'policy path "{path}" is outside what the gated apply may grant; a policy signs only the role of its own name')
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
            service, below = kv.group(3), kv.group(3) + kv.group(4)
            own = service == own_service(name) and service not in HIGH_VALUE_SERVICES
            listed = kv.group(2) == "services" and below in SERVICE_READS.get(name, set())
            if not own and not listed:
                p.append(f'policy path "{path}": {name} reads only its own service secret; list any other in SERVICE_READS in the guard')
        else:
            p.append(f'policy path "{path}": only kv/data|metadata/(services|db)/<name> may be granted')
    if len(internal) > 1:
        p.append(f"policy reads {len(internal)} internal keys; the gated apply allows at most one")
    return p


# Every attribute of a role is either read by a rule below or must be unset. A provider release
# that adds an attribute adds it unset, so this fails closed on a field nobody has judged.
def unset(v):
    return v is None or v is False or v == 0 or v == "" or v == [] or v == {} or v == "0"


JWT_READ = {"id", "backend", "role_name", "role_type", "user_claim", "token_policies", "bound_claims",
            "bound_claims_type", "bound_audiences", "token_ttl", "token_max_ttl", "token_no_default_policy",
            "token_type"}
SSH_READ = {"id", "backend", "name", "key_type", "allowed_users", "default_user", "allow_user_certificates",
            "allow_user_key_ids", "default_critical_options", "allowed_critical_options", "allowed_extensions",
            "ttl", "max_ttl", "allowed_user_key_config", "algorithm_signer", "key_id_format", "not_before_duration"}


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
    p = unread_problems(after, JWT_READ, unknown)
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
    had = set((before or {}).get("token_policies") or [])
    bad = sorted(x for x in pols if x not in had and not ROLE_POLICY_ALLOW.match(x))
    bad += sorted(set(pols) & PRIVILEGED_POLICIES - had)
    if bad:
        p.append(f"role attaches policies outside the allowlist: {sorted(set(bad))}")
    pin = ROLE_PINS.get(name)
    if pin is not None and set(pols) - pin["policies"]:
        p.append(f"role {name} may attach only {sorted(pin['policies'])}")
    pr_role = bool(pols) and set(pols) <= PR_POLICIES
    repos = pin["repos"] if pin is not None else ALLOWED_REPOS

    def repo_ok(repo):
        return repo in repos or pr_role and re.match(ORG + r"/[a-z0-9][a-z0-9-]*\Z", repo) is not None

    if after.get("bound_claims_type", "string") != "string":
        p.append("bound_claims_type must be string (no glob matching)")
    claims = after.get("bound_claims") or {}
    for k, v in claims.items():
        if re.search(r"[*?]", str(v)) or not str(v).isascii() or re.search(r"\s", str(v)):
            p.append(f"bound_claims.{k} contains a wildcard, a space or a non-ASCII character")
    if not after.get("bound_audiences"):
        p.append("role has no bound_audiences")
    if "repository" not in claims and "sub" not in claims:
        p.append("role binds neither repository nor sub, so the guard cannot tell which repository mints it")
    if "repository" in claims:
        bad = [x for x in values(claims["repository"]) if not repo_ok(x)]
        if bad:
            p.append(f"bound_claims.repository has entries this role may not bind: {bad[:3]}")
    if "ref" in claims and str(claims["ref"]) != "refs/heads/main":
        p.append("bound_claims.ref must be refs/heads/main")
    if "workflow_ref" in claims:
        for x in values(claims["workflow_ref"]):
            m = WORKFLOW_REF.match(x)
            if not m or not repo_ok(m.group(1)):
                p.append(f"bound_claims.workflow_ref entry {x!r} is not a workflow file on main in a repository this role may bind")
    if "sub" in claims:
        bad = []
        for x in values(claims["sub"]):
            m = SUB.match(x)
            if not m or not repo_ok(f"{ORG}/{m.group(1)}"):
                bad.append(x)
            elif m.group(2) == "pull_request" and not pr_role:
                bad.append(x + " (a pull_request subject is for a role whose only policy is plane-ci)")
        if bad:
            p.append(f"bound_claims.sub has entries this role may not bind: {bad[:3]}")
    else:
        if "ref" not in claims:
            p.append("role binds no ref or sub, so a branch other than main could mint it")
        if "workflow_ref" not in claims:
            p.append("role binds no workflow_ref, so any workflow on main could mint it")
    for k in ("token_ttl", "token_max_ttl"):
        v = after.get(k)
        if k == "token_ttl" and not v:
            p.append("token_ttl must be set (the Vault default is 32 days)")
        try:
            if v and int(v) > MAX_TTL:
                p.append(f"{k} {v} exceeds {MAX_TTL} seconds")
        except (TypeError, ValueError):
            p.append(f"{k} is not a number of seconds")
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
    for k in ("ttl", "max_ttl"):
        try:
            ok = 0 < int(str(after.get(k) or "0")) <= 1800
        except ValueError:
            ok = False
        if not ok:
            p.append(f"ssh role {k} must be 1..1800 seconds")
    return p


# Attributes whose value the guard reads. If Terraform cannot know one at plan time, the guard
# cannot judge it, and a hash of an unresolved value approves nothing.
CHECKED = {
    "vault_policy": ("name", "policy"),
    "vault_jwt_auth_backend_role": ("role_name", "backend", "role_type", "user_claim", "token_type", "token_policies", "bound_claims", "bound_claims_type", "bound_audiences", "token_ttl", "token_max_ttl"),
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


def examine(plan):
    allowed, refused, noop = [], [], 0
    for rc in plan.get("resource_changes", []):
        acts = rc["change"]["actions"]
        if acts in (["no-op"], ["read"]):
            noop += 1
            continue
        addr, typ = rc["address"], rc["type"]
        why = []
        if "delete" in acts:
            why.append(f"actions {acts} remove or replace a live resource")
        if typ not in ALLOWED_TYPES:
            why.append(f"type {typ} is not in the allowed set")
        if PROTECTED_ADDR.match(addr):
            why.append("protected address")
        after = rc["change"].get("after") or {}
        unknown = rc["change"].get("after_unknown") or {}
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
    return None if refused else {path: ",".join(sorted(caps)) for path, caps in stanzas}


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
        else:
            print(f"      ~ {k} changed")


def main(argv):
    if not argv:
        print(__doc__)
        return 2
    with open(argv[0]) as fh:
        plan = json.load(fh)
    expect = argv[argv.index("--expect-digest") + 1] if "--expect-digest" in argv else None
    out = argv[argv.index("--digest-out") + 1] if "--digest-out" in argv else None
    allowed, refused, noop = examine(plan)
    total = len(plan.get("resource_changes", []))
    print(f"guard: examined {total} resource changes: {len(allowed)} to apply, {len(refused)} refused, {noop} unchanged")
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
    if refused:
        print("guard: refused. These changes need scripts/apply-vault-config.sh on a trusted machine.")
        return 1
    if expect and expect != d:
        print(f"guard: the plan changed since it was approved (expected {expect}, got {d}). Nothing applied.")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
