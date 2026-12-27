import assert from 'node:assert/strict';
import { test } from 'node:test';
import { Command, Option } from '../index.js';

test('a required Chinese placeholder collects all supplied values', () => {
  const cmd = new Command().exitOverride().configureOutput({ writeErr: () => {} }).option('--label <标签...>');
  cmd.parse(['--label', '甲', '乙'], { from: 'user' });
  assert.deepEqual(cmd.opts().label, ['甲', '乙']);
});

test('optional placeholders support connector punctuation and non-BMP letters', () => {
  for (const name of ['x\u203f', 'x\u{10400}', 'x\u0301']) {
    assert.equal(new Option('--tag [' + name + '...]').variadic, true);
  }
});

test('loose dots, delimiters and emoji are not variadic arguments', () => {
  for (const suffix of ['loose...', '[abc,...]', '<abc-...>', '[🙂...]', '[x..]']) {
    assert.equal(new Option('--tag ' + suffix).variadic, false);
  }
});
