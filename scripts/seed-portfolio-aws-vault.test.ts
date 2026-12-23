import { expect, test } from "bun:test";
import { ACCOUNT, Abort, MOUNT, USER, seed, selfRotatePolicy, type Exec } from "./seed-portfolio-aws-vault";

interface World { rootKey: string; iamKeys: string[]; account: string; vaultWriteFails?: boolean; minted?: boolean; log: string[]; stdins: string[] }
const world = (o: Partial<World> = {}): World => ({ rootKey: "", iamKeys: [], account: ACCOUNT, log: [], stdins: [], ...o });
const ok = (out: unknown = {}) => ({ code: 0, out: typeof out === "string" ? out : JSON.stringify(out), err: "" });
const bad = (err: string) => ({ code: 1, out: "", err });

function fake(w: World): Exec {
  return (cmd, stdin) => {
    const line = cmd.join(" ");
    w.log.push(line);
    if (stdin) w.stdins.push(stdin);
    if (cmd[0] === "vault") {
      if (line.startsWith("vault token lookup")) return ok({});
      if (line.includes(`read -format=json ${MOUNT}/config/root`)) return ok({ data: { access_key: w.rootKey } });
      if (line.startsWith(`vault write ${MOUNT}/config/root -`)) { if (w.vaultWriteFails) return bad("boom"); w.rootKey = JSON.parse(stdin!).access_key; return ok(); }
      if (line.startsWith(`vault write -f ${MOUNT}/config/rotate-root`)) { w.rootKey = "AKIAVAULTNEW"; w.iamKeys = ["AKIAVAULTNEW"]; return ok(); }
      if (line.includes(`${MOUNT}/creds/`)) { w.minted = true; return ok({ lease_id: "l1", lease_duration: 900, data: { access_key: "ASIA1", secret_key: "s", security_token: "tok" } }); }
      return ok();
    }
    if (line.includes("sts get-caller-identity")) return ok(`"${w.account}"`);
    if (line.includes("list-access-keys")) return ok({ AccessKeyMetadata: w.iamKeys.map((AccessKeyId) => ({ AccessKeyId })) });
    if (line.includes("create-access-key")) { w.iamKeys.push("AKIANEW"); return ok({ AccessKey: { AccessKeyId: "AKIANEW", SecretAccessKey: "S".repeat(40) } }); }
    if (line.includes("delete-access-key")) { w.iamKeys = w.iamKeys.filter((k) => k !== "AKIANEW"); return ok(); }
    return ok();
  };
}
const run = (w: World, o: { rotateRoot?: boolean } = {}) => { const out: string[] = []; const code = seed({ profile: "p", rotateRoot: !!o.rotateRoot }, fake(w), (s) => out.push(s)); return { code, text: out.join("\n") }; };

test("a first seed writes the key through stdin, reads it back, mints once and never prints the secret", () => {
  const w = world({ iamKeys: ["AKIAGITHUB"] });
  const r = run(w);
  expect(r.code).toBe(0);
  expect(w.rootKey).toBe("AKIANEW");
  expect(w.minted).toBe(true);
  expect(r.text).not.toContain("S".repeat(40));
  expect(w.log.join("\n")).not.toContain("S".repeat(40));
  expect(w.stdins.some((s) => s.includes("S".repeat(40)))).toBe(true);
});
test("a re-run with a key in Vault writes nothing and creates no IAM key", () => {
  const w = world({ rootKey: "AKIANEW", iamKeys: ["AKIAGITHUB", "AKIANEW"] });
  expect(run(w).code).toBe(0);
  expect(w.log.some((l) => l.includes("create-access-key"))).toBe(false);
  expect(w.log.some((l) => l.includes("put-user-policy"))).toBe(true);
});
test("the wrong account stops before any write", () => {
  const w = world({ account: "111111111111" });
  expect(() => run(w)).toThrow(Abort);
  expect(w.log.some((l) => l.includes("create-access-key"))).toBe(false);
});
test("a user at 2 keys stops", () => {
  expect(() => run(world({ iamKeys: ["a", "b"] }))).toThrow(/2 keys/);
});
test("a refused Vault write deletes the key it just made", () => {
  const w = world({ iamKeys: ["AKIAGITHUB"], vaultWriteFails: true });
  expect(() => run(w)).toThrow(/deleted/);
  expect(w.iamKeys).toEqual(["AKIAGITHUB"]);
});
test("rotate-root refuses while the GitHub key still exists", () => {
  const w = world({ rootKey: "AKIANEW", iamKeys: ["AKIAGITHUB", "AKIANEW"] });
  expect(() => run(w, { rotateRoot: true })).toThrow(/free key slot/);
  expect(w.log.some((l) => l.includes("rotate-root"))).toBe(false);
});
test("rotate-root with Vault's key alone changes the key id", () => {
  const w = world({ rootKey: "AKIANEW", iamKeys: ["AKIANEW"] });
  const r = run(w, { rotateRoot: true });
  expect(r.code).toBe(0);
  expect(r.text).toContain("AKIANEW -> AKIAVAULTNEW");
});
test("the engine policy covers minting and rotation, on this user and account only", () => {
  const p = JSON.parse(selfRotatePolicy());
  expect(p.Statement[0].Resource).toBe(`arn:aws:iam::${ACCOUNT}:user/${USER}`);
  expect(p.Statement[0].Action).toContain("iam:GetUser");
  expect(p.Statement[1]).toEqual({ Effect: "Allow", Action: ["sts:GetFederationToken"], Resource: `arn:aws:sts::${ACCOUNT}:federated-user/*` });
});
