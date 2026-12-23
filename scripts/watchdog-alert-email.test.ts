import { expect, test } from "bun:test";
import { chmodSync, mkdtempSync, readFileSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";

const script = join(import.meta.dir, "watchdog-alert-email.ts");
const LIVE = "live@example.test";

function setup(stored: string) {
  const dir = mkdtempSync(join(tmpdir(), "wae-"));
  const vaultFile = join(dir, "value");
  writeFileSync(vaultFile, JSON.stringify([stored]));
  const fake = (name: string, body: string) => {
    writeFileSync(join(dir, name), `#!/usr/bin/env bash\n${body}\n`);
    chmodSync(join(dir, name), 0o755);
  };
  fake("aws", `case "$1" in sts) echo 847547470418 ;; *) echo '{"Subscriptions":[{"Protocol":"email","Endpoint":"${LIVE}"}]}' ;; esac`);
  fake(
    "vault",
    `case "$2" in
  patch) cat > '${vaultFile}' ;;
  get) case "$3" in
    -format=json) v="$(sed 's/"/\\\\"/g' '${vaultFile}')"; printf '{"data":{"metadata":{"version":3},"data":{"budget_alert_emails":"%s"}}}' "$v" ;;
    *) cat '${vaultFile}' ;;
  esac ;;
esac`,
  );
  const run = (...args: string[]) => {
    const r = Bun.spawnSync([process.execPath, script, ...args], {
      env: { PATH: `${dir}:${process.env.PATH}`, VAULT_TOKEN: "t" },
    });
    return { code: r.exitCode, out: r.stdout.toString() + r.stderr.toString() };
  };
  return { run, value: () => readFileSync(vaultFile, "utf8") };
}

test("a dry run reports the difference and writes nothing", () => {
  const s = setup("old@example.test");
  const r = s.run();
  expect(r.code).toBe(0);
  expect(r.out).toContain("differ:");
  expect(s.value()).toContain("old@example.test");
});

test("--apply writes the live address and never prints it", () => {
  const s = setup("old@example.test");
  const r = s.run("--apply");
  expect(r.code).toBe(0);
  expect(s.value()).toBe(JSON.stringify([LIVE]));
  expect(r.out).not.toContain("@example.test");
});

test("a matching value is left alone", () => {
  const r = setup(LIVE).run("--apply");
  expect(r.code).toBe(0);
  expect(r.out).toContain("match:");
});
