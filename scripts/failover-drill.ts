#!/usr/bin/env bun
// Failover drill (PET-933). Polls a URL while you take one side down, then prints how long the
// switch took, measured from the first failed or changed answer to the first stable answer from
// the other side. It changes nothing: you cause the outage, this reads it.
//
//   DRILL_BEARER=<viewer JWT> bun scripts/failover-drill.ts \
//     --url https://dash.failover.pdlab.dev/api/dashboard \
//     --side-field source --expect-before lab --expect-after aws --duration 300
//
// The side is read from a JSON body field (--side-field) or a response header (--side-header).
// The dashboard API names it in `source`. A sign-in token comes from DRILL_BEARER, never argv.
//
// Exit 1 when the run read no answers, never saw the "before" side, or never reached a stable
// "after" side. A run that examined nothing must not read as a pass.

export type Sample = { t: number; ok: boolean; side: string | null };

export type Result = {
  examined: number;
  failures: number;
  sawBefore: boolean;
  outageStart: number | null;
  recoveredAt: number | null;
  switchSeconds: number | null;
};

// `stable` answers in a row from the `after` side count as recovered, so one lucky answer from a
// cached edge does not end the measurement early.
export function analyze(samples: Sample[], before: string, after: string, stable = 3): Result {
  let sawBefore = false;
  let outageStart: number | null = null;
  let recoveredAt: number | null = null;
  let run = 0;
  let runStart = 0;
  let failures = 0;
  for (const s of samples) {
    if (!s.ok) failures++;
    if (s.ok && s.side === before) {
      if (outageStart === null) sawBefore = true;
      else if (recoveredAt === null) run = 0;
      continue;
    }
    if (!sawBefore) continue;
    if (outageStart === null) outageStart = s.t;
    if (recoveredAt !== null) continue;
    if (s.ok && s.side === after) {
      if (run === 0) runStart = s.t;
      run++;
      if (run >= stable) recoveredAt = runStart;
    } else {
      run = 0;
    }
  }
  const switchSeconds =
    outageStart !== null && recoveredAt !== null ? (recoveredAt - outageStart) / 1000 : null;
  return { examined: samples.length, failures, sawBefore, outageStart, recoveredAt, switchSeconds };
}

export function verdict(r: Result): { pass: boolean; line: string } {
  const read = `read ${r.examined} answers, ${r.failures} failed`;
  if (r.examined === 0) return { pass: false, line: `FAIL: ${read}; examined nothing` };
  if (!r.sawBefore) return { pass: false, line: `FAIL: ${read}; never saw the before side` };
  if (r.outageStart === null) return { pass: false, line: `FAIL: ${read}; no outage seen` };
  if (r.switchSeconds === null) return { pass: false, line: `FAIL: ${read}; no stable answer from the after side` };
  return { pass: true, line: `PASS: ${read}; switched in ${r.switchSeconds.toFixed(1)} s` };
}

export type SideFrom = { header: string } | { field: string };

export async function sideOf(res: Response, from: SideFrom): Promise<string | null> {
  if ("header" in from) return res.headers.get(from.header);
  try {
    const body = (await res.json()) as Record<string, unknown> | null;
    const v = body?.[from.field];
    return typeof v === "string" ? v : null;
  } catch {
    return null;
  }
}

async function probe(url: string, from: SideFrom, timeoutMs: number, bearer?: string): Promise<Sample> {
  const t = Date.now();
  try {
    const res = await fetch(url, {
      signal: AbortSignal.timeout(timeoutMs),
      redirect: "manual",
      headers: bearer ? { authorization: `Bearer ${bearer}` } : {},
    });
    const side = await sideOf(res, from);
    // A 200 that names no side proves nothing about which copy answered.
    return { t, ok: res.status === 200 && side !== null, side };
  } catch {
    return { t, ok: false, side: null };
  }
}

function arg(name: string, fallback?: string): string {
  const i = process.argv.indexOf(`--${name}`);
  const v = i >= 0 ? process.argv[i + 1] : fallback;
  if (v === undefined) {
    console.error(`missing --${name}`);
    process.exit(2);
  }
  return v;
}

if (import.meta.main) {
  const url = arg("url");
  const from: SideFrom = process.argv.includes("--side-header")
    ? { header: arg("side-header") }
    : { field: arg("side-field", "source") };
  const bearer = process.env.DRILL_BEARER;
  const before = arg("expect-before");
  const after = arg("expect-after");
  const duration = Number(arg("duration", "300"));
  const every = Number(arg("every", "2"));
  const samples: Sample[] = [];
  const end = Date.now() + duration * 1000;
  while (Date.now() < end) {
    samples.push(await probe(url, from, 5000, bearer));
    await Bun.sleep(every * 1000);
  }
  const { pass, line } = verdict(analyze(samples, before, after));
  console.log(line);
  process.exit(pass ? 0 : 1);
}
