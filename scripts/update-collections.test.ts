import { expect, test } from "bun:test";
import { mkdirSync, mkdtempSync, readdirSync, readFileSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { type Entry, fileName, newer, sync } from "./update-collections";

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
  return { root, vendor };
}

test("sync copies the source version and drops the old file", () => {
  const source = repo("14.2.0");
  const target = repo("14.1.0");
  sync(source.root, target.root);
  expect(readdirSync(target.vendor).filter((f) => f.endsWith(".tar.gz"))).toEqual(["community-general-14.2.0.tar.gz"]);
  expect(readFileSync(join(target.root, "ansible", "requirements.yml"), "utf8")).toContain("vendor/community-general-14.2.0.tar.gz");
  expect(readFileSync(join(target.vendor, "SHA256SUMS"), "utf8")).toContain("  community-general-14.2.0.tar.gz");
});
