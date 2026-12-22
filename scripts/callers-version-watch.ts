#!/usr/bin/env bun
// callers-version-watch.ts: check that each kv/callers version came from a run Pedro tapped (CHG-0017, K4 of PET-999).
//
//   bun scripts/callers-version-watch.ts
//
// An approved run is a run of keys.yml or rotate-secret.yml whose `apply` job succeeded. That job waits on the
// `lab-write` environment, so a success means Pedro tapped it. A version of a key under kv/callers/edge or
// kv/callers/internal is approved when its created_time falls inside such a job's start and end, give or take
// a minute. A version with no matching job is a finding: a write made by hand, with a stolen token, or by a
// run nobody tapped.
//
// It reads version metadata only (numbers and times) and never a key value. It prints how many versions and
// runs it examined, and exits 1 on a finding and 2 when a read failed, so a green run proves a read happened.

export interface Version { path: string; version: number; created: number }
export interface Window { run: number; workflow: string; start: number; end: number }
export const TOLERANCE_MS = 60_000;

export function unapproved(versions: Version[], windows: Window[], tol = TOLERANCE_MS): Version[] {
  return versions.filter((v) => !windows.some((w) => v.created >= w.start - tol && v.created <= w.end + tol));
}

type Fetch = (url: string, init?: RequestInit) => Promise<Response>;

export async function listVersions(vault: string, token: string, f: Fetch, sinceMs: number, root = "callers"): Promise<{ versions: Version[]; paths: number; skippedOld: number }> {
  const versions: Version[] = [];
  let paths = 0, skippedOld = 0;
  const get = async (url: string, method = "GET") => {
    const r = await f(url, { method, headers: { "X-Vault-Token": token } });
    if (!r.ok) throw new Error(`vault ${method} ${url.replace(vault, "")} answered ${r.status}`);
    return (await r.json()) as { data: any };
  };
  async function walk(prefix: string): Promise<void> {
    const body = await get(`${vault}/v1/kv/metadata/${prefix}?list=true`, "GET");
    for (const k of body.data.keys as string[]) {
      if (k.endsWith("/")) await walk(`${prefix}/${k.slice(0, -1)}`);
      else {
        const m = await get(`${vault}/v1/kv/metadata/${prefix}/${k}`);
        paths++;
        for (const [n, meta] of Object.entries(m.data.versions as Record<string, { created_time: string; destroyed?: boolean }>)) {
          const created = Date.parse(meta.created_time);
          if (!Number.isFinite(created)) throw new Error(`bad created_time on ${prefix}/${k} v${n}`);
          if (created < sinceMs) { skippedOld++; continue; }
          versions.push({ path: `${prefix}/${k}`, version: Number(n), created });
        }
      }
    }
  }
  for (const side of ["edge", "internal"]) await walk(`${root}/${side}`);
  return { versions, paths, skippedOld };
}

export async function approvedWindows(repo: string, token: string, f: Fetch, sinceIso: string, workflows = ["keys.yml", "rotate-secret.yml"]): Promise<{ windows: Window[]; runs: number }> {
  const gh = async (path: string) => {
    const r = await f(`https://api.github.com/repos/${repo}/${path}`, { headers: { Authorization: `Bearer ${token}`, Accept: "application/vnd.github+json" } });
    if (!r.ok) throw new Error(`github ${path.split("?")[0]} answered ${r.status}`);
    return (await r.json()) as any;
  };
  const windows: Window[] = [];
  let runs = 0;
  for (const wf of workflows) {
    for (let page = 1; ; page++) {
      const body = await gh(`actions/workflows/${wf}/runs?status=success&per_page=100&page=${page}&created=%3E%3D${sinceIso}`);
      for (const run of body.workflow_runs as { id: number }[]) {
        runs++;
        const jobs = await gh(`actions/runs/${run.id}/jobs?per_page=100`);
        for (const j of jobs.jobs as { name: string; conclusion: string; started_at: string; completed_at: string }[]) {
          if (j.name === "apply" && j.conclusion === "success") windows.push({ run: run.id, workflow: wf, start: Date.parse(j.started_at), end: Date.parse(j.completed_at) });
        }
      }
      if (body.workflow_runs.length < 100) break;
    }
  }
  return { windows, runs };
}

export async function main(env: Record<string, string | undefined>, f: Fetch, now = Date.now(), log: (s: string) => void = console.log): Promise<number> {
  const need = ["VAULT_ADDR", "VAULT_TOKEN", "GITHUB_TOKEN", "GITHUB_REPOSITORY"].filter((k) => !env[k]);
  if (need.length) { log(`callers-version-watch: NOT PROVED. Missing ${need.join(", ")}; nothing was examined.`); return 2; }
  const days = Number(env.LOOKBACK_DAYS ?? 30);
  const since = now - days * 86_400_000;
  try {
    const { versions, paths, skippedOld } = await listVersions(env.VAULT_ADDR!, env.VAULT_TOKEN!, f, since);
    const { windows, runs } = await approvedWindows(env.GITHUB_REPOSITORY!, env.GITHUB_TOKEN!, f, new Date(since - 3_600_000).toISOString().slice(0, 10));
    if (paths === 0) { log("callers-version-watch: NOT PROVED. Vault listed 0 key paths under callers; nothing was examined."); return 2; }
    const bad = unapproved(versions, windows);
    for (const v of bad) log(`  UNAPPROVED ${v.path} v${v.version} written ${new Date(v.created).toISOString()}`);
    log(`callers-version-watch: examined ${versions.length} versions of ${paths} paths (${skippedOld} older than ${days} days skipped) against ${windows.length} tapped apply jobs in ${runs} successful runs; ${bad.length} unapproved.`);
    return bad.length ? 1 : 0;
  } catch (e) {
    log(`callers-version-watch: NOT PROVED. ${e instanceof Error ? e.message : "read failed"}.`);
    return 2;
  }
}

if (import.meta.main) {
  const ca = process.env.VAULT_CACERT;
  const f: Fetch = async (url, init) => {
    const opts: any = { ...init, signal: AbortSignal.timeout(20_000) };
    if (ca && url.includes("192.168.50.223")) opts.tls = { ca: await Bun.file(ca).text() };
    return fetch(url, opts);
  };
  process.exit(await main(process.env, f));
}
