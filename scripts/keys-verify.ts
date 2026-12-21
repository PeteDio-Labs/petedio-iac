#!/usr/bin/env bun
// keys-verify.ts: prove that each internal key minted in a keys.yml run reached its consumer (PET-997).
//
//   bun scripts/keys-verify.ts apply.log
//
// scripts/keys.py prints one `verify-consumer {json}` line per internal key it mints, with the key's
// Vault version and the consumer's health URL. This script reads those lines, polls each URL until the
// service reports the same version in the named field, and exits 1 when one does not before the deadline.
// It never reads, sends or prints a key value: the version is a number, and the health URL is public.
//
// It does not start the redeploy. That needs a token for the consumer's repository, which this job does
// not hold, so it prints the workflow to run and keeps waiting. The run stays red until the service proves it.

export interface Spec { name: string; version: number; repo: string; workflow: string; health_url: string; field: string }

export function parseSpecs(log: string): Spec[] {
  const out: Spec[] = [];
  for (const line of log.split("\n")) {
    if (!line.startsWith("verify-consumer ")) continue;
    const s = JSON.parse(line.slice("verify-consumer ".length)) as Spec;
    if (!Number.isInteger(s.version) || s.version < 1 || !s.health_url || !s.field) throw new Error(`bad spec line: ${line.slice(0, 120)}`);
    out.push(s);
  }
  return out;
}

/** The version a health body reports, or null when the field is absent or not a positive integer. */
export function versionOf(body: unknown, field: string): number | null {
  if (typeof body !== "object" || body === null) return null;
  const v = (body as Record<string, unknown>)[field];
  return typeof v === "number" && Number.isInteger(v) && v > 0 ? v : null;
}

export interface Deps {
  fetchImpl?: typeof fetch;
  sleep?: (ms: number) => Promise<void>;
  now?: () => number;
  deadlineMs?: number;
  intervalMs?: number;
  log?: (s: string) => void;
}

export async function verify(spec: Spec, d: Deps = {}): Promise<{ ok: boolean; detail: string }> {
  const f = d.fetchImpl ?? fetch;
  const sleep = d.sleep ?? ((ms: number) => new Promise<void>((r) => setTimeout(r, ms)));
  const now = d.now ?? Date.now;
  const log = d.log ?? console.log;
  const end = now() + (d.deadlineMs ?? 20 * 60_000);
  let last = "no answer yet";
  log(`verify: ${spec.name} needs ${spec.health_url} to report ${spec.field}=${spec.version}. Run ${spec.workflow} in ${spec.repo} if the service has not redeployed.`);
  for (;;) {
    try {
      const r = await f(spec.health_url, { signal: AbortSignal.timeout(5000), redirect: "error" });
      const body = await r.json().catch(() => null);
      const got = versionOf(body, spec.field);
      last = `answered ${r.status}, ${spec.field}=${got ?? "absent"}`;
      if (got === spec.version) return { ok: true, detail: last };
    } catch (e) {
      last = e instanceof Error ? e.message.slice(0, 120) : "unreachable";
    }
    if (now() >= end) return { ok: false, detail: `${last}; wanted ${spec.field}=${spec.version}` };
    await sleep(d.intervalMs ?? 20_000);
  }
}

if (import.meta.main) {
  const path = process.argv[2];
  if (!path) { console.error("usage: bun scripts/keys-verify.ts <apply.log>"); process.exit(2); }
  const specs = parseSpecs(await Bun.file(path).text());
  let bad = 0;
  for (const s of specs) {
    const r = await verify(s);
    console.log(`verify: ${s.name} ${r.ok ? "PROVEN" : "FAILED"}: ${r.detail}`);
    if (!r.ok) bad++;
  }
  console.log(`keys-verify: read ${specs.length} consumer spec(s) in ${path}; proven ${specs.length - bad}, failed ${bad}`);
  process.exit(bad ? 1 : 0);
}
