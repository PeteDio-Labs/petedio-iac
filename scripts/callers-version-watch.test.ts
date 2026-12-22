import { expect, test } from "bun:test";
import { approvedWindows, listVersions, main, unapproved } from "./callers-version-watch";

const T = (s: string) => Date.parse(s);
const json = (b: unknown, status = 200) => new Response(JSON.stringify(b), { status });

function fakes(opts: { vaultStatus?: number; extraVersion?: boolean } = {}) {
  return async (url: string): Promise<Response> => {
    if (url.includes("/v1/kv/metadata/callers/edge?list")) return json({ data: { keys: ["web"] } });
    if (url.includes("/v1/kv/metadata/callers/internal?list")) return json({ data: { keys: ["gw"] } });
    if (url.endsWith("callers/edge/web")) return json({ data: { versions: { "1": { created_time: "2026-12-20T10:00:30Z" } } } });
    if (url.endsWith("callers/internal/gw")) {
      const v: Record<string, unknown> = { "1": { created_time: "2026-12-20T10:00:40Z" } };
      if (opts.extraVersion) v["2"] = { created_time: "2026-12-21T03:00:00Z" };
      return json({ data: { versions: v } });
    }
    if (opts.vaultStatus && url.includes("/v1/")) return json({}, opts.vaultStatus);
    if (url.includes("/workflows/keys.yml/runs")) return json({ workflow_runs: [{ id: 7 }] });
    if (url.includes("/workflows/rotate-secret.yml/runs")) return json({ workflow_runs: [] });
    if (url.includes("/actions/runs/7/jobs")) return json({ jobs: [{ name: "plan", conclusion: "success", started_at: "2026-12-20T09:00:00Z", completed_at: "2026-12-20T09:01:00Z" }, { name: "apply", conclusion: "success", started_at: "2026-12-20T10:00:00Z", completed_at: "2026-12-20T10:01:00Z" }] });
    return json({}, 404);
  };
}
const env = { VAULT_ADDR: "https://v", VAULT_TOKEN: "t", GITHUB_TOKEN: "g", GITHUB_REPOSITORY: "o/r" };
const now = T("2026-12-22T00:00:00Z");

test("a version inside a tapped apply job is approved", async () => {
  const out: string[] = [];
  expect(await main(env, fakes() as any, now, (s) => out.push(s))).toBe(0);
  expect(out.at(-1)).toContain("examined 2 versions of 2 paths");
  expect(out.at(-1)).toContain("0 unapproved");
});

test("a version with no tapped run is a finding and exits 1", async () => {
  const out: string[] = [];
  expect(await main(env, fakes({ extraVersion: true }) as any, now, (s) => out.push(s))).toBe(1);
  expect(out.join("\n")).toContain("UNAPPROVED callers/internal/gw v2");
});

test("a failed Vault read exits 2 and says nothing was proved", async () => {
  const out: string[] = [];
  const f = async (u: string) => (u.includes("/v1/") ? json({}, 503) : json({}, 404));
  expect(await main(env, f as any, now, (s) => out.push(s))).toBe(2);
  expect(out[0]).toContain("NOT PROVED");
});

test("missing environment exits 2", async () => {
  const out: string[] = [];
  expect(await main({}, fakes() as any, now, (s) => out.push(s))).toBe(2);
  expect(out[0]).toContain("Missing VAULT_ADDR");
});

test("an apply job that did not succeed gives no window", async () => {
  const f = async (u: string) => (u.includes("/jobs") ? json({ jobs: [{ name: "apply", conclusion: "failure", started_at: "2026-12-20T10:00:00Z", completed_at: "2026-12-20T10:01:00Z" }] }) : json({ workflow_runs: [{ id: 1 }] }));
  const r = await approvedWindows("o/r", "g", f as any, "2026-12-01", ["keys.yml"]);
  expect(r.windows.length).toBe(0);
  expect(r.runs).toBe(1);
});

test("unapproved respects the tolerance edge", () => {
  const w = [{ run: 1, workflow: "keys.yml", start: 1000, end: 2000 }];
  expect(unapproved([{ path: "p", version: 1, created: 2000 + 60_000 }], w).length).toBe(0);
  expect(unapproved([{ path: "p", version: 1, created: 2000 + 60_001 }], w).length).toBe(1);
});
