// Fetches Home Assistant's own MCP prompt at house spawn, so a household
// session carries HA's reference for its tools. The exchange is bounded and
// optional: any failure logs one warning line and the session spawns without
// the reference. Nothing here throws.

import type { McpServerConfig } from '@anthropic-ai/claude-agent-sdk';
import { Client } from '@modelcontextprotocol/sdk/client/index.js';
import { StreamableHTTPClientTransport } from '@modelcontextprotocol/sdk/client/streamableHttp.js';
import type { FetchLike, Transport } from '@modelcontextprotocol/sdk/shared/transport.js';

import type { Logger } from './log.ts';

/** Whole-exchange bound: a slow Home Assistant must not hold up a house spawn. */
export const HA_PROMPT_TIMEOUT_MS = 3_000;

const UNAVAILABLE = 'claudecode: home assistant prompt unavailable';
const REDACTED = '[redacted]';
const VARIABLE = /\$\{([A-Za-z_][A-Za-z0-9_]*)\}/g;

/**
 * Returns the text of the server's first listed prompt, or undefined. Only an
 * http server with a url is fetched. Header values have ${VAR} expanded from
 * env; an unset variable skips the fetch. Failures and the 3 s bound log one
 * warning line whose text has every expanded header value redacted.
 */
export async function fetchHaPrompt(request: {
  server: McpServerConfig;
  env: Record<string, string | undefined>;
  fetch: FetchLike;
  timeoutMs: number;
  logger: Logger;
  sessionId: string;
}): Promise<string | undefined> {
  const { server, env, fetch, timeoutMs, logger, sessionId } = request;
  if (server.type !== 'http' || !server.url) {
    return undefined;
  }
  // Every value that must never reach a log: the substituted variables and
  // the expanded header values. Filled as expansion proceeds.
  const secrets: string[] = [];
  try {
    const headers = expandHeaders(server.headers ?? {}, env, secrets);
    return await exchange({ url: server.url, headers, fetch, timeoutMs });
  } catch (error) {
    logger.warn(UNAVAILABLE, {
      session_id: sessionId,
      error: redact(error instanceof Error ? error.message : String(error), secrets),
    });
    return undefined;
  }
}

/**
 * Expands every ${VAR} in each header value from env. An unset variable throws
 * naming the variable only, never a value. Each non-empty substituted value and
 * each non-empty expanded header value is recorded in secrets.
 */
function expandHeaders(
  headers: Record<string, string>,
  env: Record<string, string | undefined>,
  secrets: string[],
): Record<string, string> {
  return Object.fromEntries(
    Object.entries(headers).map(([header, value]) => {
      const expanded = value.replace(VARIABLE, (_match, variable: string) => {
        const resolved = env[variable];
        if (resolved === undefined) {
          throw new Error(`environment variable ${variable} is unset`);
        }
        if (resolved !== '') {
          secrets.push(resolved);
        }
        return resolved;
      });
      if (expanded !== '') {
        secrets.push(expanded);
      }
      return [header, expanded];
    }),
  );
}

/** Longest secrets first, so a whole header value is replaced before its parts. */
function redact(text: string, secrets: readonly string[]): string {
  return [...secrets]
    .sort((a, b) => b.length - a.length)
    .reduce((out, secret) => out.replaceAll(secret, REDACTED), text);
}

/**
 * One MCP exchange: connect, list prompts, get the first, join its text
 * contents. The client is closed whether the exchange finishes or the timeout
 * wins, so a hung endpoint cannot hold its connection open.
 */
async function exchange(request: {
  url: string;
  headers: Record<string, string>;
  fetch: FetchLike;
  timeoutMs: number;
}): Promise<string> {
  const client = new Client({ name: 'mentatd', version: '3.0.0' });
  const transport = new StreamableHTTPClientTransport(new URL(request.url), {
    requestInit: { headers: request.headers },
    fetch: request.fetch,
  });
  let timer: NodeJS.Timeout | undefined;
  const timeout = new Promise<never>((_resolve, reject) => {
    timer = setTimeout(() => {
      reject(new Error(`timed out after ${String(request.timeoutMs)}ms`));
    }, request.timeoutMs);
  });
  const prompt = (async (): Promise<string> => {
    await client.connect(transport as Transport);
    const { prompts } = await client.listPrompts();
    const first = prompts[0];
    if (first === undefined) {
      throw new Error('server lists no prompts');
    }
    const { messages } = await client.getPrompt({ name: first.name });
    const text = messages
      .flatMap((message) => (message.content.type === 'text' ? [message.content.text] : []))
      .join('\n\n');
    if (text === '') {
      throw new Error(`prompt ${first.name} has no text`);
    }
    return text;
  })();
  try {
    return await Promise.race([prompt, timeout]);
  } finally {
    clearTimeout(timer);
    await client.close();
  }
}
