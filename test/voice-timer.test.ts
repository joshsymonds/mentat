import { EventEmitter, getEventListeners } from 'node:events';
import type { ServerResponse } from 'node:http';

import { describe, expect, it, onTestFinished, vi } from 'vitest';

import { nullLogger } from '../src/log.ts';
import { PhoneBridge, type PhoneOutcome } from '../src/phone.ts';
import { setPhoneTimer, timerSeconds } from '../src/voice-timer.ts';

describe('timerSeconds', () => {
  it.each<[string, number]>([
    ['set a timer for 5 minutes', 300],
    ['set a five-minute timer', 300],
    ['start a timer for a minute and thirty seconds', 90],
    ['   SET  a\ttimer FOR  five   minutes.  ', 300],
    ['Hey Mentat, could you please start a 5-minute timer for me?', 300],
    ['Mentat, set me a twenty-five minute timer, please!', 1500],
    ['Please, set a timer for twenty one minutes on my phone.', 1260],
    ['Would you set a timer for one second please?', 1],
    ['Can you set a timer for an hour?', 3600],
    ['Please could you start a timer for forty-five seconds?', 45],
    ['will you start a timer for a minute?', 60],
    ['start timer for 45 seconds', 45],
    ['set 10 minute timer', 600],
    ['start a minute timer', 60],
    ['set an eight-minute timer', 480],
    ['start a ninety‑second timer', 90],
    ['Set a timer for 90 seconds.', 90],
    ['set a timer for an hour, fifteen minutes, and 3 seconds', 4503],
    ['set a timer for 2 hours 5 minutes 10 seconds', 7510],
    ['start a 1 hour and 20 minute timer', 4800],
    ['set a timer for 1 hr, 20 mins and 12 secs.', 4812],
    ['start a timer for 2h 15m 5s', 8105],
    ['set a timer for 30sec', 30],
    ['start a timer for half an hour', 1800],
    ['set a half-hour timer', 1800],
    ['start a timer for half a minute', 30],
    ['set a timer for a minute and a half', 90],
    ['set a timer for two and a half hours', 9000],
    ['set a one-and-a-half-minute timer', 90],
    ['start a timer for one hundred and twenty seconds', 120],
    ['set a timer for twenty-three hours fifty nine minutes and fifty-nine seconds', 86_399],
    ['set a timer for twenty-four hours', 86_400],
    ['set a 1440-minute timer', 86_400],
    ['start a timer for 86400 seconds', 86_400],
  ])('recognizes %s', (question, seconds) => {
    expect(timerSeconds(question)).toBe(seconds);
  });

  it.each([
    '', 'timer', 'set a timer', 'set a timer for', 'set a timer for five',
    'five minutes', 'what time is it', 'set an alarm for five minutes',
    'stop the timer', 'reset a timer for 5 minutes', 'add 5 minutes to the timer',
    "don't set a timer for 5 minutes", 'please do not start a five-minute timer',
    'could you not set a timer for 5 minutes?', 'never set a 5 minute timer',
    'set a timer for five minutes, no, ten', 'set a timer for 5, I meant 15 minutes',
    'set a timer for 5 minutes actually 10 minutes', 'set a timer for five minutes instead',
    'set a 5 minute timer. Cancel that.', 'no, set a timer for 2 minutes',
    '"set a timer for 5 minutes"', '“Set a five-minute timer.”',
    'set a timer for "5 minutes"', "set a 'five minute' timer",
    'say set a timer for five minutes', 'could you tell me how to set a timer for 5 minutes?',
    'when I say start a timer for a minute', 'if possible later, start a timer for 10 minutes',
    'send Alex set a timer for five minutes', 'turn off the lights and set a timer for 5 minutes',
    'set a timer for five minutes and call mom', 'set a timer for 1 hour then start a 5 min timer',
    'set a timer for 5 minutes\nset a timer for 2 minutes', 'set two five minute timers',
    'set a timer for ten or fifteen minutes', 'start a timer for 5-10 minutes',
    'set a timer for about five minutes', 'set a timer for 1:30', 'set a timer at 5 pm',
    'set a timer for 5 minutes from now and every hour', 'set a timer for 5 minutes tomorrow',
    'set a tea timer for 3 minutes', 'set a five-minute egg timer',
    'set a timer for five minutes for tea', 'set a timer for a minute called break',
    'set a timer for five minutes on another phone', 'set a timer for 5 minutes for Alex',
  ])('leaves other intents, quotes and extra instructions alone (%s)', question => {
    expect(timerSeconds(question)).toBeUndefined();
  });

  it.each([
    '-5 minutes', '−5 minutes', '–5 minutes', 'minus five minutes', 'negative 5 seconds',
    'five minutes and -10 seconds', 'five minutes - 10 seconds', '1 hour -30 minutes',
    '+5 minutes', '1.5 minutes', '1,5 minutes', '5e2 seconds', '005 minutes', '0 seconds',
    'zero minutes', 'a minutes', 'an minute', 'a hour', 'one two minutes', 'six ten seconds',
    'twenty ten seconds', 'one hundred and minutes', 'two hundred three hundred seconds',
    '5minutesplease', 'five--minutes', '5\u200b minutes', '5 minutes..', '1 minute and',
    'one minute,', 'one minute and and ten seconds', '1 hour 5', 'one minute and thirty',
    'one hour, two hours', '5 minutes and 3 minutes', '1 second 1 hour', '1 hour 60 minutes',
    'a minute and 60 seconds', '1 hour 0 minutes', 'a second and a half', 'half a second',
    'one and a half minutes and a half', 'half an hour and a half', '25 hours',
    'twenty-four hours and a second', '24 hours 1 minute', '1441 minutes', '86401 seconds',
    '99999999999999999999 seconds',
  ])('rejects malformed or out-of-range durations (%s)', duration => {
    expect(timerSeconds('set a timer for ' + duration)).toBeUndefined();
    expect(timerSeconds('start a ' + duration + ' timer')).toBeUndefined();
  });

  it('bounds the input before whitespace normalization', () => {
    expect(timerSeconds('set a timer for' + ' '.repeat(10_000) + '5 minutes')).toBeUndefined();
  });
});

const unknown = "I couldn't confirm whether the timer started. Check your phone.";

describe('setPhoneTimer', () => {
  it.each<[number, string]>([
    [1, '1 second'], [90, '1 minute and 30 seconds'], [300, '5 minutes'],
    [3661, '1 hour, 1 minute, and 1 second'], [86_400, '24 hours'],
  ])('reports only the Android intent launch for %i seconds', async (seconds, duration) => {
    const dispatch = vi.fn<PhoneBridge['dispatch']>().mockResolvedValue({ detail: 'launched' });
    const { signal } = new AbortController();
    await expect(setPhoneTimer(seconds, { dispatch }, signal)).resolves.toBe(
      `I asked your phone to start a timer for ${duration}.`,
    );
    expect(dispatch.mock.calls).toStrictEqual([[{ kind: 'timer', seconds }]]);
    expect(getEventListeners(signal, 'abort')).toHaveLength(0);
  });

  it.each([0, -1, 0.5, 86_401, NaN, Infinity])('never dispatches invalid seconds (%s)', async seconds => {
    const dispatch = vi.fn<PhoneBridge['dispatch']>();
    await expect(setPhoneTimer(seconds, { dispatch })).rejects.toThrow(RangeError);
    expect(dispatch).not.toHaveBeenCalled();
  });

  it.each(['', 'started', 'ok', 'outcome unknown', 'launched: private detail', 'device locked'])(
    'does not trust unfamiliar success detail (%s)', async detail => {
      const dispatch = vi.fn<PhoneBridge['dispatch']>().mockResolvedValue({
        detail, payload: { message: 'private detail' },
      });
      await expect(setPhoneTimer(60, { dispatch })).resolves.toBe(unknown);
      expect(dispatch).toHaveBeenCalledTimes(1);
    },
  );

  it.each<[string, string]>([
    ['device locked', "Your phone is locked. I couldn't start the timer."],
    ['phone offline', "Your phone is offline. I couldn't confirm the timer."],
    ['phone busy', "Your phone is busy. I couldn't send the timer request."],
    ['no handler', "Your phone couldn't find an app to start the timer."],
    ['overlay permission missing', 'I need permission to display over other apps to start a timer.'],
    ['expired', 'The timer request expired before it could start.'],
    ['timed out: outcome unknown', unknown],
    ['outcome unknown', unknown],
    ['device locked: private detail', unknown],
    ['launched', unknown],
  ])('handles %s without retry or raw errors', async (detail, speech) => {
    const dispatch = vi.fn<PhoneBridge['dispatch']>().mockRejectedValue(new Error(detail));
    const { signal } = new AbortController();
    await expect(setPhoneTimer(300, { dispatch }, signal)).resolves.toBe(speech);
    expect(dispatch.mock.calls).toStrictEqual([[{ kind: 'timer', seconds: 300 }]]);
    expect(getEventListeners(signal, 'abort')).toHaveLength(0);
  });

  it('keeps synchronous bridge errors out of speech', async () => {
    const dispatch = vi.fn<PhoneBridge['dispatch']>(() => { throw new Error('private detail'); });
    await expect(setPhoneTimer(1, { dispatch })).resolves.toBe(unknown);
    expect(dispatch).toHaveBeenCalledTimes(1);
  });

  it('does not read arbitrary rejection values back to the caller', async () => {
    const dispatch = vi.fn<PhoneBridge['dispatch']>().mockRejectedValue('private detail');
    await expect(setPhoneTimer(60, { dispatch })).resolves.toBe(unknown);
    expect(dispatch).toHaveBeenCalledTimes(1);
  });

  it('accepts a result only on the supplied phone bridge', async () => {
    const phone = new PhoneBridge(nullLogger, { uuid: () => 'timer-id' });
    const other = new PhoneBridge(nullLogger);
    onTestFinished(() => { phone.close(); other.close(); });
    const write = vi.fn(() => true);
    phone.attach(Object.assign(new EventEmitter(), {
      write, writeHead: vi.fn(), flushHeaders: vi.fn(), end: vi.fn(), destroyed: false,
    }) as unknown as ServerResponse);

    const pending = setPhoneTimer(90, phone);
    expect(write).toHaveBeenCalledTimes(1);
    const result = { id: 'timer-id', status: 'ok', detail: 'launched' } as const;
    expect(other.complete(result)).toBe(false);
    expect(phone.complete(result)).toBe(true);
    await expect(pending).resolves.toContain('1 minute and 30 seconds');
    await expect(setPhoneTimer(90, other)).resolves.toContain('offline');
    expect(write).toHaveBeenCalledTimes(1);
  });

  it('propagates pre-dispatch cancellation without touching the phone', async () => {
    const dispatch = vi.fn<PhoneBridge['dispatch']>();
    const reason = new Error('turn ended');
    await expect(setPhoneTimer(60, { dispatch }, AbortSignal.abort(reason))).rejects.toBe(reason);
    expect(dispatch).not.toHaveBeenCalled();
  });

  it('stops waiting on abort even when the phone has yet to respond', async () => {
    const controller = new AbortController();
    let fail: (error: Error) => void = () => { throw new Error('dispatch missing'); };
    const dispatch = vi.fn<PhoneBridge['dispatch']>(() => new Promise<PhoneOutcome>((_, reject) => {
      fail = reject;
    }));
    const waiting = setPhoneTimer(30, { dispatch }, controller.signal);
    controller.abort();
    await expect(waiting).rejects.toMatchObject({ name: 'AbortError' });
    expect(getEventListeners(controller.signal, 'abort')).toHaveLength(0);
    fail(new Error('timed out: outcome unknown'));
    expect(dispatch).toHaveBeenCalledTimes(1);
  });

  it.each(['launch', 'failure'])('honors cancellation racing a %s', async outcome => {
    const controller = new AbortController();
    const dispatch = vi.fn<PhoneBridge['dispatch']>();
    if (outcome === 'launch') dispatch.mockResolvedValue({ detail: 'launched' });
    else dispatch.mockRejectedValue(new Error('phone offline'));
    const waiting = setPhoneTimer(120, { dispatch }, controller.signal);
    const reason = new Error('turn ended');
    controller.abort(reason);
    await expect(waiting).rejects.toBe(reason);
    expect(dispatch).toHaveBeenCalledTimes(1);
  });
});
