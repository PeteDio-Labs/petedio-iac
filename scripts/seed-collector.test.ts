import { expect, test } from "bun:test";
import { seed, type Deps } from "./seed-collector";

function fake(opts: { tokens?: { id: string; name: string; client_id: string }[]; stored?: string | null; tunnels?: number; failWrite?: boolean } = {}) {
  let stored = opts.stored ?? null;
  const calls: string[] = [];
  const lines: string[] = [];
  const deps: Deps = {
    async cf(method, path) {
      calls.push(`${method} ${path}`);
      if (path.startsWith("cfd_tunnel?")) return Array.from({ length: opts.tunnels ?? 1 }, () => ({ id: "t1" }));
      if (path.endsWith("/token")) return "tunnel-secret";
      if (method === "GET") return opts.tokens ?? [];
      return { id: "new-id", name: "collector-push", client_id: "cid-new", client_secret: "sec-new" };
    },
    async vaultRead() { return stored; },
    async vaultWrite(d) { if (opts.failWrite) throw new Error("sealed"); stored = d.client_id; },
    async ssmPut() {},
    log: (l) => lines.push(l),
  };
  return { deps, calls, lines };
}

const existing = [{ id: "tok-1", name: "collector-push", client_id: "cid-1" }];

test("creates a token when none exists, and prints no secret", async () => {
  const f = fake();
  expect(await seed(f.deps, false)).toBe("new-id");
  expect(f.calls).toContain("POST access/service_tokens");
  expect(f.lines.join("\n")).not.toMatch(/sec-new|tunnel-secret/);
});

test("does nothing when Vault already holds the token", async () => {
  const f = fake({ tokens: existing, stored: "cid-1" });
  expect(await seed(f.deps, false)).toBe("tok-1");
  expect(f.calls.some((c) => c.startsWith("POST"))).toBe(false);
});

test("stops when the token exists and Vault does not hold it", async () => {
  const f = fake({ tokens: existing });
  await expect(seed(f.deps, false)).rejects.toThrow("--rotate");
});

test("rotate keeps the id", async () => {
  const f = fake({ tokens: existing, stored: "cid-1" });
  expect(await seed(f.deps, true)).toBe("tok-1");
  expect(f.calls).toContain("POST access/service_tokens/tok-1/rotate");
});

test("stops when the tunnel is missing", async () => {
  await expect(seed(fake({ tunnels: 0 }).deps, false)).rejects.toThrow("0 live tunnels");
});

test("a failed Vault write says to rotate", async () => {
  await expect(seed(fake({ failWrite: true }).deps, false)).rejects.toThrow("--rotate");
});
