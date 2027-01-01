// Runs on the machine that looks at pictures. It keeps one strata-vision process and serves it over the LAN.
//   bun serve.ts --exe ./strata-vision --mmproj <file> --gpu --max-tokens 1024 --idle-s 120 --host <ip> --only <caller ip>
// A caller needs VISION_TOKEN when it is set. Without it, --only must list the addresses that may call.
// The reader holds the graphics card only while pictures arrive: it stops after --idle-s seconds without one.
// --hold-url names a JSON read. While it says "all": true (render mode), pictures are refused and the reader stops.
import { mkdtemp, rm } from "node:fs/promises";
import { tmpdir } from "node:os";
import { join, resolve } from "node:path";
import { createHash, timingSafeEqual } from "node:crypto";
import { flag, LocalReader, sha256File } from "./lib";

const argv = Bun.argv.slice(2);
const token = process.env.VISION_TOKEN ?? "";
const absolute = (p?: string) => (p ? resolve(p) : undefined);
const exe = absolute(flag(argv, "--exe"));
const mmproj = absolute(flag(argv, "--mmproj"));
const encodeMs = Number(process.env.VISION_ENCODE_MS ?? 50_000); // under the caller's 60 s
const only = (flag(argv, "--only") ?? "").split(",").filter(Boolean);
if ((token && token.length < 16) || (!token && !only.length) || !exe || !mmproj) {
  console.error("vision-split: need --exe, --mmproj, and VISION_TOKEN (16+ characters) or --only <ip,...>");
  process.exit(2);
}
const readerArgs = ["--mmproj", mmproj];
for (const f of ["--max-tokens", "--min-tokens", "--threads"]) {
  const v = flag(argv, f);
  if (v) readerArgs.push(f, v);
}
const gpuArgs = argv.includes("--gpu") ? [...readerArgs, "--gpu"] : readerArgs;
const idleMs = Number(flag(argv, "--idle-s") ?? 0) * 1000; // 0: never stop
const startMs = Number(process.env.VISION_START_MS ?? 30_000);

const dir = await mkdtemp(join(tmpdir(), "vision-split-"));
const mmprojSha = await sha256File(mmproj);
// One start on the processor learns the embedding width, so starting the service never touches the card.
const probe = await LocalReader.start([exe], readerArgs, dir);
const nEmbd = probe.nEmbd;
probe.close();
let reader: LocalReader | null = null;
let idle: ReturnType<typeof setTimeout> | undefined;
let queue: Promise<unknown> = Promise.resolve();
let count = 0;

const holdUrl = flag(argv, "--hold-url");
/** No answer means not held: the holder may not be installed. */
async function held(): Promise<boolean> {
  if (!holdUrl) return false;
  try {
    const res = await fetch(holdUrl, { signal: AbortSignal.timeout(1000) });
    return ((await res.json()) as { all?: boolean }).all === true;
  } catch {
    return false;
  }
}

function stop(why: string): void {
  if (!reader) return;
  reader.close();
  reader = null;
  console.log(`${why}: the picture reader is stopped`);
}

const digest = (s: string) => createHash("sha256").update(s).digest();
const bearer = (req: Request) => !token || timingSafeEqual(digest(req.headers.get("authorization") ?? ""), digest(`Bearer ${token}`));
const listed = (ip: string) => !only.length || only.includes(ip.replace(/^::ffff:/, ""));

async function encode(data: Uint8Array): Promise<Response> {
  if (await held()) {
    stop("render mode");
    return new Response("render mode holds the card", { status: 503 });
  }
  clearTimeout(idle);
  if (!reader?.alive) reader = await LocalReader.start([exe!], gpuArgs, dir, startMs);
  const n = ++count;
  const img = join(dir, `${n}.img`);
  const out = join(dir, `${n}.sve`);
  try {
    await Bun.write(img, data);
    const answer = await reader.encode(`${n}.img`, `${n}.sve`, encodeMs);
    if (!answer.startsWith("OK ")) return new Response(answer.replace(/^ERR /, ""), { status: 422 });
    console.log(`picture ${n}: ${data.byteLength} bytes in, ${answer}`);
    return new Response(await Bun.file(out).bytes(), { headers: { "x-vision-answer": answer } });
  } finally {
    await rm(img, { force: true });
    await rm(out, { force: true });
    if (idleMs) {
      idle = setTimeout(() => stop("idle"), idleMs);
    }
  }
}

const server = Bun.serve({
  hostname: flag(argv, "--host") ?? "127.0.0.1",
  port: Number(flag(argv, "--port") ?? 8790),
  maxRequestBodySize: 32 << 20,
  idleTimeout: 255,
  async fetch(req) {
    const ip = server.requestIP(req)?.address ?? "";
    if (!listed(ip)) return new Response("forbidden", { status: 403 });
    if (!bearer(req)) return new Response("unauthorized", { status: 401 });
    const path = new URL(req.url).pathname;
    if (path === "/ready") {
      return Response.json({ nEmbd, loaded: reader?.alive ?? false, mmprojSha, maxTokens: flag(argv, "--max-tokens") ?? null, minTokens: flag(argv, "--min-tokens") ?? null });
    }
    if (path === "/encode" && req.method === "POST") {
      const data = new Uint8Array(await req.arrayBuffer());
      const next = queue.then(() => encode(data));
      queue = next.catch(() => {});
      return next.catch((e) => new Response(`reader failed: ${e.message}`, { status: 503 }));
    }
    return new Response("not found", { status: 404 });
  },
});
console.log(`vision-split: serving on ${server.hostname}:${server.port}, projector ${mmprojSha.slice(0, 12)}`);

if (holdUrl) {
  // Free the card when render mode starts, not only at the next picture. The queue keeps this off a running encode.
  setInterval(async () => {
    if (reader && (await held())) queue = queue.then(() => stop("render mode"));
  }, Number(process.env.VISION_HOLD_MS ?? 5_000));
}
