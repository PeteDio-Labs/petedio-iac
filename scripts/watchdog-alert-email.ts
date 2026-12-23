#!/usr/bin/env bun
// watchdog-alert-email.ts — set budget_alert_emails in Vault to the address the off-site watchdog
// mails today (PET-998). The CI plan then matches the last hand apply, and nobody types an address.
//
// It reads the email subscriptions of the petedio-watchdog-alarms SNS topic with your AWS profile,
// compares them with kv/services/aws-ci/offsite-watchdog-apply, and writes only with --apply.
// The write is check-and-set and is read back. No address reaches argv or the screen.
//
//   AWS_PROFILE=<read-capable profile> VAULT_TOKEN=<tagged token> \
//     VAULT_CACERT=environments/homelab/vault-ca.crt bun scripts/watchdog-alert-email.ts [--apply]

const KV = "kv/services/aws-ci/offsite-watchdog-apply";
const FIELD = "budget_alert_emails";
const REGION = "us-east-2";
const TOPIC = "petedio-watchdog-alarms";

function die(message: string): never {
  console.error(`ABORT: ${message}`);
  process.exit(1);
}

function run(cmd: string[], stdin?: string): string {
  const r = Bun.spawnSync(cmd, {
    stdin: stdin === undefined ? "ignore" : Buffer.from(stdin),
    env: process.env,
  });
  // The tool's output can name an address, so a failure prints only the command's first words.
  if (r.exitCode !== 0) die(`${cmd.slice(0, 3).join(" ")} failed (exit ${r.exitCode}).`);
  return r.stdout.toString();
}

const sorted = (list: string[]) => JSON.stringify([...new Set(list)].sort());

const args = process.argv.slice(2);
if (args.some((a) => a !== "--apply")) die("usage: watchdog-alert-email.ts [--apply]");
const apply = args.includes("--apply");
if (!process.env.VAULT_TOKEN) die("set VAULT_TOKEN to a tagged token first.");

const account = run(["aws", "sts", "get-caller-identity", "--query", "Account", "--output", "text"]).trim();
if (account !== "847547470418") die("the AWS profile is for another account.");
const subs = JSON.parse(
  run([
    "aws", "sns", "list-subscriptions-by-topic", "--region", REGION,
    "--topic-arn", `arn:aws:sns:${REGION}:${account}:${TOPIC}`, "--output", "json",
  ]),
).Subscriptions as { Protocol: string; Endpoint: string }[];
const live = subs.filter((s) => s.Protocol === "email").map((s) => s.Endpoint);
console.log(`read ${subs.length} subscription(s) on ${TOPIC}, ${live.length} by email`);
if (live.length === 0) die("the topic has no email subscription, so there is no address to keep.");

const current = JSON.parse(run(["vault", "kv", "get", "-format=json", KV])).data;
const version: number = current.metadata.version;
const stored: string[] = JSON.parse(current.data[FIELD] ?? "[]");
console.log(`read ${KV} version ${version}: ${stored.length} address(es)`);

if (sorted(stored) === sorted(live)) {
  console.log("match: Vault already holds the address the watchdog mails. Nothing to do.");
  process.exit(0);
}
if (!apply) {
  console.log("differ: dry run, pass --apply to write the live address(es) to Vault.");
  process.exit(0);
}

run(["vault", "kv", "patch", `-cas=${version}`, KV, `${FIELD}=-`], sorted(live));
const after = run(["vault", "kv", "get", `-field=${FIELD}`, KV]).trim();
if (sorted(JSON.parse(after)) !== sorted(live)) die("read-back does not match.");
console.log(`wrote ${live.length} address(es) to ${KV} and read them back (values not shown).`);
