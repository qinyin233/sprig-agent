import assert from 'node:assert/strict';
import { test } from 'node:test';
import { Command, Option } from '../index.js';

function option() {
  return new Option('-h, --help', 'Usage guide').helpGroup('Details:');
}

test('partial conflicts keep a custom description without mutating a shared option', () => {
  const shared = option();
  const first = new Command().option('-h, --host <host>').addHelpOption(shared);
  const second = new Command().addHelpOption(shared);
  const firstView = first.helpInformation();
  assert.match(firstView, /Details:\n +--help +Usage guide/);
  assert.equal(firstView, first.helpInformation());
  assert.equal(shared.short, '-h');
  assert.equal(shared.long, '--help');
  assert.match(second.helpInformation(), /Details:\n +-h, --help +Usage guide/);
});

test('a long flag conflict retains only the short form in its own group', () => {
  const cmd = new Command().option('--help <topic>').addHelpOption(option());
  const output = cmd.helpInformation();
  assert.match(output, /Details:\n +-h +Usage guide/);
  assert.doesNotMatch(output, /--help +Usage guide/);
});

test('both flags occupied suppress the built-in help without an empty group', () => {
  const cmd = new Command().option('-h, --help <topic>').addHelpOption(option());
  assert.doesNotMatch(cmd.helpInformation(), /Details:|Usage guide/);
});
