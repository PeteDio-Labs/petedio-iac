#!/usr/bin/env bun
// Upgrades the vendored Ansible collections in ansible/vendor/.
//
//   bun scripts/update-collections.ts check            # list newer releases, change nothing
//   bun scripts/update-collections.ts apply [--major]  # build them, rewrite the lock and sums
//   bun scripts/update-collections.ts sync <repo>      # give another repo the same copies
//
// A release must be MIN_AGE_DAYS old by its commit date. That filters fresh releases, but a
// hijacked tag can backdate the date, so review of the tag and commit is the guard there. A new
// major version is reported and left alone unless you pass --major. `apply` needs
// `ansible-galaxy` on PATH. The builds read github.com, never galaxy.ansible.com.
import { createHash } from "node:crypto";
import { copyFileSync, cpSync, existsSync, mkdtempSync, readdirSync, readFileSync, rmSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { join, resolve } from "node:path";

export const MIN_AGE_DAYS = 7;

export type Entry = { name: string; repo: string; version: string; commit: string };

export const fileName = (e: Pick<Entry, "name" | "version">) => `${e.name.replace(".", "-")}-${e.version}.tar.gz`;

const parts = (v: string) => v.split(".").map(Number);

export function compare(a: string, b: string): number {
  const [x, y] = [parts(a), parts(b)];
  for (let i = 0; i < 3; i++) if (x[i] !== y[i]) return x[i]! - y[i]!;
  return 0;
}

/** Stable releases newer than `current`, newest first, split at the major version. */
export function newer(tags: string[], current: string) {
  const all = tags.filter((t) => /^\d+\.\d+\.\d+$/.test(t) && compare(t, current) > 0).sort(compare).reverse();
  const major = parts(current)[0];
  return { same: all.filter((t) => parts(t)[0] === major), major: all.filter((t) => parts(t)[0] !== major) };
}

function run(cmd: string[], cwd?: string, env?: Record<string, string>): string {
  const p = Bun.spawnSync(cmd, { cwd, env: { ...process.env, ...env } });
  if (p.exitCode !== 0) throw new Error(`${cmd.join(" ")} failed: ${p.stderr.toString().trim()}`);
  return p.stdout.toString();
}

const url = (repo: string) => `https://github.com/ansible-collections/${repo}.git`;

function releaseTags(repo: string): string[] {
  const tags = run(["git", "ls-remote", "--tags", "--refs", url(repo)])
    .split("\n")
    .map((l) => l.split("refs/tags/")[1])
    .filter((t): t is string => !!t);
  if (tags.length === 0) throw new Error(`${repo}: read 0 tags`);
  return tags;
}

const vendorOf = (root: string) => join(root, "ansible", "vendor");
const readLock = (root: string): Entry[] => {
  const lock = JSON.parse(readFileSync(join(vendorOf(root), "collections.json"), "utf8")) as Entry[];
  if (lock.length === 0) throw new Error("collections.json lists 0 collections");
  return lock;
};

const digest = (path: string) => createHash("sha256").update(readFileSync(path)).digest("hex");

/** Stops before `save` can write a new sum for a copy that no longer matches its old one. */
function verifySums(root: string) {
  const vendor = vendorOf(root);
  for (const line of readFileSync(join(vendor, "SHA256SUMS"), "utf8").trim().split("\n")) {
    const [sum, file] = line.split(/\s+/);
    if (digest(join(vendor, file!)) !== sum) throw new Error(`${file} doesn't match SHA256SUMS`);
  }
}

/**
 * Runs `work` on a scratch copy of the vendor directory and requirements.yml. The copy replaces
 * the real files only when `work` returns, so a failed build or proof changes nothing.
 */
export function staged(root: string, work: (stage: string) => boolean) {
  const stage = mkdtempSync(join(tmpdir(), "stage-"));
  const req = join("ansible", "requirements.yml");
  try {
    cpSync(vendorOf(root), vendorOf(stage), { recursive: true });
    copyFileSync(join(root, req), join(stage, req));
    if (!work(stage)) return;
    rmSync(vendorOf(root), { recursive: true });
    cpSync(vendorOf(stage), vendorOf(root), { recursive: true });
    copyFileSync(join(stage, req), join(root, req));
  } finally {
    rmSync(stage, { recursive: true, force: true });
  }
}

/** Writes the lock and SHA256SUMS, and renames the changed files in requirements.yml. */
export function save(root: string, before: Entry[], after: Entry[]) {
  const vendor = vendorOf(root);
  const reqPath = join(root, "ansible", "requirements.yml");
  let req = readFileSync(reqPath, "utf8");
  for (const old of before) {
    const next = after.find((e) => e.name === old.name)!;
    if (fileName(next) === fileName(old)) continue;
    const line = `vendor/${fileName(old)}`;
    if (!req.includes(line)) throw new Error(`requirements.yml doesn't name ${line}`);
    req = req.replace(line, `vendor/${fileName(next)}`);
    rmSync(join(vendor, fileName(old)), { force: true });
  }
  writeFileSync(reqPath, req);
  writeFileSync(join(vendor, "collections.json"), `[\n${after.map((e) => `  ${JSON.stringify(e)}`).join(",\n")}\n]\n`);
  const sums = readdirSync(vendor)
    .filter((f) => f.endsWith(".tar.gz"))
    .sort()
    .map((f) => `${digest(join(vendor, f))}  ${f}`);
  writeFileSync(join(vendor, "SHA256SUMS"), `${sums.join("\n")}\n`);
}

/** Builds `version` into ansible/vendor, or returns null when the release is too young. */
function build(root: string, e: Entry, version: string): Entry | null {
  const dir = mkdtempSync(join(tmpdir(), "collection-"));
  try {
    run(["git", "clone", "-q", "--depth", "1", "--branch", version, url(e.repo), dir]);
    const age = (Date.now() / 1000 - Number(run(["git", "log", "-1", "--format=%ct"], dir))) / 86400;
    if (age < MIN_AGE_DAYS) return null;
    const commit = run(["git", "rev-parse", "HEAD"], dir).trim();
    run(["ansible-galaxy", "collection", "build", "--output-path", resolve(vendorOf(root)), "."], dir);
    const next = { ...e, version, commit };
    if (!existsSync(join(vendorOf(root), fileName(next)))) throw new Error(`the build of ${e.name} ${version} wrote no ${fileName(next)}`);
    return next;
  } finally {
    rmSync(dir, { recursive: true, force: true });
  }
}

/**
 * --offline fails on a dependency that isn't vendored, instead of fetching it. The empty search
 * path stops a collection already installed on this machine from satisfying that dependency.
 */
function proveOffline(root: string) {
  const out = mkdtempSync(join(tmpdir(), "collections-"));
  try {
    run(["ansible-galaxy", "collection", "install", "--offline", "-r", "requirements.yml", "-p", out], join(root, "ansible"), {
      ANSIBLE_COLLECTIONS_PATH: out,
      ANSIBLE_COLLECTIONS_SCAN_SYS_PATH: "False",
    });
  } finally {
    rmSync(out, { recursive: true, force: true });
  }
}

function update(root: string, write: boolean, allowMajor: boolean): boolean {
  if (write) verifySums(root);
  const before = readLock(root);
  let changed = 0;
  const after = before.map((e) => {
    const found = newer(releaseTags(e.repo), e.version);
    const wanted = allowMajor ? [...found.major, ...found.same] : found.same;
    if (!allowMajor && found.major[0]) console.log(`major   ${e.name} ${e.version} -> ${found.major[0]} (not applied; pass --major)`);
    if (!write) {
      if (wanted[0]) console.log(`newer   ${e.name} ${e.version} -> ${wanted[0]}`);
      if (wanted[0]) changed++;
      return e;
    }
    for (const v of wanted) {
      const next = build(root, e, v);
      if (next) {
        console.log(`updated ${e.name} ${e.version} -> ${v}`);
        changed++;
        return next;
      }
      console.log(`young   ${e.name} ${v} is under ${MIN_AGE_DAYS} days old`);
    }
    return e;
  });
  if (write && changed > 0) {
    save(root, before, after);
    proveOffline(root);
  }
  console.log(`read ${before.length} collections; ${write ? "updated" : "newer releases for"} ${changed}`);
  return write && changed > 0;
}

/**
 * Gives `target` the source repo's version of every collection its own lock lists. The work runs
 * on a scratch copy and must pass the offline proof, because `target` can vendor fewer
 * collections than the source and so miss a new dependency.
 */
export function sync(source: string, target: string, prove: (root: string) => void = proveOffline) {
  const from = readLock(source);
  const before = readLock(target);
  verifySums(source);
  const missing = before.filter((e) => !from.some((f) => f.name === e.name));
  if (missing[0]) throw new Error(`${missing[0].name} isn't in the source lock`);
  const after = before.map((e) => from.find((f) => f.name === e.name)!);
  staged(target, (stage) => {
    for (const e of after) copyFileSync(join(vendorOf(source), fileName(e)), join(vendorOf(stage), fileName(e)));
    save(stage, before, after);
    prove(stage);
    return true;
  });
  const changed = after.filter((e, i) => e.version !== before[i]!.version).length;
  console.log(`read ${before.length} collections in ${target}; updated ${changed}`);
}

if (import.meta.main) {
  const root = resolve(import.meta.dir, "..");
  const [cmd, ...rest] = process.argv.slice(2);
  if (cmd === "check") update(root, false, rest.includes("--major"));
  else if (cmd === "apply") staged(root, (stage) => update(stage, true, rest.includes("--major")));
  else if (cmd === "sync" && rest[0]) sync(root, resolve(rest[0]));
  else {
    console.error("usage: update-collections.ts check | apply [--major] | sync <repo>");
    process.exit(2);
  }
}
