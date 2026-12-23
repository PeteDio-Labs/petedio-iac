#!/usr/bin/env bun
// seed-portfolio-aws-vault.ts — give Vault the root key for the portfolio deploy's AWS engine (PET-823).
//
// WHAT IT DOES. Vault's aws-portfolio mount mints 15-minute federation tokens for the portfolio deploy. The mount
// needs one long-lived key to call STS. This script makes that key for the IAM user petedio-portfolio-deploy,
// writes it to aws-portfolio/config/root through stdin, and proves the engine can mint credentials. Terraform never
// sees the key, so it stays out of state. With --rotate-root, Vault replaces the key with one only it knows.
//
// ORDER. 1) Pedro applies vault-config with scripts/apply-vault-config.sh (the mount, role and JWT role exist).
// 2) Pedro runs this script. 3) The pdlabs-portfolio deploy.yml moves to the Vault login. 4) Pedro deletes the
// GitHub-stored key and runs this script with --rotate-root. An IAM user holds two keys at most, and rotate-root needs
// a free slot, so step 4 refuses while the GitHub key still exists.
//
// SAFE TO RE-RUN. With a root key already in Vault, the script keeps it and exits 0. It prints lengths and ids,
// never a key value. Values reach Vault through stdin, never argv.
//
//   AWS: a profile for account 847547470418 that can manage this IAM user's keys and inline policies.
//   Vault token: $VAULT_TOKEN, else the macOS Keychain item $VAULT_TOKEN_KEYCHAIN_ITEM (default vault-root-token).
//
//   bun scripts/seed-portfolio-aws-vault.ts --profile <profile>
//   bun scripts/seed-portfolio-aws-vault.ts --profile <profile> --rotate-root
export const ACCOUNT = "847547470418";
export const USER = "petedio-portfolio-deploy";
export const MOUNT = "aws-portfolio";
export const ROLE = "portfolio-deploy";

export interface Run { code: number; out: string; err: string }
export type Exec = (cmd: string[], stdin?: string, env?: Record<string, string>) => Run;

export const realExec: Exec = (cmd, stdin, env) => {
  const p = Bun.spawnSync(cmd, { stdin: stdin === undefined ? "ignore" : new TextEncoder().encode(stdin), stdout: "pipe", stderr: "pipe", env: { ...process.env, ...env } });
  return { code: p.exitCode ?? 1, out: p.stdout.toString(), err: p.stderr.toString() };
};

export class Abort extends Error {}
const die = (m: string): never => { throw new Abort(m); };

/** What the engine needs on the root user: mint federation tokens, and let rotate-root replace its own key. */
export const selfRotatePolicy = () => JSON.stringify({
  Version: "2012-10-17",
  Statement: [
    // rotate-root calls GetUser first, to learn whose key it holds.
    { Effect: "Allow", Action: ["iam:GetUser", "iam:CreateAccessKey", "iam:DeleteAccessKey", "iam:ListAccessKeys"], Resource: `arn:aws:iam::${ACCOUNT}:user/${USER}` },
    // A federation token holds only what both this user's policies and the role's policy allow.
    { Effect: "Allow", Action: ["sts:GetFederationToken"], Resource: `arn:aws:sts::${ACCOUNT}:federated-user/*` },
  ],
});

export function seed(opts: { profile: string; rotateRoot: boolean }, x: Exec, say: (s: string) => void = console.log): number {
  const vault = (args: string[], stdin?: string) => x(["vault", ...args], stdin);
  const aws = (args: string[], stdin?: string) => x(["aws", "--profile", opts.profile, "--output", "json", ...args], stdin);

  say("== Vault ==");
  if (vault(["token", "lookup", "-format=json"]).code !== 0) die("the Vault token does not work. Export VAULT_TOKEN, or run scripts/pet-secrets doctor.");
  const cfg = vault(["read", "-format=json", `${MOUNT}/config/root`]);
  if (cfg.code !== 0) die(`cannot read ${MOUNT}/config/root: ${cfg.err.trim().split("\n")[0]}. Apply vault-config first, so the mount exists.`);
  const before: string = JSON.parse(cfg.out).data?.access_key ?? "";
  say(`  ${MOUNT}/config/root: ${before ? `holds key ${before}` : "holds no key"}`);

  say("== AWS ==");
  const who = aws(["sts", "get-caller-identity", "--query", "Account", "--output", "text"]);
  if (who.code !== 0 || who.out.trim().replace(/"/g, "") !== ACCOUNT) die(`profile '${opts.profile}' is not account ${ACCOUNT}.`);
  const keys = aws(["iam", "list-access-keys", "--user-name", USER]);
  if (keys.code !== 0) die(`cannot list the keys of ${USER}: ${keys.err.trim().split("\n")[0]}`);
  const ids: string[] = JSON.parse(keys.out).AccessKeyMetadata.map((k: { AccessKeyId: string }) => k.AccessKeyId);
  say(`  ${USER} holds ${ids.length} key(s)`);
  const pol = aws(["iam", "put-user-policy", "--user-name", USER, "--policy-name", "vault-engine", "--policy-document", selfRotatePolicy()]);
  if (pol.code !== 0) die(`could not put the vault-engine policy: ${pol.err.trim().split("\n")[0]}`);

  if (opts.rotateRoot) {
    if (!before) die("Vault holds no root key. Run this script without --rotate-root first.");
    if (ids.length !== 1 || ids[0] !== before) die(`rotate-root needs a free key slot and Vault's key to be the only one. ${USER} holds ${ids.length} key(s); delete the GitHub-stored key, then run this again.`);
    const r = vault(["write", "-f", `${MOUNT}/config/rotate-root`]);
    if (r.code !== 0) die(`rotate-root failed: ${r.err.trim().split("\n")[0]}`);
    const after: string = JSON.parse(vault(["read", "-format=json", `${MOUNT}/config/root`]).out).data?.access_key ?? "";
    if (!after || after === before) die("rotate-root reported success but the root key id did not change.");
    say(`  rotated: ${before} -> ${after}. No human holds the key now.`);
    return mint(vault, say);
  }

  if (before) { say("  keeping the key Vault holds; nothing written."); return mint(vault, say); }
  if (ids.length >= 2) die(`${USER} already holds 2 keys, the most IAM allows. Delete an unused key first.`);

  const created = aws(["iam", "create-access-key", "--user-name", USER]);
  if (created.code !== 0) die(`could not create a key: ${created.err.trim().split("\n")[0]}`);
  const k = JSON.parse(created.out).AccessKey as { AccessKeyId: string; SecretAccessKey: string };
  const w = vault(["write", `${MOUNT}/config/root`, "-"], JSON.stringify({ access_key: k.AccessKeyId, secret_key: k.SecretAccessKey, region: "us-east-2" }));
  if (w.code !== 0) {
    // Vault did not take the key: delete it, so a failed seed leaves no stray key.
    const del = aws(["iam", "delete-access-key", "--user-name", USER, "--access-key-id", k.AccessKeyId]);
    die(`Vault refused the root key (${w.err.trim().split("\n")[0]}); ${del.code === 0 ? "the new IAM key is deleted." : `delete IAM key ${k.AccessKeyId} by hand, because the delete failed.`}`);
  }
  const back: string = JSON.parse(vault(["read", "-format=json", `${MOUNT}/config/root`]).out).data?.access_key ?? "";
  if (back !== k.AccessKeyId) die(`read-back: the root key id in Vault does not match. Check ${MOUNT}/config/root, then delete IAM key ${k.AccessKeyId} if Vault does not hold it.`);
  say(`  wrote root key ${k.AccessKeyId} (secret: ${k.SecretAccessKey.length} characters, never printed); read-back matches.`);
  return mint(vault, say);
}

/** Proof the engine works: mint one credential, check its shape, revoke the lease. */
function mint(vault: (a: string[], s?: string) => Run, say: (s: string) => void): number {
  say("== Mint check ==");
  const m = vault(["read", "-format=json", `${MOUNT}/creds/${ROLE}`]);
  if (m.code !== 0) die(`the engine could not mint ${ROLE}: ${m.err.trim().split("\n")[0]}`);
  const j = JSON.parse(m.out);
  const d = j.data ?? {};
  if (!d.access_key || !d.secret_key || !d.security_token) die("the minted credential lacks a session token, so it is not a federation token.");
  say(`  minted: access key ${String(d.access_key).length} characters, session token ${String(d.security_token).length} characters, lease ${j.lease_duration}s`);
  if (j.lease_id) vault(["lease", "revoke", j.lease_id]);
  say("Next: move pdlabs-portfolio deploy.yml to the Vault login (PET-823 phase 3), then delete the GitHub key and run --rotate-root.");
  return 0;
}

if (import.meta.main) {
  const a = process.argv.slice(2);
  const i = a.indexOf("--profile");
  const profile = i >= 0 ? a[i + 1] : undefined;
  if (!profile) { console.error("ABORT: pass --profile <aws profile>."); process.exit(2); }
  try {
    let token = process.env.VAULT_TOKEN ?? "";
    if (!token) {
      const kc = realExec(["security", "find-generic-password", "-s", process.env.VAULT_TOKEN_KEYCHAIN_ITEM ?? "vault-root-token", "-w"]);
      token = kc.code === 0 ? kc.out.trim() : "";
    }
    if (!token) { console.error("ABORT: export VAULT_TOKEN, or put it in the Keychain item vault-root-token."); process.exit(1); }
    process.env.VAULT_TOKEN = token;
    process.env.VAULT_ADDR ??= "https://192.168.50.223:8200";
    process.env.VAULT_CACERT ??= `${import.meta.dir}/../environments/homelab/vault-ca.crt`;
    process.exit(seed({ profile, rotateRoot: a.includes("--rotate-root") }, realExec));
  } catch (e) {
    if (e instanceof Abort) { console.error(`ABORT: ${e.message}`); process.exit(1); }
    throw e;
  }
}
