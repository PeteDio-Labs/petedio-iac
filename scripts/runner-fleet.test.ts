import { expect, test } from "bun:test";
import { countFrom, names, surplus } from "./runner-fleet";

const runner = (name: string) => ({ id: 1, name, status: "online", busy: false });

test("count maps to the .225 block", () => {
  expect(names(0)).toEqual([]);
  expect(names(3)).toEqual(["ci-worker-225", "ci-worker-226", "ci-worker-227"]);
  expect(() => names(6)).toThrow();
  expect(() => names(Number("x"))).toThrow();
});

test("down never selects a runner that is not a bulk worker", () => {
  const all = ["runner-232", "runner-233", "pete-pi-1", "runner-write-250", "ci-worker-225", "ci-worker-226"].map(runner);
  expect(surplus(all, 1).map((r) => r.name)).toEqual(["ci-worker-226"]);
  expect(surplus(all, 0).map((r) => r.name)).toEqual(["ci-worker-225", "ci-worker-226"]);
});

test("the count comes from the Terraform default", async () => {
  const tf = await Bun.file(`${import.meta.dir}/../environments/homelab/ci-workers.tf`).text();
  expect(countFrom(tf)).toBe(0);
  expect(() => countFrom("")).toThrow();
});
