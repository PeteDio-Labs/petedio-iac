// The line protocol of Strata's picture reader (tools/vision/strata_vision.cpp):
//   start: "READY <n_embd> own"
//   stdin: "ENC <image> <out>" -> "OK <n_tokens> <nx> <ny> <ms>" | "ERR <message>", and "QUIT"
import { createHash } from "node:crypto";

export async function sha256File(path: string): Promise<string> {
  const h = createHash("sha256");
  for await (const chunk of Bun.file(path).stream()) h.update(chunk);
  return h.digest("hex");
}

export function flag(args: string[], name: string): string | undefined {
  const i = args.indexOf(name);
  return i >= 0 ? args[i + 1] : undefined;
}

export async function* lines(stream: ReadableStream<Uint8Array>): AsyncGenerator<string> {
  const dec = new TextDecoder();
  let buf = "";
  for await (const chunk of stream) {
    buf += dec.decode(chunk, { stream: true });
    let i: number;
    while ((i = buf.indexOf("\n")) >= 0) {
      yield buf.slice(0, i).replace(/\r$/, "");
      buf = buf.slice(i + 1);
    }
  }
}

/** One running strata-vision process. */
export class LocalReader {
  private out: AsyncGenerator<string>;
  private constructor(private proc: Bun.Subprocess<"pipe", "pipe", "inherit">, public nEmbd: number, out: AsyncGenerator<string>) {
    this.out = out;
  }

  static async start(exe: string[], args: string[], cwd?: string, timeoutMs = 300_000): Promise<LocalReader> {
    const proc = Bun.spawn([...exe, ...args], { stdin: "pipe", stdout: "pipe", stderr: "inherit", cwd });
    const out = lines(proc.stdout);
    let first = "";
    const timer = setTimeout(() => proc.kill(9), timeoutMs);
    for (let r = await out.next(); !r.done; r = await out.next()) {
      // Other lines may come first; Strata skips them too.
      if (/^(READY|ERR)\b/.test(r.value)) {
        first = r.value;
        break;
      }
    }
    clearTimeout(timer);
    const m = /^READY (\d+)/.exec(first);
    if (!m) {
      proc.kill();
      throw new Error(first.replace(/^ERR /, "") || "the picture reader stopped at start");
    }
    return new LocalReader(proc, Number(m[1]), out);
  }

  get alive(): boolean {
    return this.proc.exitCode === null && !this.proc.killed;
  }

  /** Returns the reader's own answer line. Both paths must hold no space. A silent reader is stopped. */
  async encode(image: string, outPath: string, timeoutMs = 300_000): Promise<string> {
    this.proc.stdin.write(`ENC ${image} ${outPath}\n`);
    await this.proc.stdin.flush();
    const timer = setTimeout(() => this.proc.kill(9), timeoutMs);
    const r = await this.out.next().finally(() => clearTimeout(timer));
    if (r.done) {
      this.proc.kill();
      throw new Error("the picture reader stopped");
    }
    return r.value;
  }

  close(): void {
    if (!this.alive) return;
    this.proc.stdin.write("QUIT\n");
    this.proc.stdin.end();
  }
}
