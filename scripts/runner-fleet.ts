#!/usr/bin/env bun
// Bring the bulk CI runners (PET-692) in line with the `ci_worker_count` default in
// environments/homelab/ci-workers.tf.
//
//   bun scripts/runner-fleet.ts status           read only: what GitHub lists
//   bun scripts/runner-fleet.ts up               register every counted worker
//   bun scripts/runner-fleet.ts down --keep N    unregister every worker above the first N
//
// Run it from a machine with `gh` (admin:org), the Ansible key and the node key.
// `down` refuses a busy runner and needs no SSH, so it also clears a destroyed worker.
import { mkdtempSync, rmSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { $ } from "bun";

const ORG = "PeteDio-Labs";
const FIRST = 226;
const MAX = 4;
const NODE = "192.168.50.10"; // pve03
const root = join(import.meta.dir, "..");

export type Runner = { id: number; name: string; status: string; busy: boolean };

export const names = (count: number): string[] => {
  if (!Number.isInteger(count) || count < 0 || count > MAX) throw new Error(`count must be 0 to ${MAX}, got ${count}`);
  return Array.from({ length: count }, (_, i) => `ci-worker-${FIRST + i}`);
};

// A trailing comma makes ansible read the value as a host list, even with one name.
export const startupInventory = (wanted: string[]): string => `${wanted.join(",")},`;

export const countFrom = (tf: string): number => {
  const found = tf.match(/variable "ci_worker_count" \{[\s\S]*?\n\s*default\s*=\s*(\d+)/);
  if (!found) throw new Error("no ci_worker_count default in ci-workers.tf");
  return Number(found[1]);
};

export const surplus = (runners: Runner[], keep: number): Runner[] => {
  const wanted = new Set(names(keep));
  return runners.filter((r) => /^ci-worker-\d+$/.test(r.name) && !wanted.has(r.name));
};

const list = async (): Promise<Runner[]> => {
  const body = await $`gh api orgs/${ORG}/actions/runners?per_page=100`.json();
  if (!Array.isArray(body.runners) || body.runners.length === 0) throw new Error("GitHub listed no runners: refusing to act on an empty read");
  return body.runners;
};

const up = async (count: number) => {
  const wanted = names(count);
  if (wanted.length === 0) return console.log("count is 0: nothing to register");
  const ssh = ["-i", `${process.env.HOME}/.ssh/id_ed25519_proxmox_pedro`, `root@${NODE}`];
  const ansible = join(root, "ansible");

  // Docker needs nesting and keyctl, which only root@pam can set and only a restart applies.
  for (const name of wanted) {
    const id = name.replace("ci-worker-", "");
    const config = await $`ssh ${ssh} pct config ${id}`.text(); // fails if the guest does not exist yet
    if (/^features:.*keyctl=1/m.test(config) && /^features:.*nesting=1/m.test(config)) continue;
    await $`ssh ${ssh} pct set ${id} --features nesting=1,keyctl=1`;
    await $`ssh ${ssh} pct reboot ${id}`;
    await $`ssh-keygen -R ${`192.168.50.${id}`}`.nothrow().quiet();
  }

  const { token } = await $`gh api -X POST orgs/${ORG}/actions/runners/registration-token`.json();
  const dir = mkdtempSync(join(tmpdir(), "fleet-"));
  try {
    const vars = join(dir, "vars.json");
    writeFileSync(vars, JSON.stringify({ ci_worker_names: wanted, github_runner_reg_token: token }), { mode: 0o600 });
    // --limit keeps runner-232 and runner-233 out: the workers join their `runner` group.
    // The second -i names the workers at startup: ansible refuses a --limit that matches nothing,
    // and add_host runs too late for that check.
    await $`ansible-playbook playbooks/services/configure-ci-workers.yml -i inventory/ -i ${startupInventory(wanted)} --limit ${"localhost,ci-worker-*"} -e ${`@${vars}`}`.cwd(ansible);
  } finally {
    rmSync(dir, { recursive: true, force: true });
  }

  const online = (await list()).filter((r) => wanted.includes(r.name) && r.status === "online");
  console.log(`${online.length} of ${wanted.length} workers online`);
  if (online.length !== wanted.length) process.exit(1);
};

const down = async (keep: number) => {
  const runners = await list();
  const gone = surplus(runners, keep);
  const busy = gone.filter((r) => r.busy);
  if (busy.length) throw new Error(`busy, try again when idle: ${busy.map((r) => r.name).join(", ")}`);
  for (const r of gone) await $`gh api -X DELETE orgs/${ORG}/actions/runners/${r.id}`.quiet();
  console.log(`read ${runners.length} runners, unregistered ${gone.length}: ${gone.map((r) => r.name).join(", ") || "none"}`);
};

if (import.meta.main) {
  const [command, flag, value] = process.argv.slice(2);
  const count = countFrom(await Bun.file(join(root, "environments/homelab/ci-workers.tf")).text());
  if (command === "status") {
    const runners = await list();
    console.log(`count ${count}, ${runners.length} runners listed`);
    for (const r of runners) console.log(`${r.name} ${r.status}${r.busy ? " busy" : ""}`);
  } else if (command === "up") {
    await up(count);
  } else if (command === "down" && flag === "--keep" && value !== undefined) {
    await down(Number(value));
  } else {
    console.error("usage: runner-fleet.ts status | up | down --keep N");
    process.exit(2);
  }
}
