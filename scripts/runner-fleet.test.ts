import { expect, test } from "bun:test";
import { countFrom, names, startupInventory, surplus } from "./runner-fleet";

const runner = (name: string) => ({ id: 1, name, status: "online", busy: false });

test("count maps to the .226 block", () => {
  expect(names(0)).toEqual([]);
  expect(names(3)).toEqual(["ci-worker-226", "ci-worker-227", "ci-worker-228"]);
  expect(() => names(5)).toThrow();
  expect(() => names(Number("x"))).toThrow();
});

test("down never selects a runner that is not a bulk worker", () => {
  const all = ["runner-232", "runner-233", "pete-pi-1", "runner-write-250", "ci-worker-226", "ci-worker-227"].map(runner);
  expect(surplus(all, 1).map((r) => r.name)).toEqual(["ci-worker-227"]);
  expect(surplus(all, 0).map((r) => r.name)).toEqual(["ci-worker-226", "ci-worker-227"]);
});

test("the count comes from the Terraform default", async () => {
  const tf = await Bun.file(`${import.meta.dir}/../environments/homelab/ci-workers.tf`).text();
  expect(names(countFrom(tf)).length).toBe(countFrom(tf));
  expect(() => countFrom("")).toThrow();
});

test("the startup inventory is always a host list", () => {
  expect(startupInventory(names(3))).toBe("ci-worker-226,ci-worker-227,ci-worker-228,");
  expect(startupInventory(names(1))).toBe("ci-worker-226,");
});
