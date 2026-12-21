const calendar: Intl.DateTimeFormatOptions = {
  weekday: 'long', month: 'long', day: 'numeric', year: 'numeric',
  hour: 'numeric', minute: '2-digit', hourCycle: 'h12',
};

function formatter(timeZone?: string): Intl.DateTimeFormat {
  if (timeZone && /^[A-Za-z]/.test(timeZone)) {
    try {
      return new Intl.DateTimeFormat('en-US', { ...calendar, timeZone });
    } catch (error) {
      if (!(error instanceof RangeError)) throw error;
    }
  }
  return new Intl.DateTimeFormat('en-US', calendar);
}

function localTime(now: Date, timeZone?: string) {
  const parts = formatter(timeZone).formatToParts(now);
  function read(type: Intl.DateTimeFormatPartTypes): string {
    const part = parts.find(p => p.type === type);
    if (!part) throw new Error(`Missing local time field ${type}`);
    return part.value;
  }
  return {
    weekday: read('weekday'), month: read('month'), day: read('day'), year: read('year'),
    clock: `${read('hour')}:${read('minute')} ${read('dayPeriod')}`,
  };
}

/** Trusted prompt text. The zone selects the clock but never appears in the text. */
export function voiceClock(now: Date, timeZone?: string): string {
  const { weekday, month, day, year, clock } = localTime(now, timeZone);
  return `Local time is ${weekday}, ${month} ${day}, ${year} at ${clock}.`;
}
