import { createHash } from 'node:crypto';
import { describe, expect, it } from 'vitest';
import {
  deriveToolName, isIdentifier, MAX_TOOL_NAME, normalize, unsupportedNameReason,
} from '../../../modules/mcp_gateway/toolbox/names.js';

describe('isIdentifier', () => {
  it.each(['gh', 'a_b', 'abcdefghijklmnop'])('accepts %s', (v) => expect(isIdentifier(v)).toBe(true));
  it.each(['a', 'G', 'a__b', '1ab', 'abcdefghijklmnopq', 'a-b', '', null, 'ab\n'])('refuses %s', (v) => {
    expect(isIdentifier(v)).toBe(false);
  });
});

describe('normalize', () => {
  it('lowercases, maps the rest to _ and folds runs', () => {
    expect(normalize('Get-Issue.V2')).toBe('get_issue_v2');
    expect(normalize('__a___b__')).toBe('a_b');
    expect(normalize('!!!')).toBe('');
    expect(normalize('É')).toBe('');
  });
});

describe('unsupportedNameReason', () => {
  it.each([[''], [null], [5], ['!!!'], ['\ud800x'], ['a'.repeat(256)]])('refuses %j', (v) => {
    expect(unsupportedNameReason(v)).toBe('name');
  });
  it('counts code points, not UTF-16 units', () => {
    expect(unsupportedNameReason(`a${'😀'.repeat(254)}`)).toBeNull();
    expect(unsupportedNameReason('a'.repeat(255))).toBeNull();
  });
});

describe('deriveToolName', () => {
  it('keeps a short name', () => expect(deriveToolName('gh', 'Get-Issue')).toBe('gh__get_issue'));

  it('cuts a long name to 50 chars with the hash of the exact remote name', () => {
    const remote = `${'x'.repeat(60)}`;
    const name = deriveToolName('gh', remote);
    expect(name).toHaveLength(MAX_TOOL_NAME);
    expect(name.endsWith(`_${createHash('sha1').update(remote).digest('hex').slice(0, 6)}`)).toBe(true);
  });

  it('never leaves a double underscore at the cut', () => {
    const name = deriveToolName('gh', `${'a'.repeat(39)}_${'b'.repeat(20)}`);
    expect(name).not.toMatch(/__.*__/);
    expect(name.slice('gh__'.length)).not.toContain('__');
  });

  it('gives two names that normalize alike, and are long, two different names', () => {
    const a = deriveToolName('gh', `${'a'.repeat(60)}-`);
    const b = deriveToolName('gh', `${'a'.repeat(60)}.`);
    expect(a).not.toBe(b);
  });

  it('is deterministic', () => expect(deriveToolName('gh', 'q'.repeat(70))).toBe(deriveToolName('gh', 'q'.repeat(70))));
});
