#!/usr/bin/env bun
// Give the standby collector its credentials (PET-1029). Pedro runs it (PET-511).
//
//   bun scripts/seed-collector.ts --profile <aws profile> [--rotate]
//
// 1. Reads the collector-aws tunnel token from the Cloudflare API and writes it to the host's SSM
//    parameter /petedio-collector/tunnel_token.
// 2. Creates the Access service token "collector-push" and stores its client id and secret in
//    Vault at kv/services/collector/push. Cloudflare shows a secret once, so a token that exists
//    with no Vault entry stops the run. --rotate replaces the secret and keeps the id.
// 3. Prints the token id, which is not a secret, for var.collector_service_token_id.
//
// Values reach Vault on stdin and SSM through a 0600 file. None reaches argv or the screen.
// Needs: VAULT_TOKEN (or the macOS Keychain item vault-root-token), and a Cloudflare token in
// kv/iac/cloudflare that may read tunnels and edit Access service tokens.
import { mkdtempSync, rmSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";

export const TOKEN_NAME = "collector-push";
export const TUNNEL_NAME = "collector-aws";
export const KV_PATH = "kv/services/collector/push";
export const SSM_NAME = "/petedio-collector/tunnel_token";

export type Deps = {
  cf: (method: "GET" | "POST", path: string, body?: unknown) => Promise<unknown>;
  // Returns the client id stored at KV_PATH, or null when the path holds nothing.
  vaultRead: () => Promise<string | null>;
  vaultWrite: (data: { client_id: string; client_secret: string }) => Promise<void>;
  ssmPut: (name: string, value: string) => Promise<void>;
  log: (line: string) => void;
};

type ServiceToken = { id: string; name: string; client_id: string; client_secret?: string };

export async function seed(deps: Deps, rotate: boolean): Promise<string> {
  const tunnels = (await deps.cf("GET", `cfd_tunnel?name=${TUNNEL_NAME}&is_deleted=false`)) as { id: string }[];
  if (tunnels.length !== 1) {
    throw new Error(`Cloudflare lists ${tunnels.length} live tunnels named ${TUNNEL_NAME}, not 1. Merge the homelab change first.`);
  }
  const tunnelToken = (await deps.cf("GET", `cfd_tunnel/${tunnels[0]!.id}/token`)) as string;
  if (!tunnelToken) throw new Error("Cloudflare returned an empty tunnel token.");
  await deps.ssmPut(SSM_NAME, tunnelToken);
  deps.log(`wrote ${SSM_NAME}`);

  const all = (await deps.cf("GET", "access/service_tokens?per_page=1000")) as ServiceToken[];
  const found = all.filter((t) => t.name === TOKEN_NAME);
  deps.log(`read ${all.length} service token(s), ${found.length} named ${TOKEN_NAME}`);
  if (found.length > 1) throw new Error(`${found.length} service tokens are named ${TOKEN_NAME}. Delete the extras in Zero Trust.`);
  const stored = await deps.vaultRead();

  let token = found[0];
  if (token && stored === token.client_id && !rotate) {
    deps.log(`${KV_PATH} already holds this token. Nothing to create; pass --rotate to replace the secret.`);
    return token.id;
  }
  if (token && !rotate) {
    throw new Error(`Token ${TOKEN_NAME} exists but ${KV_PATH} does not hold it. Pass --rotate to make a new secret.`);
  }
  const made = (await deps.cf(
    "POST",
    token ? `access/service_tokens/${token.id}/rotate` : "access/service_tokens",
    token ? undefined : { name: TOKEN_NAME, duration: "forever" },
  )) as ServiceToken;
  if (!made.client_id || !made.client_secret) throw new Error("Cloudflare returned no client secret.");
  try {
    await deps.vaultWrite({ client_id: made.client_id, client_secret: made.client_secret });
  } catch (e) {
    throw new Error(`Vault write failed, so the new secret is lost. Run again with --rotate. ${(e as Error).message}`);
  }
  if ((await deps.vaultRead()) !== made.client_id) throw new Error(`${KV_PATH} read-back does not match.`);
  deps.log(`stored ${KV_PATH} and read it back (values not shown)`);
  return token?.id ?? made.id;
}

async function run(cmd: string[], stdin?: string): Promise<{ code: number; out: string; err: string }> {
  const p = Bun.spawn(cmd, { stdin: stdin === undefined ? "ignore" : Buffer.from(stdin), stdout: "pipe", stderr: "pipe" });
  const [out, err, code] = await Promise.all([new Response(p.stdout).text(), new Response(p.stderr).text(), p.exited]);
  return { code, out: out.trim(), err: err.trim() };
}

async function must(cmd: string[], what: string, stdin?: string): Promise<string> {
  const r = await run(cmd, stdin);
  if (r.code !== 0) throw new Error(`${what} failed: ${r.err.slice(0, 300)}`);
  return r.out;
}

async function main(): Promise<void> {
  const args = process.argv.slice(2);
  const i = args.indexOf("--profile");
  const profile = i >= 0 ? args[i + 1] : undefined;
  if (!profile) throw new Error("pass --profile <aws profile>");

  process.env.VAULT_ADDR ??= "https://192.168.50.223:8200";
  process.env.VAULT_CACERT ??= join(import.meta.dir, "../environments/homelab/vault-ca.crt");
  process.env.VAULT_TOKEN ??= await must(["security", "find-generic-password", "-s", "vault-root-token", "-w"], "reading the Vault token from the Keychain");

  const cfToken = await must(["vault", "kv", "get", "-field=api_token", "kv/iac/cloudflare"], "reading kv/iac/cloudflare");
  const account = await must(["vault", "kv", "get", "-field=account_id", "kv/iac/cloudflare"], "reading kv/iac/cloudflare");

  const deps: Deps = {
    async cf(method, path, body) {
      const res = await fetch(`https://api.cloudflare.com/client/v4/accounts/${account}/${path}`, {
        method,
        headers: { authorization: `Bearer ${cfToken}`, "content-type": "application/json" },
        body: body === undefined ? undefined : JSON.stringify(body),
      });
      const json = (await res.json()) as { success: boolean; result: unknown; errors?: { message: string }[] };
      if (!res.ok || !json.success) {
        throw new Error(`Cloudflare ${method} ${path.split("?")[0]} answered ${res.status}: ${json.errors?.map((e) => e.message).join("; ") ?? "no reason"}`);
      }
      return json.result;
    },
    async vaultRead() {
      const r = await run(["vault", "kv", "get", "-field=client_id", KV_PATH]);
      if (r.code === 0) return r.out;
      // Only "no value" means absent. A sealed Vault or a bad token must stop the run.
      if (r.err.includes("No value found")) return null;
      throw new Error(`reading ${KV_PATH} failed: ${r.err.slice(0, 300)}`);
    },
    async vaultWrite(data) {
      await must(["vault", "kv", "put", KV_PATH, "-"], `writing ${KV_PATH}`, JSON.stringify(data));
    },
    async ssmPut(name, value) {
      const dir = mkdtempSync(join(tmpdir(), "collector-"));
      try {
        const file = join(dir, "param.json");
        writeFileSync(file, JSON.stringify({ Name: name, Value: value, Type: "SecureString", Overwrite: true }), { mode: 0o600 });
        await must(["aws", "--profile", profile, "--region", "us-east-2", "--no-cli-pager", "ssm", "put-parameter", "--cli-input-json", `file://${file}`], `writing ${name}`);
      } finally {
        rmSync(dir, { recursive: true, force: true });
      }
    },
    log: (line) => console.log(line),
  };

  const id = await seed(deps, args.includes("--rotate"));
  console.log(`service token id (not a secret): ${id}`);
  console.log("Next: set it as the default of collector_service_token_id in environments/homelab/cloudflare-collector.tf.");
}

if (import.meta.main) {
  main().catch((e: Error) => {
    console.error(`ABORT: ${e.message}`);
    process.exit(1);
  });
}
