// mentatd: a Backend behind the streaming conversation API, run as a
// systemd-style foreground process. It binds localhost; tailnet exposure
// happens at deploy via tailscale serve.

import { createServer } from 'node:http';
import process from 'node:process';

import { ClaudeCode } from './claudecode.ts';
import { loadConfig } from './config.ts';
import { startJanitor } from './janitor.ts';
import { jsonLogger } from './log.ts';
import { MemoryStore } from './memory.ts';
import { loadPhones, phoneIngress } from './phone-hub.ts';
import { PhoneBridge } from './phone.ts';
import { turnPolicy } from './policy.ts';
import { SessionTracker, createHandler } from './server.ts';
import { createTokenIssuer } from './voicetoken.ts';

const logger = jsonLogger();

let exitCode = 0;
try {
  const config = loadConfig(process.env);
  const phones = loadPhones(process.env, logger);
  const memory = config.memoryDir === undefined
    ? undefined
    : new MemoryStore({
      dir: config.memoryDir, logger,
      onForget: () => { backend.clearTopicBookmark(); },
    });
  const backend: ClaudeCode = new ClaudeCode({
    bin: config.bin,
    ...(phones && { devices: phones.devices }),
    policy: turnPolicy(logger),
    logger,
    maxSessions: config.maxSessions,
    ...(config.model !== undefined && { model: config.model }),
    voiceModel: config.voiceModel,
    ...(config.effort !== undefined && { effort: config.effort }),
    ...(config.systemPrompt !== undefined && { systemPrompt: config.systemPrompt }),
    ...(memory !== undefined && { memory }),
    ...(config.memoryDir !== undefined && { memoryDir: config.memoryDir }),
    ...(config.mcpServers !== undefined && { mcpServers: config.mcpServers }),
    ...(config.voiceGateway !== undefined && { voiceGateway: config.voiceGateway }),
    ...(config.allowedTools !== undefined && { allowedTools: config.allowedTools }),
    ...(config.disallowedTools !== undefined && { disallowedTools: config.disallowedTools }),
    ...(config.extraEnv !== undefined && { extraEnv: config.extraEnv }),
    ...(config.statePath !== undefined && { statePath: config.statePath }),
    ...(config.recordDir !== undefined && { recordDir: config.recordDir }),
  });

  const tracker = new SessionTracker();
  const issuer =
    config.voiceToken !== undefined ? createTokenIssuer(config.voiceToken) : undefined;
  const bridge = new PhoneBridge(logger);
  const mcp = {
    bridge,
    ...(memory !== undefined && { memory }),
    places: {
      ...(config.placesApiKey !== undefined && { apiKey: config.placesApiKey }),
      fetch: globalThis.fetch,
    },
  };
  const handler = createHandler(backend, tracker, logger, issuer, mcp, phones);
  const server = createServer(handler);
  const phoneServer = phones && createServer(phoneIngress(phones, handler));
  phoneServer?.listen(8487, '127.0.0.1');
  const stopJanitor = startJanitor(tracker, backend, config.sessionTtlMs, logger);

  server.listen(config.listen.port, config.listen.host, () => {
    logger.info('mentatd listening', {
      addr: `${config.listen.host}:${String(config.listen.port)}`,
    });
  });

  const shutdown = (): void => {
    logger.info('shutting down');
    stopJanitor();
    phoneServer?.close();
    bridge.close();
    phones?.close();
    server.close(() => {
      void backend.close().finally(() => {
        process.exit(exitCode);
      });
    });
    // A drain that outlives the grace period gets cut off.
    setTimeout(() => {
      process.exit(exitCode);
    }, 15_000).unref();
  };
  process.on('SIGINT', shutdown);
  process.on('SIGTERM', shutdown);
} catch (error) {
  logger.error('mentatd failed', { error: String(error) });
  exitCode = 1;
  process.exit(exitCode);
}
