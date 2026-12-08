// The permission seam: every tool call the model wants to make passes through
// one PolicyFn before it executes. The context is the ACTIVE turn's identity
// (surface, user, auth metadata from Turn.meta) — bound per turn and never
// cached on the session, because the conversation is memory and authority is
// per-turn. Future tiers/step-up live here without touching the architecture.

import type { Logger } from './log.ts';

/** The identity context of the turn that initiated a tool call. */
export interface TurnContext {
  sessionId: string;
  meta: Record<string, string>;
}

/**
 * What the session's own stream showed before this call. Supplied only where
 * a check needs it (voice end_conversation); undefined everywhere else.
 */
export interface CallContext {
  /** Another tool_use started after the model's last text block this turn,
   * so its result has not been spoken to the caller yet. */
  followsUnspokenTool: boolean;
}

type PolicyDecision =
  | { behavior: 'allow'; updatedInput: Record<string, unknown> }
  | { behavior: 'deny'; message: string };

export type PolicyFn = (
  toolName: string,
  input: Record<string, unknown>,
  context: TurnContext,
  call?: CallContext,
) => PolicyDecision | Promise<PolicyDecision>;

/** The surface of turns from the shared household speaker (Home Assistant). */
const HOUSEHOLD_SURFACE = 'home-assistant';

const SHIMMER_SPOTIFY_TOOLS = [
  'search_spotify',
  'control_playback',
  'get_currently_playing',
  'get_playback_devices',
  'add_to_queue',
  'get_my_playlists',
  'get_playlist',
  'get_recently_played',
  'get_tracks',
  'create_playlist',
].map((tool) => `mcp__shimmer__${tool}`);

/** Exact tool names the household speaker may use; mcp__homeassistant__* is a prefix. */
const HOUSEHOLD_TOOLS = new Set<string>([
  'mcp__shimmer__web_search',
  'mcp__mentat__memory_read',
  'ToolSearch',
  ...SHIMMER_SPOTIFY_TOOLS,
]);

function householdAllowed(toolName: string): boolean {
  return HOUSEHOLD_TOOLS.has(toolName) || toolName.startsWith('mcp__homeassistant__');
}

/**
 * The household allowlist, as one pure check shared by the PolicyFn and the
 * PreToolUse hook: the denial message when `surface` is the household speaker
 * and `toolName` is not on its allowlist, undefined otherwise.
 */
export function householdDenial(surface: string | undefined, toolName: string): string | undefined {
  if (surface !== HOUSEHOLD_SURFACE || householdAllowed(toolName)) {
    return undefined;
  }
  return `${toolName} isn't available here: this is a shared household speaker, and that tool isn't available there.`;
}

/**
 * Decides every tool call: the interpreter-mode, voice-only and end_conversation
 * ordering rules, then the household allowlist on the home-assistant surface;
 * anything else is allowed. Logs one structured decision line per call — the
 * shipped default for a single-user daemon. Tighten by replacing the PolicyFn,
 * not by editing call sites.
 */
export function turnPolicy(logger: Logger): PolicyFn {
  return (toolName, input, context, call) => {
    const surface = context.meta.surface ?? '';
    const user = context.meta.user ?? '';
    if (
      context.meta.voice_mode === 'interpreter' &&
      toolName !== 'mcp__mentat__set_voice_mode' &&
      toolName !== 'mcp__mentat__end_conversation'
    ) {
      logger.info('permission decision', {
        tool: toolName,
        decision: 'deny',
        reason: 'interpreter mode restriction',
        session_id: context.sessionId,
        surface,
        user,
      });
      return {
        behavior: 'deny',
        message: `${toolName} is not allowed while interpreter mode is active`,
      };
    }
    if (
      (toolName === 'mcp__mentat__end_conversation' || toolName === 'mcp__mentat__set_voice_mode') &&
      surface !== 'voice'
    ) {
      logger.info('permission decision', {
        tool: toolName,
        decision: 'deny',
        reason: 'non-voice surface',
        session_id: context.sessionId,
        surface,
        user,
      });
      return {
        behavior: 'deny',
        message: `${toolName} is only allowed on the voice surface; received ${surface || 'unknown'}`,
      };
    }
    if (toolName === 'mcp__mentat__end_conversation' && call?.followsUnspokenTool === true) {
      logger.info('permission decision', {
        tool: toolName,
        decision: 'deny',
        reason: 'unspoken tool result',
        session_id: context.sessionId,
        surface,
        user,
      });
      return {
        behavior: 'deny',
        message:
          'Speak your answer to the caller first. Call end_conversation by itself only after your final spoken answer; other tool results from this step have not been spoken yet.',
      };
    }
    const householdMessage = householdDenial(context.meta.surface, toolName);
    if (householdMessage !== undefined) {
      logger.info('permission decision', {
        tool: toolName,
        decision: 'deny',
        reason: 'household allowlist',
        session_id: context.sessionId,
        surface,
        user,
      });
      return { behavior: 'deny', message: householdMessage };
    }
    logger.info('permission decision', {
      tool: toolName,
      decision: 'allow',
      session_id: context.sessionId,
      surface,
      user,
    });
    return { behavior: 'allow', updatedInput: input };
  };
}
