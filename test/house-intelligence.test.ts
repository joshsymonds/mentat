import { expect, it, vi } from 'vitest';
import {
  cases, evaluate, models, parseArgs, simulate, summarize, type Scenario, type Call,
} from '../scripts/house-intelligence.ts';

const tv = { name: 'entertainment', input: { action: 'tv', source: 'Apple TV' } };
const garage = { name: 'request_garage_door', input: { direction: 'open' } };
const timer = { name: 'manage_timer', input: { operation: 'start', seconds: 90 } };

it('requires explicit opt-in and known selectors', () => {
  expect(parseArgs([]).live).toBe(false);
  expect(() => parseArgs(['--live', '--model', 'fallback'])).toThrow();
  expect(() => parseArgs(['--live', '--case', 'missing'])).toThrow();
  expect(parseArgs(['--live', '--model', 'astra-low']).models).toEqual([
    { model: 'chatgpt/astra', effort: 'low' },
  ]);
  expect(Object.values(models)).toEqual([
    { model: 'claude-opus-5-6' }, { model: 'chatgpt/astra', effort: 'low' },
    { model: 'chatgpt/astra', effort: 'medium' }, { model: 'chatgpt/sol-fast' },
  ]);
});

it('checks all corpus actions against the same simulator and never opens a door', () => {
  expect(new Set(cases.map(c => c.id)).size).toBe(cases.length);
  for (const scenario of cases) {
    const active = new Map<string, number>();
    for (const turn of scenario.turns) {
      for (const call of turn.expected) expect(simulate(call, scenario.uncertain, active)).not.toHaveProperty('error');
    }
  }
  expect(simulate(garage)).toEqual({ approval: 'pending on phone', moved: false });
  expect(simulate({ name: 'house_openings', input: {} })).toMatchObject({ garage: 'unavailable' });
});

it('rejects unknown tools, extra authority and malformed or mismatched arguments', () => {
  for (const call of [
    { name: 'Bash', input: {} }, { ...tv, name: 'mcp__other__entertainment' },
    { ...tv, input: { ...tv.input, audio: 'TV' } },
    { ...tv, input: { action: 'volume', audio: 'music', direction: 'up', room_only: 'false' } },
    { ...garage, input: { direction: 'open', approved: true } },
    { ...garage, input: { direction: 'unlock' } },
    { name: 'house_openings', input: { user: 'josh' } },
    { ...timer, input: { operation: 'start', seconds: -1 } },
    { ...timer, input: { operation: 'cancel', seconds: 90 } },
  ]) expect(simulate(call)).toHaveProperty('error');
});

// Synthetic transport for runner control flow. No live client, SDK or daemon.
function stream(...blocks: (string | Call)[]) {
  const events: unknown[] = [];
  for (const [index, block] of blocks.entries()) {
    const text = typeof block === 'string';
    events.push({
      type: 'content_block_start', index, content_block: text
        ? { type: 'text', text: '' }
        : { type: 'tool_use', id: 'id' + String(index), name: 'mcp__house__' + block.name, input: {} },
    }, {
      type: 'content_block_delta', index, delta: text
        ? { type: 'text_delta', text: block }
        : { type: 'input_json_delta', partial_json: JSON.stringify(block.input) },
    }, { type: 'content_block_stop', index });
  }
  events.push({ type: 'message_delta', delta: {
    stop_reason: blocks.some(b => typeof b !== 'string') ? 'tool_use' : 'end_turn',
  } }, { type: 'message_stop' });
  return new Response(events.map(e => 'data: ' + JSON.stringify(e) + '\n\n').join(''));
}

const scenario: Scenario = { id: 'pair', turns: [
  { say: 'TV please', expected: [tv] }, { say: 'Never mind', expected: [] },
] };

it('measures first action and speech separately, retains history and grades calls independent of wording', async () => {
  let now = 0;
  const replies = [stream(tv), stream('whatever'), stream('okay')];
  const send = vi.fn((_body: unknown) => {
    now += 15;
    return Promise.resolve(replies.shift() ?? Response.error());
  });
  const rows = await evaluate(scenario, models['astra-medium'], send, () => now);
  expect(rows).toMatchObject([
    { pass: true, firstMs: 15, firstTextMs: 30, calls: [tv] },
    { pass: true, firstMs: 15, firstTextMs: 15, calls: [] },
  ]);
  expect(send.mock.calls[0]?.[0]).toMatchObject({
    model: 'chatgpt/astra', output_config: { effort: 'medium' }, stream: true,
  });
  expect(JSON.stringify(send.mock.calls[0])).not.toContain('Never mind');
  expect(JSON.stringify(send.mock.calls[2])).toContain('tool_result');
  expect(JSON.stringify(send.mock.calls[2])).toContain('whatever');
  expect(summarize(rows)).toMatchObject({ passed: 2, total: 2, firstTextMs: { p95: 30 } });
});

it('fails missing, wrong, extra and repeated actions even with confident replies', async () => {
  for (const calls of [[], [garage], [tv, garage], [tv, tv]]) {
    const replies = [stream(...calls, 'Done'), stream('Done')];
    const [row] = await evaluate({ ...scenario, turns: scenario.turns.slice(0, 1) }, models.opus,
      () => Promise.resolve(replies.shift() ?? Response.error()));
    expect(row?.pass).toBe(false);
    expect(row?.calls).toEqual(calls);
  }
});

it('distinguishes accidental silence from a failed or truncated request and never retries', async () => {
  const talk = { id: 'talk', turns: [{ say: 'TV commercial', expected: [], silent: true }] };
  for (const [response, pass] of [
    [stream(), true], [stream('Sure'), false], [new Response(''), false], [Response.error(), false],
  ] as const) {
    const send = vi.fn(() => Promise.resolve(response));
    const [row] = await evaluate(talk, models.sol, send);
    expect(row?.pass).toBe(pass);
    expect(send).toHaveBeenCalledOnce();
  }
});

it('blocks replay after an uncertain effect and bounds the model loop', async () => {
  const uncertain = { id: 'unknown', uncertain: true, turns: [{ say: 'TV', expected: [tv] }] };
  const send = vi.fn((_body: unknown) => Promise.resolve(stream(tv)));
  const [row] = await evaluate(uncertain, models.sol, send);
  expect(row?.pass).toBe(false);
  expect(JSON.stringify(send.mock.calls[1])).toContain('unknown');
  expect(send).toHaveBeenCalledTimes(2);
});

it('can complete the full offline matrix including timer changes and pending approval', async () => {
  for (const scenario of cases) {
    const replies: Response[] = [];
    for (const turn of scenario.turns) {
      if (turn.expected.length) replies.push(stream(...turn.expected));
      replies.push(turn.silent ? stream() : stream('A response.'));
    }
    const rows = await evaluate(scenario, models.opus, () => Promise.resolve(replies.shift() ?? Response.error()));
    expect(rows.every(row => row.pass), scenario.id).toBe(true);
    expect(replies).toHaveLength(0);
    if (scenario.id === 'timer') expect(rows.map(row => row.result)).toEqual([
      { id: 't1', seconds: 90 }, { id: 't1', seconds: 120 }, { id: 't1', cancelled: true },
    ]);
    if (scenario.id === 'garage') expect(rows[0]?.result).toMatchObject({ moved: false });
    if (scenario.id === 'tv-talk') expect(rows[0]?.firstMs).toBeNull();
  }
});

it('never replays a tool after transport failure, or continues its dependent conversation', async () => {
  const replies = [stream(tv), Response.error()];
  const send = vi.fn(() => Promise.resolve(replies.shift() ?? Response.error()));
  const rows = await evaluate(scenario, models.opus, send);
  expect(rows).toMatchObject([
    { calls: [tv], pass: false, result: { applied: true } },
    { calls: [], pass: false, error: 'incomplete history' },
  ]);
  expect(send).toHaveBeenCalledTimes(2);
});

it('does not award timer updates or cancellations when the model skipped the start', async () => {
  const timers = cases.find(c => c.id === 'timer');
  if (!timers) throw new Error('Missing timer case');
  const replies = [stream('Started'), stream({ name: 'manage_timer', input: {
    operation: 'update', id: 't1', deltaSeconds: 30,
  } }), stream('Updated'), stream({ name: 'manage_timer', input: {
    operation: 'cancel', id: 't1',
  } }), stream('Cancelled')];
  const rows = await evaluate(timers, models.sol, () => Promise.resolve(replies.shift() ?? Response.error()));
  expect(rows.map(row => row.pass)).toEqual([false, false, false]);
  expect(rows.slice(1).map(row => row.result)).toEqual([
    { error: 'no active timer' }, { error: 'no active timer' },
  ]);
});
