import { describe, expect, it } from 'vitest';

import { nullLogger, type Logger } from '../src/log.ts';
import { turnPolicy } from '../src/policy.ts';

function capturingLogger(lines: { message: string; fields?: Record<string, unknown> }[]): Logger {
  const push = (message: string, fields?: Record<string, unknown>): void => {
    lines.push({ message, ...(fields !== undefined && { fields }) });
  };
  return { info: push, warn: push, error: push };
}

describe('turnPolicy', () => {
  it('denies end_conversation outside the voice surface and names the surface', async () => {
    const decision = await turnPolicy(nullLogger)(
      'mcp__mentat__end_conversation',
      { reason: 'done' },
      { sessionId: 'session', meta: { surface: 'chat' } },
    );
    expect(decision.behavior).toBe('deny');
    if (decision.behavior === 'allow') throw new Error('expected a denial');
    expect(decision.message).toContain('chat');
  });

  it('allows end_conversation on the voice surface', () => {
    expect(
      turnPolicy(nullLogger)(
        'mcp__mentat__end_conversation',
        { reason: 'done' },
        { sessionId: 'session', meta: { surface: 'voice' } },
      ),
    ).toEqual({ behavior: 'allow', updatedInput: { reason: 'done' } });
  });

  it('allows set_voice_mode on the voice surface and preserves its input', async () => {
    const input = { mode: 'conversation', language: 'es' };
    const decision = await turnPolicy(nullLogger)(
      'mcp__mentat__set_voice_mode',
      input,
      { sessionId: 'session', meta: { surface: 'voice' } },
    );
    expect(decision).toEqual({ behavior: 'allow', updatedInput: input });
    if (decision.behavior === 'deny') throw new Error('expected an allow decision');
    expect(decision.updatedInput).toBe(input);
  });

  it('denies set_voice_mode outside the voice surface and names the surface', async () => {
    const decision = await turnPolicy(nullLogger)(
      'mcp__mentat__set_voice_mode',
      { mode: 'conversation', language: 'es' },
      { sessionId: 'session', meta: { surface: 'chat' } },
    );
    expect(decision.behavior).toBe('deny');
    if (decision.behavior === 'allow') throw new Error('expected a denial');
    expect(decision.message).toContain('chat');
  });

  it('denies set_voice_mode when the surface is missing', async () => {
    const decision = await turnPolicy(nullLogger)(
      'mcp__mentat__set_voice_mode',
      { mode: 'conversation', language: 'es' },
      { sessionId: 'session', meta: {} },
    );
    expect(decision.behavior).toBe('deny');
    if (decision.behavior === 'allow') throw new Error('expected a denial');
    expect(decision.message).toContain('unknown');
  });

  it('logs the reason for a non-voice set_voice_mode denial', async () => {
    const lines: { message: string; fields?: Record<string, unknown> }[] = [];
    await turnPolicy(capturingLogger(lines))(
      'mcp__mentat__set_voice_mode',
      { mode: 'conversation', language: 'es' },
      { sessionId: 'session', meta: { surface: 'chat', user: 'josh' } },
    );
    expect(lines).toEqual([
      {
        message: 'permission decision',
        fields: {
          tool: 'mcp__mentat__set_voice_mode',
          decision: 'deny',
          reason: 'non-voice surface',
          session_id: 'session',
          surface: 'chat',
          user: 'josh',
        },
      },
    ]);
  });

  it('allows other tools on every non-interpreter surface', () => {
    expect(
      turnPolicy(nullLogger)(
        'mcp__mentat__dial',
        { number: '+15555550123' },
        { sessionId: 'session', meta: { surface: 'chat' } },
      ),
    ).toEqual({ behavior: 'allow', updatedInput: { number: '+15555550123' } });
  });

  it('denies all tools except mode and conversation-ending tools in interpreter mode', () => {
    const policy = turnPolicy(nullLogger);
    const context = {
      sessionId: 'session',
      meta: { surface: 'voice', voice_mode: 'interpreter' },
    };

    for (const toolName of ['mcp__mentat__dial', 'Bash', 'Write']) {
      expect(policy(toolName, {}, context)).toMatchObject({ behavior: 'deny' });
    }
    expect(
      policy('mcp__mentat__set_voice_mode', { mode: 'conversation' }, context),
    ).toEqual({ behavior: 'allow', updatedInput: { mode: 'conversation' } });
    expect(
      policy('mcp__mentat__end_conversation', { reason: 'done' }, context),
    ).toEqual({ behavior: 'allow', updatedInput: { reason: 'done' } });
  });

  it('logs the reason for a tool denied in interpreter mode', async () => {
    const lines: { message: string; fields?: Record<string, unknown> }[] = [];
    await turnPolicy(capturingLogger(lines))(
      'mcp__mentat__dial',
      { number: '+15555550123' },
      {
        sessionId: 'session',
        meta: { surface: 'voice', user: 'josh', voice_mode: 'interpreter' },
      },
    );
    expect(lines).toEqual([
      {
        message: 'permission decision',
        fields: {
          tool: 'mcp__mentat__dial',
          decision: 'deny',
          reason: 'interpreter mode restriction',
          session_id: 'session',
          surface: 'voice',
          user: 'josh',
        },
      },
    ]);
  });

  it('denies voice end_conversation that follows an unspoken tool and logs the reason', async () => {
    const lines: { message: string; fields?: Record<string, unknown> }[] = [];
    const decision = await turnPolicy(capturingLogger(lines))(
      'mcp__mentat__end_conversation',
      { reason: 'done' },
      { sessionId: 'session', meta: { surface: 'voice', user: 'josh' } },
      { followsUnspokenTool: true },
    );
    expect(decision).toEqual({
      behavior: 'deny',
      message:
        'Speak your answer to the caller first. Call end_conversation by itself only after your final spoken answer; other tool results from this step have not been spoken yet.',
    });
    expect(lines).toEqual([
      {
        message: 'permission decision',
        fields: {
          tool: 'mcp__mentat__end_conversation',
          decision: 'deny',
          reason: 'unspoken tool result',
          session_id: 'session',
          surface: 'voice',
          user: 'josh',
        },
      },
    ]);
  });

  it('allows voice end_conversation when no tool followed the last text', () => {
    expect(
      turnPolicy(nullLogger)(
        'mcp__mentat__end_conversation',
        { reason: 'done' },
        { sessionId: 'session', meta: { surface: 'voice' } },
        { followsUnspokenTool: false },
      ),
    ).toEqual({ behavior: 'allow', updatedInput: { reason: 'done' } });
  });

  it('logs the reason for a non-voice end_conversation denial', async () => {
    const lines: { message: string; fields?: Record<string, unknown> }[] = [];
    await turnPolicy(capturingLogger(lines))(
      'mcp__mentat__end_conversation',
      { reason: 'done' },
      { sessionId: 'session', meta: { surface: 'chat' } },
    );
    expect(lines).toEqual([
      {
        message: 'permission decision',
        fields: {
          tool: 'mcp__mentat__end_conversation',
          decision: 'deny',
          reason: 'non-voice surface',
          session_id: 'session',
          surface: 'chat',
          user: '',
        },
      },
    ]);
  });
});

describe('turnPolicy household allowlist', () => {
  const household = { sessionId: 'session', meta: { surface: 'home-assistant', user: 'josh' } };
  const allowedTools = [
    'mcp__house__home_devices',
    'mcp__shimmer__web_search',
    'mcp__mentat__memory_read',
    'ToolSearch',
  ];
  const deniedTools = [
    'mcp__homeassistant__HassTurnOn',
    'mcp__homeassistant__intent__HassCancelAllTimers',
    'mcp__mentat__send_sms',
    'mcp__mentat__search_messages',
    'mcp__mentat__read_conversation',
    'mcp__mentat__memory_lookup',
    'mcp__mentat__memory_save',
    'mcp__mentat__memory_forget',
    'Read',
    'mcp__shimmer__get_portfolio',
    'mcp__shimmer__search_spotify',
    'mcp__shimmer__control_playback',
    'mcp__shimmer__get_currently_playing',
    'mcp__shimmer__get_playback_devices',
    'mcp__shimmer__add_to_queue',
    'mcp__shimmer__get_my_playlists',
    'mcp__shimmer__get_playlist',
    'mcp__shimmer__get_recently_played',
    'mcp__shimmer__get_tracks',
    'mcp__shimmer__create_playlist',
    'an_unknown_tool',
  ];
  const householdMessage = (tool: string): string =>
    `${tool} isn't available here: this is a shared household speaker, and that tool isn't available there.`;

  it('household turns allow the Home Assistant, web search, everyday memory and ToolSearch tools', async () => {
    const policy = turnPolicy(nullLogger);
    for (const tool of allowedTools) {
      const decision = await policy(tool, { x: 1 }, household);
      expect(decision).toEqual({ behavior: 'allow', updatedInput: { x: 1 } });
    }
  });

  it('household turns deny private, message, file and unknown tools with the household message', async () => {
    const policy = turnPolicy(nullLogger);
    for (const tool of deniedTools) {
      const decision = await policy(tool, {}, household);
      expect(decision).toEqual({ behavior: 'deny', message: householdMessage(tool) });
    }
  });

  it('household turns log one household allowlist denial per refused call', async () => {
    const lines: { message: string; fields?: Record<string, unknown> }[] = [];
    await turnPolicy(capturingLogger(lines))('mcp__mentat__memory_lookup', {}, household);
    expect(lines).toEqual([
      {
        message: 'permission decision',
        fields: {
          tool: 'mcp__mentat__memory_lookup',
          decision: 'deny',
          reason: 'household allowlist',
          session_id: 'session',
          surface: 'home-assistant',
          user: 'josh',
        },
      },
    ]);
  });

  it('household denials do not apply on other surfaces', async () => {
    const policy = turnPolicy(nullLogger);
    const chat = { sessionId: 'session', meta: { surface: 'chat', user: 'josh' } };
    for (const tool of deniedTools) {
      const decision = await policy(tool, {}, chat);
      expect(decision).toEqual({ behavior: 'allow', updatedInput: {} });
    }
  });
});
