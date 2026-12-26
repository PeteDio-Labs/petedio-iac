import { describe, expect, test } from 'bun:test';
import { clean, findingText, makeFinding, makeIngest, makeRead, sign } from './handler.mjs';

const NOW = Date.parse('2027-01-10T12:30:00Z');
const trace = (over = {}) => ({ id: '0123456789abcdef', at: '2027-01-10T09:00:00Z', surface: 'mcp', steps: [{ tool: 'list_guests', ok: true, ms: 120 }], ...over });
const signed = (body, ts = String(NOW / 1000), secret = 's3') => ({ body, headers: { 'x-trace-ts': ts, 'x-trace-sig': sign(secret, ts, body) } });
const ingest = (stored) => makeIngest({ secret: async () => 's3', put: async (i) => stored.push(i), now: () => NOW });

describe('schema', () => {
  test('accepts the closed shape', () => expect(clean(trace({ turns: 2, incomplete: false }))).not.toBeNull());
  test.each([
    ['a question', trace({ question: 'where is vault' })],
    ['an error text', trace({ steps: [{ tool: 'list_guests', ok: false, error: 'x' }] })],
    ['an address as a tool', trace({ steps: [{ tool: '192.168.50.1', ok: true }] })],
    ['a host name as a tool', trace({ steps: [{ tool: 'pve02', ok: true }] })],
    ['a minute in the time', trace({ at: '2027-01-10T09:41:00Z' })],
    ['the media surface', trace({ surface: 'media' })],
  ])('refuses %s', (_, t) => expect(clean(t)).toBeNull());
});

describe('ingest', () => {
  test('stores a signed batch with a TTL', async () => {
    const stored = [];
    const res = await ingest(stored)(signed(JSON.stringify({ traces: [trace()] })));
    expect(res.statusCode).toBe(200);
    expect(stored[0].pk).toBe('day#2027-01-10');
    expect(stored[0].expires).toBe(NOW / 1000 + 30 * 86400);
  });
  test('refuses a wrong secret, an old stamp and a changed body', async () => {
    const stored = [];
    const body = JSON.stringify({ traces: [trace()] });
    for (const ev of [signed(body, undefined, 'other'), signed(body, String(NOW / 1000 - 301)), { ...signed(body), body: `${body} ` }]) {
      expect((await ingest(stored)(ev)).statusCode).toBe(401);
    }
    expect(stored).toHaveLength(0);
  });
  test('stores nothing when one item is bad', async () => {
    const stored = [];
    const res = await ingest(stored)(signed(JSON.stringify({ traces: [trace(), trace({ answer: 'x' })] })));
    expect(res.statusCode).toBe(400);
    expect(JSON.parse(res.body)).toMatchObject({ refused: 1, received: 2 });
    expect(stored).toHaveLength(0);
  });
});

test('read holds back the delay, drops a bad stored row and says what it read', async () => {
  const asked = [];
  const res = await makeRead({
    delayHours: 24,
    open: true,
    now: () => NOW,
    query: async (q) => (asked.push(q), asked.length === 1 ? [{ trace: trace() }, { trace: { ...trace(), host: 'x' } }] : []),
  })();
  expect(asked[0]).toMatchObject({ pk: 'day#2027-01-09', before: '2027-01-09T12:00:00Z#~' });
  expect(JSON.parse(res.body)).toMatchObject({ daysRead: 7, delayHours: 24, traces: [trace()] });
});

test('read answers 404 and reads nothing while the list is not public', async () => {
  const res = await makeRead({ delayHours: 24, open: false, query: async () => { throw new Error('read the table'); } })();
  expect(res.statusCode).toBe(404);
});

test('a finding names the type and severity only, and a refused post throws', async () => {
  const event = { region: 'us-east-2', detail: { severity: 8, type: 'Recon:IAMUser/X', accountId: '123456789012', service: { count: 3 } } };
  expect(findingText(event)).toContain('HIGH (8): Recon:IAMUser/X');
  expect(findingText(event)).not.toContain('123456789012');
  const run = makeFinding({ target: async () => ({ token: 't', channel: 'c' }), send: async () => ({ ok: false, status: 403 }) });
  await expect(run(event)).rejects.toThrow('403');
});
