import { expect, test } from "bun:test";
import { createHash } from "node:crypto";
import { mkdirSync, mkdtempSync, readdirSync, readFileSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { type Entry, fileName, newer, staged, sync } from "./update-collections";

const entry = (version: string): Entry => ({ name: "community.general", repo: "community.general", version, commit: version });

test("newer keeps stable releases and splits majors", () => {
  expect(newer(["13.9.0", "14.1.0", "14.10.0", "14.2.0", "15.0.0", "15.0.0-beta1"], "14.1.0")).toEqual({
    same: ["14.10.0", "14.2.0"],
    major: ["15.0.0"],
  });
});

function repo(version: string) {
  const root = mkdtempSync(join(tmpdir(), "repo-"));
  const vendor = join(root, "ansible", "vendor");
  mkdirSync(vendor, { recursive: true });
  writeFileSync(join(vendor, fileName(entry(version))), version);
  writeFileSync(join(vendor, "collections.json"), JSON.stringify([entry(version)]));
  writeFileSync(join(root, "ansible", "requirements.yml"), `collections:\n  - name: vendor/${fileName(entry(version))}\n    type: file\n`);
  const sum = createHash("sha256").update(version).digest("hex");
  writeFileSync(join(vendor, "SHA256SUMS"), `${sum}  ${fileName(entry(version))}\n`);
  return { root, vendor };
}

test("sync copies the source version and drops the old file", () => {
  const source = repo("14.2.0");
  const target = repo("14.1.0");
  sync(source.root, target.root, () => {});
  expect(readdirSync(target.vendor).filter((f) => f.endsWith(".tar.gz"))).toEqual(["community-general-14.2.0.tar.gz"]);
  expect(readFileSync(join(target.root, "ansible", "requirements.yml"), "utf8")).toContain("vendor/community-general-14.2.0.tar.gz");
  expect(readFileSync(join(target.vendor, "SHA256SUMS"), "utf8")).toContain("  community-general-14.2.0.tar.gz");
});

test("a failure partway leaves the real tree untouched", () => {
  const { root, vendor } = repo("14.1.0");
  const before = readdirSync(vendor).sort();
  expect(() =>
    staged(root, (stage) => {
      writeFileSync(join(stage, "ansible", "vendor", "half-built.tar.gz"), "x");
      throw new Error("build failed");
    }),
  ).toThrow("build failed");
  expect(readdirSync(vendor).sort()).toEqual(before);
});

test("sync refuses a source copy that doesn't match its sum", () => {
  const source = repo("14.2.0");
  writeFileSync(join(source.vendor, fileName(entry("14.2.0"))), "damaged");
  expect(() => sync(source.root, repo("14.1.0").root)).toThrow("doesn't match SHA256SUMS");
});

test("sync leaves the target untouched when the offline proof fails", () => {
  const source = repo("14.2.0");
  const { root, vendor } = repo("14.1.0");
  const requirements = join(root, "ansible", "requirements.yml");
  const before = [readdirSync(vendor).sort(), readFileSync(requirements, "utf8")];
  expect(() =>
    sync(source.root, root, () => {
      throw new Error("missing dependency");
    }),
  ).toThrow("missing dependency");
  expect([readdirSync(vendor).sort(), readFileSync(requirements, "utf8")]).toEqual(before);
});
