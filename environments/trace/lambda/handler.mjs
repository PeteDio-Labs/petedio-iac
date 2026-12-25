// The public trace view's AWS side (PET-806): three handlers in one zip.
//   ingest   POST /ingest  takes a signed batch of traces from the Lab and stores it
//   read     GET /traces   serves the public list
//   finding  EventBridge   sends a GuardDuty finding to the Discord DM
// The public schema is a closed list. A field that is not named here is refused at ingest and is
// never copied into a response, so a question, an answer, an argument or an error cannot leave.
import { createHmac, timingSafeEqual } from 'node:crypto';

export const SKEW_SECONDS = 300;
export const MAX_BODY = 64 * 1024;
export const MAX_BATCH = 100;
export const MAX_STEPS = 32;
export const TTL_DAYS = 30;
export const PAGE = 100;
export const LOOKBACK_DAYS = 7;

const SURFACES = new Set(['mcp', 'ask']);
const TOOL = /^[a-z]+(_[a-z]+){0,5}$/; // a tool name; no digits, dots or hyphens, so no address or host name with a number
const HOUR = /^\d{4}-\d{2}-\d{2}T\d{2}:00:00Z$/;
const ID = /^[0-9a-f]{16}$/;
const int = (v, max) => Number.isInteger(v) && v >= 0 && v <= max;
const only = (o, keys) => o !== null && typeof o === 'object' && !Array.isArray(o) && Object.keys(o).every((k) => keys.includes(k));

/** The trace as it may be stored and shown, or null when anything in it is outside the schema. */
export function clean(t) {
  if (!only(t, ['id', 'at', 'surface', 'steps', 'turns', 'tokensIn', 'tokensOut', 'incomplete'])) return null;
  if (!ID.test(t.id) || !HOUR.test(t.at) || Number.isNaN(Date.parse(t.at)) || !SURFACES.has(t.surface)) return null;
  if (!Array.isArray(t.steps) || t.steps.length > MAX_STEPS) return null;
  const steps = [];
  for (const s of t.steps) {
    if (!only(s, ['tool', 'ok', 'ms']) || typeof s.tool !== 'string' || s.tool.length > 40 || !TOOL.test(s.tool)) return null;
    if (typeof s.ok !== 'boolean' || (s.ms !== undefined && !int(s.ms, 600_000))) return null;
    steps.push({ tool: s.tool, ok: s.ok, ...(s.ms !== undefined && { ms: s.ms }) });
  }
  const out = { id: t.id, at: t.at, surface: t.surface, steps };
  for (const [k, max] of [['turns', 64], ['tokensIn', 10_000_000], ['tokensOut', 10_000_000]]) {
    if (t[k] === undefined) continue;
    if (!int(t[k], max)) return null;
    out[k] = t[k];
  }
  if (t.incomplete !== undefined) {
    if (typeof t.incomplete !== 'boolean') return null;
    out.incomplete = t.incomplete;
  }
  return out;
}

export const sign = (secret, ts, body) => createHmac('sha256', secret).update(`${ts}.${body}`).digest('hex');

export function verified(secret, headers, body, nowMs) {
  const ts = headers['x-trace-ts'];
  const sig = headers['x-trace-sig'];
  if (!secret || !/^\d{1,12}$/.test(ts ?? '') || !/^[0-9a-f]{64}$/.test(sig ?? '')) return false;
  if (Math.abs(nowMs / 1000 - Number(ts)) > SKEW_SECONDS) return false;
  return timingSafeEqual(Buffer.from(sig, 'hex'), Buffer.from(sign(secret, ts, body), 'hex'));
}

const reply = (status, body, headers = {}) => ({ statusCode: status, headers: { 'content-type': 'application/json', ...headers }, body: JSON.stringify(body) });
const day = (ms) => new Date(ms).toISOString().slice(0, 10);

export function makeIngest({ secret, put, now = Date.now }) {
  return async (event) => {
    const body = event.isBase64Encoded ? Buffer.from(event.body ?? '', 'base64').toString('utf8') : (event.body ?? '');
    if (body.length > MAX_BODY) return reply(413, { error: 'too large' });
    if (!verified(await secret(), event.headers ?? {}, body, now())) return reply(401, { error: 'unauthorized' });
    let batch;
    try {
      batch = JSON.parse(body).traces;
    } catch {
      return reply(400, { error: 'body is not JSON' });
    }
    if (!Array.isArray(batch) || batch.length === 0 || batch.length > MAX_BATCH) return reply(400, { error: `traces must hold 1 to ${MAX_BATCH} items` });
    const traces = batch.map(clean);
    const refused = traces.filter((t) => t === null).length;
    // All or nothing: a bad item means the publisher and this schema disagree, and it must fail loudly.
    if (refused) return reply(400, { error: 'outside the schema', refused, received: batch.length });
    for (const t of traces) await put({ pk: `day#${t.at.slice(0, 10)}`, sk: `${t.at}#${t.id}`, trace: t, expires: Math.floor(now() / 1000) + TTL_DAYS * 86400 });
    return reply(200, { stored: traces.length });
  };
}

export function makeRead({ query, delayHours, open, now = Date.now }) {
  return async () => {
    if (open !== true) return reply(404, { error: 'not found' });
    // The delay keeps the page from showing when Pedro is working right now.
    const newest = now() - delayHours * 3_600_000;
    const before = new Date(newest).toISOString().slice(0, 13) + ':00:00Z';
    const traces = [];
    let days = 0;
    for (; days < LOOKBACK_DAYS && traces.length < PAGE; days++) {
      const items = await query({ pk: `day#${day(newest - days * 86_400_000)}`, before: `${before}#~`, limit: PAGE - traces.length });
      for (const i of items) {
        const t = clean(i.trace);
        if (t) traces.push(t);
      }
    }
    return reply(200, { traces, daysRead: days, delayHours }, { 'cache-control': 'public, max-age=300', 'access-control-allow-origin': '*' });
  };
}

export function findingText(event) {
  const d = event.detail ?? {};
  const level = d.severity >= 7 ? 'HIGH' : 'MEDIUM';
  return `AWS GuardDuty ${level} (${d.severity}): ${String(d.type ?? 'unknown type').slice(0, 120)} in ${event.region ?? 'unknown region'}. Seen ${d.service?.count ?? 1} time(s). Open the GuardDuty console to read it.`;
}

export function makeFinding({ target, send = fetch }) {
  return async (event) => {
    const { token, channel } = await target();
    const res = await send(`https://discord.com/api/v10/channels/${channel}/messages`, {
      method: 'POST',
      headers: { authorization: `Bot ${token}`, 'content-type': 'application/json', 'user-agent': 'DiscordBot (https://github.com/PeteDio-Labs/petedio-iac, 1)' },
      body: JSON.stringify({ content: findingText(event), allowed_mentions: { parse: [] } }),
    });
    // A throw makes EventBridge retry, and the Lambda error metric shows it.
    if (!res.ok) throw new Error(`Discord answered ${res.status}`);
    return { sent: true };
  };
}

// ---- Lambda wiring. The AWS SDK ships with the Node runtime, so tests never import it. ----

async function param(name) {
  const { SSMClient, GetParameterCommand } = await import('@aws-sdk/client-ssm');
  const out = await new SSMClient({}).send(new GetParameterCommand({ Name: name, WithDecryption: true }));
  return out.Parameter.Value;
}

async function table() {
  const { DynamoDBClient } = await import('@aws-sdk/client-dynamodb');
  const { DynamoDBDocumentClient, PutCommand, QueryCommand } = await import('@aws-sdk/lib-dynamodb');
  return { db: DynamoDBDocumentClient.from(new DynamoDBClient({})), PutCommand, QueryCommand };
}

let cachedSecret;
export const ingest = makeIngest({
  secret: async () => (cachedSecret ??= await param(process.env.PARAM_SECRET)),
  put: async (item) => {
    const { db, PutCommand } = await table();
    await db.send(new PutCommand({ TableName: process.env.TABLE, Item: item }));
  },
});

export const read = (event) =>
  makeRead({
    delayHours: Number(process.env.DELAY_HOURS),
    open: process.env.PUBLIC === 'true',
    query: async ({ pk, before, limit }) => {
      const { db, QueryCommand } = await table();
      const out = await db.send(
        new QueryCommand({
          TableName: process.env.TABLE,
          KeyConditionExpression: 'pk = :pk AND sk <= :before',
          ExpressionAttributeValues: { ':pk': pk, ':before': before },
          ScanIndexForward: false,
          Limit: limit,
        }),
      );
      return out.Items ?? [];
    },
  })(event);

export const finding = makeFinding({
  target: async () => ({ token: await param(process.env.PARAM_DISCORD_TOKEN), channel: await param(process.env.PARAM_DISCORD_CHANNEL) }),
});
