import assert from 'node:assert/strict';
import { test } from 'node:test';
import { Command } from '../index.js';

function chain() {
  const root = new Command('app');
  const group = root.command('tools');
  const leaf = group.command('list');
  leaf.setOptionValueWithSource('key', 'leaf', 'cli');
  return { root, group, leaf };
}

test('falsy parent values mask a known leaf source', () => {
  for (const value of [false, 0, '']) {
    const { group, leaf } = chain();
    group.setOptionValueWithSource('key', value);
    assert.equal(leaf.optsWithGlobals().key, value);
    assert.equal(leaf.getOptionValueSourceWithGlobals('key'), undefined);
    assert.equal(leaf.getOptionValueSource('key'), 'cli');
  }
});

test('outermost value wins when an intermediate source is unknown', () => {
  const { root, group, leaf } = chain();
  group.setOptionValueWithSource('key', 'group');
  root.setOptionValueWithSource('key', 'root', 'env');
  assert.equal(leaf.optsWithGlobals().key, 'root');
  assert.equal(leaf.getOptionValueSourceWithGlobals('key'), 'env');
});

test('ancestors without a matching key leave the local source intact', () => {
  const { root, leaf } = chain();
  root.setOptionValueWithSource('other', true);
  assert.equal(leaf.getOptionValueSourceWithGlobals('key'), 'cli');
  assert.equal(leaf.getOptionValueSourceWithGlobals('missing'), undefined);
});
