const { test } = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');

const source = fs.readFileSync(path.join(__dirname, '../src/sql_agent/static/js/core/spa-request-guard.js'), 'utf8');
const modulePromise = import('data:text/javascript;base64,' + Buffer.from(source).toString('base64'));

test('only the newest overlapping refresh remains current', async () => {
  const { createLatestRequestGuard } = await modulePromise;
  const guard = createLatestRequestGuard();
  const first = guard.begin();
  const second = guard.begin();
  assert.equal(guard.isCurrent(first), false);
  assert.equal(guard.isCurrent(second), true);
});

test('navigation invalidates a pending refresh', async () => {
  const { createLatestRequestGuard } = await modulePromise;
  const guard = createLatestRequestGuard();
  const pending = guard.begin();
  guard.invalidate();
  assert.equal(guard.isCurrent(pending), false);
});

test('a refresh started after invalidation becomes current', async () => {
  const { createLatestRequestGuard } = await modulePromise;
  const guard = createLatestRequestGuard();
  const stale = guard.begin();
  guard.invalidate();
  const current = guard.begin();
  assert.equal(guard.isCurrent(stale), false);
  assert.equal(guard.isCurrent(current), true);
});
