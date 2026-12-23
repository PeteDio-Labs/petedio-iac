import { expect, test } from "bun:test";
import { check, declared, parseExempt, uncommented } from "./test-guest-coverage";

test("reads literal ids, CI workers and decoys", () => {
  const tf = `  vm_id = 224\n# vm_id = 9\nvariable "ci_worker_count" {\n  default     = 2\n}\n    "215" = { group = "dc" }\n`;
  expect(declared(tf)).toEqual([215, 224, 226, 227]);
});

test("fails an unmonitored guest, a stale exemption, and a commented-out monitor", () => {
  const m = uncommented("url: http://192.168.50.224:80/\n# url: http://192.168.50.225/\n  - name: decoy-dc-215");
  expect(check([215, 224], m, new Map())).toEqual([]);
  expect(check([225], m, new Map()).length).toBe(1);
  expect(check([22], m, new Map()).length).toBe(1);
  expect(check([224], m, parseExempt("224 why\n300 gone")).length).toBe(2);
});
