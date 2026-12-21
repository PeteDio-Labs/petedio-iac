import { expect, test } from "bun:test";
import { parseSpecs, verify, versionOf, type Spec } from "./keys-verify";

const spec: Spec = { name: "gw", version: 3, repo: "PeteDio-Labs/x", workflow: "deploy.yml", health_url: "http://h/health", field: "ask_token_version" };
const line = "verify-consumer " + JSON.stringify(spec);

test("parseSpecs reads only verify-consumer lines", () => {
  expect(parseSpecs(`noise\n${line}\naudit: rotate internal gw\n`)).toEqual([spec]);
  expect(parseSpecs("keys rotate: nothing here\n")).toEqual([]);
});

test("parseSpecs refuses a spec with no version", () => {
  expect(() => parseSpecs("verify-consumer " + JSON.stringify({ ...spec, version: 0 }))).toThrow();
});

test("versionOf takes only a positive integer", () => {
  expect(versionOf({ a: 4 }, "a")).toBe(4);
  expect(versionOf({ a: "4" }, "a")).toBeNull();
  expect(versionOf({ a: 0 }, "a")).toBeNull();
  expect(versionOf(null, "a")).toBeNull();
});

function clock() {
  let t = 0;
  return { now: () => t, sleep: async (ms: number) => { t += ms; } };
}

test("verify passes once the service reports the new version", async () => {
  let n = 0;
  const fetchImpl = (async () => Response.json({ ask_token_version: n++ < 2 ? 2 : 3 })) as unknown as typeof fetch;
  const r = await verify(spec, { fetchImpl, ...clock(), log: () => {} });
  expect(r.ok).toBe(true);
  expect(n).toBe(3);
});

test("verify fails at the deadline while the service reports the old version", async () => {
  const fetchImpl = (async () => Response.json({ ask_token_version: 2 })) as unknown as typeof fetch;
  const r = await verify(spec, { fetchImpl, ...clock(), deadlineMs: 60_000, intervalMs: 20_000, log: () => {} });
  expect(r.ok).toBe(false);
  expect(r.detail).toContain("ask_token_version=2");
});

test("verify fails when the health URL is unreachable", async () => {
  const fetchImpl = (async () => { throw new Error("connect refused"); }) as unknown as typeof fetch;
  const r = await verify(spec, { fetchImpl, ...clock(), deadlineMs: 40_000, log: () => {} });
  expect(r.ok).toBe(false);
  expect(r.detail).toContain("connect refused");
});

test("verify fails when the field is absent, never passing on nothing", async () => {
  const fetchImpl = (async () => Response.json({ ok: true })) as unknown as typeof fetch;
  const r = await verify(spec, { fetchImpl, ...clock(), deadlineMs: 20_000, log: () => {} });
  expect(r.ok).toBe(false);
  expect(r.detail).toContain("absent");
});
