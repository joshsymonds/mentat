import { readFileSync } from 'node:fs';

import { expect, it } from 'vitest';

import { buildOptions } from '../src/claudecode.ts';
import { loadConfig } from '../src/config.ts';
import { nullLogger } from '../src/log.ts';
import { turnPolicy } from '../src/policy.ts';

function haPrompt(template?: string) {
  const config = loadConfig({ MENTAT_CLAUDE_BIN: '/claude', MENTAT_SYSTEM_PROMPT: template });
  const meta = { surface: 'home-assistant' };
  return buildOptions(
    { ...config, policy: turnPolicy(nullLogger), logger: nullLogger },
    () => ({ sessionId: 'ha', meta }), undefined, meta, undefined, undefined, 'Reference ends here.',
  ).systemPrompt;
}

it('ordinary HA renders the maintained spoken style', () => {
  const template = readFileSync('prompt.md', 'utf8');
  const style = readFileSync('voice/spoken-style.txt', 'utf8').trim();
  expect(template.split('{{SPOKEN_STYLE}}')).toHaveLength(2);
  const rendered = haPrompt(template);
  expect(rendered).toBe([
    template.replace('{{SPOKEN_STYLE}}', () => style),
    'Session surface: home-assistant',
    'Home Assistant tool reference',
    "The following is Home Assistant's own reference for its tools. Where it differs from the surface rules above, those rules take precedence.",
    'Reference ends here.',
  ].join('\n\n'));
  expect(rendered).toContain('reply with nothing at all');
  expect(rendered).toContain('follow-up spoken');
  expect(rendered).toContain('[spoken in: <area>]');
});

it('custom and absent prompts keep their semantics', () => {
  const custom = '  Custom {{other}}\n';
  expect(haPrompt(custom)).toMatch(/^  Custom \{\{other\}\}\n\n\nSession surface: home-assistant/);
  expect(haPrompt()).toBeUndefined();
  expect(() => haPrompt('{{SPOKEN_STYLE}}{{SPOKEN_STYLE}}')).toThrow(/repeated marker/);
});
