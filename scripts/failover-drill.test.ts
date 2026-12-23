import { expect, test } from "bun:test";
import { analyze, sideOf, verdict, type Sample } from "./failover-drill";

const s = (t: number, ok: boolean, side: string | null): Sample => ({ t, ok, side });

test("measures from first failure to first stable after answer", () => {
  const r = analyze(
    [s(0, true, "lab"), s(2000, true, "lab"), s(4000, false, null), s(6000, false, null),
     s(8000, true, "aws"), s(10000, true, "aws"), s(12000, true, "aws")],
    "lab", "aws",
  );
  expect(r.switchSeconds).toBe(4);
  expect(verdict(r).pass).toBe(true);
});

test("one stray after answer does not end the measurement", () => {
  const r = analyze(
    [s(0, true, "lab"), s(2000, false, null), s(4000, true, "aws"), s(6000, false, null),
     s(8000, true, "aws"), s(10000, true, "aws"), s(12000, true, "aws")],
    "lab", "aws",
  );
  expect(r.switchSeconds).toBe(6);
});

test("zero samples fail", () => {
  expect(verdict(analyze([], "lab", "aws")).pass).toBe(false);
});

test("never seeing the before side fails", () => {
  const r = analyze([s(0, true, "aws"), s(2000, true, "aws"), s(4000, true, "aws")], "lab", "aws");
  expect(verdict(r).pass).toBe(false);
});

test("no recovery fails", () => {
  const r = analyze([s(0, true, "lab"), s(2000, false, null), s(4000, false, null)], "lab", "aws");
  expect(verdict(r).line).toContain("no stable answer");
});

test("reads the side from a body field or a header", async () => {
  const body = () => new Response(JSON.stringify({ source: "aws" }), { headers: { "x-served-by": "lab" } });
  expect(await sideOf(body(), { field: "source" })).toBe("aws");
  expect(await sideOf(body(), { header: "x-served-by" })).toBe("lab");
  expect(await sideOf(new Response("<html>"), { field: "source" })).toBeNull();
});
