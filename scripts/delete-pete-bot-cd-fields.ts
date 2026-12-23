#!/usr/bin/env bun
// Delete deploy_ssh_private_key and deploy_ssh_public_key from kv/services/pete-bot (PET-922).
// pete-bot deploys with a 30-minute certificate, and configure-pete-bot.yml already revoked the
// old key on 237. Run it yourself; no session places or removes a credential by hand.
//
//   VAULT_TOKEN=<token from scripts/mint-root-change-token.sh> bun scripts/delete-pete-bot-cd-fields.ts           # dry run
//   VAULT_TOKEN=...                                            bun scripts/delete-pete-bot-cd-fields.ts --apply
//
// The write uses check-and-set and keeps every other field. It prints field names, never values.
// KV v2 keeps earlier versions, so the old values stay readable in version history.
import { readFileSync } from "node:fs";
import { join } from "node:path";

export const FIELDS = ["deploy_ssh_private_key", "deploy_ssh_public_key"] as const;
const PATH = "v1/kv/data/services/pete-bot";

export type Fetch = (url: string, init?: any) => Promise<Response>;

async function read(f: Fetch, addr: string, headers: Record<string, string>, tls: unknown) {
  const res = await f(`${addr}/${PATH}`, { headers, tls });
  if (!res.ok) throw new Error(`read kv/services/pete-bot failed: HTTP ${res.status}`);
  const body: any = await res.json();
  const data = body?.data?.data;
  const version = body?.data?.metadata?.version;
  if (!data || typeof version !== "number") throw new Error("read returned no data block; the version may be deleted");
  return { data: data as Record<string, unknown>, version };
}

export async function run(f: Fetch, addr: string, token: string, apply: boolean, tls?: unknown, log = console.log) {
  const headers = { "X-Vault-Token": token };
  const { data, version } = await read(f, addr, headers, tls);
  const present = FIELDS.filter((k) => k in data);
  const keep = Object.keys(data).filter((k) => !(FIELDS as readonly string[]).includes(k)).sort();
  log(`read version ${version}: ${Object.keys(data).length} fields; to delete: ${present.join(", ") || "none"}; to keep: ${keep.join(", ")}`);
  if (present.length === 0) return 0;
  if (keep.length === 0) throw new Error("refusing: the write would leave the secret empty");
  if (!apply) {
    log("dry run: nothing written. Add --apply to delete the fields.");
    return 0;
  }
  const next = Object.fromEntries(keep.map((k) => [k, data[k]]));
  const res = await f(`${addr}/${PATH}`, {
    method: "POST",
    headers,
    tls,
    body: JSON.stringify({ options: { cas: version }, data: next }),
  });
  if (!res.ok) throw new Error(`write failed: HTTP ${res.status} (another writer may have changed version ${version})`);
  const after = await read(f, addr, headers, tls);
  const left = FIELDS.filter((k) => k in after.data);
  const lost = keep.filter((k) => !(k in after.data));
  if (left.length || lost.length) throw new Error(`read-back failed: still present [${left}], lost [${lost}]`);
  log(`read back version ${after.version}: deleted ${present.join(", ")}; kept ${keep.length} fields`);
  return 0;
}

if (import.meta.main) {
  const token = process.env.VAULT_TOKEN;
  if (!token) {
    console.error("ABORT: set VAULT_TOKEN to a tagged token from scripts/mint-root-change-token.sh.");
    process.exit(1);
  }
  const args = process.argv.slice(2);
  if (args.some((a) => a !== "--apply")) {
    console.error(`ABORT: unknown argument: ${args.join(" ")}`);
    process.exit(2);
  }
  const ca = readFileSync(process.env.VAULT_CACERT ?? join(import.meta.dir, "../environments/homelab/vault-ca.crt"), "utf8");
  run(fetch as Fetch, process.env.VAULT_ADDR ?? "https://192.168.50.223:8200", token, args.includes("--apply"), { ca })
    .then((c) => process.exit(c))
    .catch((e) => {
      console.error(`ABORT: ${e.message}`);
      process.exit(1);
    });
}
