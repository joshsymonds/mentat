type Fact = 'time' | 'day' | 'date';

// Match the whole utterance. Keep quotes, code delimiters and any extra
// clauses intact so the caller can route those turns normally.
function requestedFact(question: string): Fact | undefined {
  if (question.length > 128 || /[\r\n]/.test(question)) return undefined;
  const words = question.trim().toLowerCase()
    .replaceAll('’', "'")
    .replace(/[ \t]+/g, ' ')
    .replace(/ ?[?!.]+$/, '')
    .replace(/^(?:(?:hey|ok|okay),? )?mentat,? |^hey,? /, '')
    .replace(/\bwhat'?s\b/g, 'what is')
    .replace(/\b(time|day|date)'s\b/g, '$1 is')
    .replace(/\btodays\b/g, "today's");

  const polite = words.replace(/^please,? |,? please$/g, '');
  if (polite !== words && (polite === 'time' || polite === 'date')) return polite;
  const request = polite
    .replace(/,? (?:here|(?:right )?now)$/, '')
    .replace(/^(?:(?:can|could|would|will) you (?:please )?)?tell me,? |^do you know /, '');
  if (/^what (?:local )?time (?:is it|it is)$/.test(request) ||
      /^(?:do you have|have you got) the time$/.test(request)) return 'time';

  const calendarQuestion = request.replace(/ (?:is today|today is|(?:is it|it is)(?: today)?)$/, '');
  if (calendarQuestion !== request) {
    if (/^what (?:day(?: of (?:the )?week)?|weekday)$/.test(calendarQuestion)) return 'day';
    if (/^what (?:date|day of the month)$/.test(calendarQuestion)) return 'date';
  }

  // Require a question or request before a generic noun like "the time".
  const subject = request.replace(/^what (.+) is$/, '$1').replace(/^what is /, '');
  if (subject === "today's date") return 'date';
  if (subject === words) return undefined;
  if (/^(?:the (?:current )?(?:local )?time|my local time)$/.test(subject)) return 'time';
  if (/^the (?:day(?: of the week)?|weekday)(?: today)?$/.test(subject)) return 'day';
  if (/^the (?:(?:current )?date|day of the month)(?: (?:for )?today)?$/.test(subject)) return 'date';
  return undefined;
}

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

const ordinals = [
  'first', 'second', 'third', 'fourth', 'fifth', 'sixth', 'seventh', 'eighth', 'ninth', 'tenth',
  'eleventh', 'twelfth', 'thirteenth', 'fourteenth', 'fifteenth', 'sixteenth', 'seventeenth',
  'eighteenth', 'nineteenth', 'twentieth', 'twenty-first', 'twenty-second', 'twenty-third',
  'twenty-fourth', 'twenty-fifth', 'twenty-sixth', 'twenty-seventh', 'twenty-eighth',
  'twenty-ninth', 'thirtieth', 'thirty-first',
];

/** A single spoken local fact, or undefined to leave the turn to normal routing. */
export function voiceFact(question: string, now: Date, timeZone?: string): string | undefined {
  const fact = requestedFact(question);
  if (!fact) return undefined;
  const { weekday, month, day, year, clock } = localTime(now, timeZone);
  if (fact === 'day') return `It's ${weekday}.`;
  if (fact === 'date') return `It's ${weekday}, ${month} ${ordinals[Number(day) - 1] ?? day}, ${year}.`;
  if (clock === '12:00 AM') return "It's midnight.";
  if (clock === '12:00 PM') return "It's noon.";
  return `It's ${clock}.`;
}

/** Trusted prompt text. The zone selects the clock but never appears in the text. */
export function voiceClock(now: Date, timeZone?: string): string {
  const { weekday, month, day, year, clock } = localTime(now, timeZone);
  return `Local time is ${weekday}, ${month} ${day}, ${year} at ${clock}.`;
}
