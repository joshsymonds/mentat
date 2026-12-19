import { randomUUID } from 'node:crypto';

import type { Event, Result, Turn } from './backend.ts';
import { isReservedHouseSession } from './house-session.ts';
import { recallQuestion } from './turn-context.ts';
import { history, ModelHistory } from './voice-history.ts';

/** Side channel for voice only. Never record an SDK prompt, memory, error or tool payload. */
export class TurnHistory {
  private readonly ids: { session: string; turn: string };
  private model?: ModelHistory;
  private answer?: Result;
  private partial = '';

  static open(turn: Turn, owner?: string): TurnHistory | undefined {
    if (!process.env.MENTAT_HISTORY_SOCKET) return;
    if (turn.meta?.surface === 'voice' && owner === 'josh' && turn.sessionId.startsWith('voice-android-')) {
      return new TurnHistory(turn);
    }
    if (turn.meta?.surface === 'home-assistant' &&
        (isReservedHouseSession(turn.sessionId) || turn.sessionId.startsWith('ha-'))) {
      return new TurnHistory(turn);
    }
    return;
  }

  private constructor(turn: Turn) {
    this.ids = { session: turn.sessionId, turn: turn.voiceInput?.id ?? turn.historyId ?? randomUUID() };
  }

  route(turn: Turn, sent?: { model: string; bytes: number }): void {
    const question = recallQuestion(turn);
    if (sent) {
      this.model?.finish();
      this.model = new ModelHistory(this.ids.session, this.ids.turn, sent.model);
    }
    history({
      ...this.ids, event: sent ? 'route.model' : 'route.local',
      ...(sent && { model: sent.model, metrics: { sent_bytes: sent.bytes } }),
      ...(question !== undefined && { text: question }),
    });
  }

  observe(raw: unknown): void {
    this.model?.observe(raw);
  }

  output(event: Event): void {
    if (event.kind === 'done') this.answer = event.result;
    if (event.kind === 'textDelta' && this.partial.length < 65536) this.partial += event.text;
  }

  finish(summary: Record<string, unknown>): void {
    this.model?.finish();
    const metrics: Record<string, number> = {};
    for (const [key, value] of Object.entries(summary)) {
      if (typeof value === 'number') metrics[key] = value;
    }
    const answer = this.answer;
    if (answer) {
      const { usage } = answer;
      Object.assign(metrics, {
        cost_usd: answer.costUsd, input_tokens: usage.inputTokens, output_tokens: usage.outputTokens,
        cache_read_input_tokens: usage.cacheReadInputTokens, cache_creation_input_tokens: usage.cacheCreationInputTokens,
      });
    }
    const text = answer?.isError ? undefined : answer?.text ?? (this.partial || undefined);
    history({
      ...this.ids, event: 'turn.result', metrics,
      outcome: answer?.isError || summary.outcome === 'error' ? 'error' : answer ? 'done' : 'abandoned',
      ...(text !== undefined && { text }),
    });
  }
}
