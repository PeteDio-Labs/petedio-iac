#!/usr/bin/env bun
/**
 * Fails when a guest declared in environments/homelab is not monitored.
 *
 *   bun scripts/test-guest-coverage.ts
 *
 * A guest counts as monitored when its address (192.168.50.<vmid>) is a Prometheus node target or blackbox
 * target, or a Kuma monitor, in the role defaults. One that is not has to be listed in
 * scripts/guest-monitoring-exempt.txt with a reason, so a new guest cannot go unmonitored unnoticed.
 * A listed guest that is monitored, or no longer declared, also fails: the list only shrinks truthfully.
 *
 * The other two lists a new guest needs are covered elsewhere: the patch batches by scripts/test-lab-window.py,
 * and backups by the nightly jobs, which take every guest on pve02 and pve03 unless `backup_store_jobs` excludes it.
 */
import { readdirSync, readFileSync } from "node:fs";
import { join, resolve } from "node:path";

/** VMIDs the Terraform declares: literal `vm_id`, the CI worker count, and the decoy map. */
export function declared(tf: string): number[] {
  const ids = new Set([...tf.matchAll(/^\s*vm_id\s*=\s*(\d+)/gm)].map((m) => Number(m[1])));
  const workers = /variable "ci_worker_count"[\s\S]*?default\s*=\s*(\d+)/.exec(tf);
  for (let i = 0; i < Number(workers?.[1] ?? 0); i++) ids.add(226 + i);
  for (const m of tf.matchAll(/^\s*"(\d{3})"\s*=\s*\{\s*group\s*=/gm)) ids.add(Number(m[1]));
  return [...ids].sort((a, b) => a - b);
}

/**
 * Only the lines that watch something: a target's address or url, a Kuma hostname, or a decoy monitor's name.
 * An allowlist such as `prometheus_query_sources` also holds addresses, and it watches nothing.
 */
export const watched = (s: string) =>
  uncommented(s).split("\n").filter((l) => /\b(address|url|hostname|targets)\s*:|name:\s*decoy-/.test(l)).join("\n");

/** The text with whole-line comments removed, so a commented-out monitor does not count. */
export const uncommented = (s: string) => s.replace(/^\s*#.*$/gm, "");

export function parseExempt(text: string): Map<number, string> {
  const out = new Map<number, string>();
  for (const line of uncommented(text).split("\n").filter((l) => l.trim())) {
    const m = /^(\d{3})\s+(\S.*)$/.exec(line.trim());
    if (!m) throw new Error(`exempt line needs "<vmid> <reason>": ${line}`);
    out.set(Number(m[1]), m[2]!);
  }
  return out;
}

export function check(ids: number[], monitors: string, exempt: Map<number, string>): string[] {
  const seen = (id: number) => new RegExp(`192\\.168\\.50\\.${id}(?!\\d)|name:\\s*decoy-[a-z]+-${id}(?!\\d)`).test(monitors);
  const bad: string[] = [];
  for (const id of ids) {
    if (!seen(id) && !exempt.has(id)) bad.push(`guest ${id} is declared but not monitored: add it to Prometheus or Kuma, or give a reason in scripts/guest-monitoring-exempt.txt`);
  }
  for (const id of exempt.keys()) {
    if (!ids.includes(id)) bad.push(`guest ${id} is exempt but no longer declared: remove the line`);
    else if (seen(id)) bad.push(`guest ${id} is monitored now: remove its exempt line`);
  }
  return bad;
}

if (import.meta.main) {
  const root = resolve(import.meta.dir, "..");
  const env = join(root, "environments/homelab");
  const tf = readdirSync(env).filter((f) => f.endsWith(".tf")).map((f) => readFileSync(join(env, f), "utf8")).join("\n");
  const monitors = watched(["prometheus", "uptime-kuma"].map((r) => readFileSync(join(root, `ansible/roles/${r}/defaults/main.yml`), "utf8")).join("\n"));
  const exempt = parseExempt(readFileSync(join(root, "scripts/guest-monitoring-exempt.txt"), "utf8"));
  const ids = declared(tf);
  if (ids.length < 20) {
    console.error(`::error::guest-coverage: read only ${ids.length} declared guests, so the parse is broken`);
    process.exit(1);
  }
  const bad = check(ids, monitors, exempt);
  for (const b of bad) console.error(`::error::guest-coverage: ${b}`);
  console.log(`guest-coverage: read ${ids.length} declared guests, ${exempt.size} exempt; ${bad.length} problem(s)`);
  process.exit(bad.length ? 1 : 0);
}
