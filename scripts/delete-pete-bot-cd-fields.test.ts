import { expect, test } from "bun:test";
import { run, type Fetch } from "./delete-pete-bot-cd-fields";

function vault(data: Record<string, string>) {
  let version = 3;
  const writes: any[] = [];
  const f: Fetch = async (_url, init) => {
    if (init?.method === "POST") {
      const b = JSON.parse(init.body);
      if (b.options.cas !== version) return new Response("cas", { status: 400 });
      writes.push(b);
      data = b.data;
      version++;
      return new Response("{}");
    }
    return Response.json({ data: { data, metadata: { version } } });
  };
  return { f, writes, get: () => data };
}
const quiet = () => {};
const full = { token: "t", deploy_ssh_private_key: "k", deploy_ssh_public_key: "p" };

test("dry run writes nothing", async () => {
  const v = vault({ ...full });
  await run(v.f, "x", "t", false, undefined, quiet);
  expect(v.writes).toHaveLength(0);
});

test("apply deletes only the two fields, with check-and-set", async () => {
  const v = vault({ ...full });
  await run(v.f, "x", "t", true, undefined, quiet);
  expect(v.get()).toEqual({ token: "t" });
  expect(v.writes[0].options.cas).toBe(3);
});

test("refuses to empty the secret", async () => {
  const v = vault({ deploy_ssh_public_key: "p" });
  await expect(run(v.f, "x", "t", true, undefined, quiet)).rejects.toThrow("empty");
});

test("never prints a value", async () => {
  const out: string[] = [];
  await run(vault({ ...full, token: "SECRETVALUE" }).f, "x", "t", true, undefined, (s: string) => out.push(s));
  expect(out.join()).not.toContain("SECRETVALUE");
});
