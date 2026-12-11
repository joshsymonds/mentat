import type { McpServerConfig, Options } from '@anthropic-ai/claude-agent-sdk';
import type { FetchLike } from '@modelcontextprotocol/sdk/shared/transport.js';
import { afterEach, describe, expect, it, vi } from 'vitest';

import type { Event, Turn } from '../src/backend.ts';
import { ClaudeCode, type ClaudeCodeConfig, type QueryFn } from '../src/claudecode.ts';
import { fetchHaPrompt } from '../src/haprompt.ts';
import { nullLogger, type Logger } from '../src/log.ts';
import { turnPolicy } from '../src/policy.ts';

const TOKEN_VAR = 'MENTAT_HA_TEST_TOKEN';
const TOKEN = 'ha-token-7f3a';
const UNAVAILABLE = 'claudecode: home assistant prompt unavailable';
const PROMPT_PARTS = [
  'Lights: use HassTurnOn with the entity id.',
  'Timers: use the timer intent.',
];
const HA_SERVER: McpServerConfig = {
  type: 'http',
  url: 'https://ha.test/mcp',
  headers: { Authorization: 'Bearer ${MENTAT_HA_TEST_TOKEN}' },
};

interface SeenRequest {
  http: string;
  rpc?: string;
  authorization: string | null;
}

interface LoggedWarning {
  message: string;
  fields: Record<string, unknown>;
}

/** A Streamable HTTP MCP endpoint listing one prompt whose text messages are parts. */
function fakeHaMcp(parts: readonly string[]): { fetch: FetchLike; seen: SeenRequest[] } {
  const seen: SeenRequest[] = [];
  const fetch: FetchLike = (_url, init) => {
    const authorization = new Headers(init?.headers).get('authorization');
    if (init?.method !== 'POST') {
      seen.push({ http: init?.method ?? 'GET', authorization });
      return Promise.resolve(new Response(null, { status: 405 }));
    }
    if (typeof init.body !== 'string') {
      throw new Error('fake HA endpoint expects a JSON string body');
    }
    const request = JSON.parse(init.body) as { id?: number; method: string };
    seen.push({ http: 'POST', rpc: request.method, authorization });
    if (request.id === undefined) {
      return Promise.resolve(new Response(null, { status: 202 }));
    }
    const body = JSON.stringify({ jsonrpc: '2.0', id: request.id, result: rpcResult(request.method, parts) });
    return Promise.resolve(
      new Response(body, { headers: { 'content-type': 'application/json' } }),
    );
  };
  return { fetch, seen };
}

function rpcResult(method: string, parts: readonly string[]): unknown {
  switch (method) {
    case 'initialize':
      return {
        protocolVersion: '2025-11-25',
        capabilities: { prompts: {} },
        serverInfo: { name: 'fake-ha', version: '1.0.0' },
      };
    case 'prompts/list':
      return { prompts: [{ name: 'ha-reference' }] };
    case 'prompts/get':
      return {
        messages: parts.map((text) => ({ role: 'user', content: { type: 'text', text } })),
      };
    default:
      throw new Error(`fake HA endpoint has no ${method}`);
  }
}

/** An endpoint that answers every request with a 500 echoing the Authorization header. */
function failingHaMcp(): { fetch: FetchLike; seen: SeenRequest[] } {
  const seen: SeenRequest[] = [];
  const fetch: FetchLike = (_url, init) => {
    const authorization = new Headers(init?.headers).get('authorization');
    seen.push({ http: init?.method ?? 'GET', authorization });
    return Promise.resolve(new Response(`rejected ${String(authorization)}`, { status: 500 }));
  };
  return { fetch, seen };
}

function recordingLogger(warnings: LoggedWarning[]): Logger {
  return {
    info: () => undefined,
    warn: (message, fields) => {
      warnings.push({ message, fields: fields ?? {} });
    },
    error: () => undefined,
  };
}

function resultMsg(sessionUuid: string, text: string): unknown {
  return {
    type: 'result',
    subtype: 'success',
    is_error: false,
    result: text,
    stop_reason: 'end_turn',
    session_id: sessionUuid,
    total_cost_usd: 0.01,
    usage: {
      input_tokens: 1,
      output_tokens: 2,
      cache_read_input_tokens: 0,
      cache_creation_input_tokens: 0,
    },
  };
}

/** A QueryFn that answers each user message with a bare result; it records the options it spawned with. */
function spawnQuery(): { fn: QueryFn; optionsSeen: Options[] } {
  const optionsSeen: Options[] = [];
  const fn: QueryFn = ({ prompt, options }) => {
    optionsSeen.push(options);
    async function* replies(): AsyncGenerator {
      for await (const _user of prompt) {
        yield resultMsg('cli-ha', 'ok');
      }
    }
    const messages = replies();
    return {
      [Symbol.asyncIterator]: () => messages,
      interrupt: () => Promise.resolve(),
      close: () => undefined,
    };
  };
  return { fn, optionsSeen };
}

function makeConfig(overrides: Partial<ClaudeCodeConfig> = {}): ClaudeCodeConfig {
  return {
    bin: '/pinned/claude',
    policy: turnPolicy(nullLogger),
    logger: nullLogger,
    ...overrides,
  };
}

function turn(sessionId: string, surface: string): Turn {
  return { sessionId, text: 'turn the kitchen lights on', meta: { surface } };
}

async function collect(events: AsyncIterable<Event>): Promise<Event[]> {
  const out: Event[] = [];
  for await (const event of events) {
    out.push(event);
  }
  return out;
}

afterEach(() => {
  vi.unstubAllEnvs();
  vi.useRealTimers();
});

describe('home-assistant MCP prompt (ha prompt)', () => {
  it('ha prompt: a home-assistant spawn appends the reference under its heading, expanding the bearer token from env', async () => {
    vi.stubEnv(TOKEN_VAR, TOKEN);
    const mcp = fakeHaMcp(PROMPT_PARTS);
    const query = spawnQuery();
    const backend = new ClaudeCode(makeConfig({
      queryFn: query.fn,
      systemPrompt: 'be helpful',
      mcpServers: { homeassistant: HA_SERVER },
      fetch: mcp.fetch,
    }));

    await collect(await backend.converse(turn('ha-1', 'home-assistant')));

    expect(query.optionsSeen[0]?.systemPrompt).toBe(
      "be helpful\n\nSession surface: home-assistant\n\nHome Assistant tool reference\n\nThe following is Home Assistant's own reference for its tools. Where it differs from the surface rules above, those rules take precedence.\n\nLights: use HassTurnOn with the entity id.\n\nTimers: use the timer intent.",
    );
    expect(mcp.seen.filter((request) => request.rpc !== undefined).map((request) => request.rpc))
      .toEqual(['initialize', 'notifications/initialized', 'prompts/list', 'prompts/get']);
    expect(new Set(mcp.seen.map((request) => request.authorization)))
      .toEqual(new Set([`Bearer ${TOKEN}`]));
  });

  it('ha prompt: voice and chat spawns never fetch the Home Assistant prompt', async () => {
    vi.stubEnv(TOKEN_VAR, TOKEN);
    const mcp = fakeHaMcp(PROMPT_PARTS);
    const query = spawnQuery();
    const backend = new ClaudeCode(makeConfig({
      queryFn: query.fn,
      systemPrompt: 'be helpful',
      mcpServers: { homeassistant: HA_SERVER },
      fetch: mcp.fetch,
    }));

    await collect(await backend.converse(turn('voice-1', 'voice')));
    await collect(await backend.converse(turn('chat-1', 'chat')));

    expect(mcp.seen).toEqual([]);
    expect(query.optionsSeen.map((options) => options.systemPrompt)).toEqual([
      'be helpful\n\nSession surface: voice',
      'be helpful\n\nSession surface: chat',
    ]);
  });

  it('ha prompt: a fetch that never answers is cut at 3000 ms and the session spawns without the section', async () => {
    vi.useFakeTimers();
    vi.stubEnv(TOKEN_VAR, TOKEN);
    const hanging = vi.fn(() => new Promise<Response>(() => undefined));
    const warnings: LoggedWarning[] = [];
    const query = spawnQuery();
    const backend = new ClaudeCode(makeConfig({
      queryFn: query.fn,
      systemPrompt: 'be helpful',
      mcpServers: { homeassistant: HA_SERVER },
      fetch: hanging,
      logger: recordingLogger(warnings),
    }));

    const stream = backend.converse(turn('ha-3', 'home-assistant'));
    await vi.advanceTimersByTimeAsync(2_999);
    expect(query.optionsSeen).toEqual([]);
    expect(warnings).toEqual([]);
    await vi.advanceTimersByTimeAsync(1);
    await collect(await stream);

    expect(hanging).toHaveBeenCalled();
    expect(query.optionsSeen.map((options) => options.systemPrompt)).toEqual([
      'be helpful\n\nSession surface: home-assistant',
    ]);
    expect(warnings).toEqual([
      { message: UNAVAILABLE, fields: { session_id: 'ha-3', error: 'timed out after 3000ms' } },
    ]);
  });

  it('ha prompt: an erroring endpoint spawns without the section and logs a line without the token', async () => {
    vi.stubEnv(TOKEN_VAR, TOKEN);
    const failing = failingHaMcp();
    const warnings: LoggedWarning[] = [];
    const query = spawnQuery();
    const backend = new ClaudeCode(makeConfig({
      queryFn: query.fn,
      systemPrompt: 'be helpful',
      mcpServers: { homeassistant: HA_SERVER },
      fetch: failing.fetch,
      logger: recordingLogger(warnings),
    }));

    await collect(await backend.converse(turn('ha-4', 'home-assistant')));

    expect(query.optionsSeen.map((options) => options.systemPrompt)).toEqual([
      'be helpful\n\nSession surface: home-assistant',
    ]);
    expect(warnings).toHaveLength(1);
    expect(warnings[0]?.message).toBe(UNAVAILABLE);
    expect(warnings[0]?.fields.session_id).toBe('ha-4');
    expect(String(warnings[0]?.fields.error)).toContain('rejected [redacted]');
    expect(JSON.stringify(warnings)).not.toContain(TOKEN);
  });

  it('ha prompt: an unset header variable skips the fetch and names only the variable', async () => {
    const mcp = fakeHaMcp(PROMPT_PARTS);
    const warnings: LoggedWarning[] = [];

    const prompt = await fetchHaPrompt({
      server: HA_SERVER,
      env: {},
      fetch: mcp.fetch,
      timeoutMs: 3_000,
      logger: recordingLogger(warnings),
      sessionId: 'ha-5',
    });

    expect(prompt).toBeUndefined();
    expect(mcp.seen).toEqual([]);
    expect(warnings).toEqual([
      {
        message: UNAVAILABLE,
        fields: { session_id: 'ha-5', error: `environment variable ${TOKEN_VAR} is unset` },
      },
    ]);
  });

  it('ha prompt: a server that is not http is never fetched', async () => {
    const mcp = fakeHaMcp(PROMPT_PARTS);
    const warnings: LoggedWarning[] = [];
    const servers: McpServerConfig[] = [
      { command: 'ha-mcp' },
      { type: 'sse', url: 'https://ha.test/sse' },
    ];

    for (const server of servers) {
      await expect(fetchHaPrompt({
        server,
        env: { [TOKEN_VAR]: TOKEN },
        fetch: mcp.fetch,
        timeoutMs: 3_000,
        logger: recordingLogger(warnings),
        sessionId: 'ha-6',
      })).resolves.toBeUndefined();
    }

    expect(mcp.seen).toEqual([]);
    expect(warnings).toEqual([]);
  });
});
