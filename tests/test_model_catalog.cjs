const { test } = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');

// Resolve the browser import map locally so the tests exercise the actual API error handling.
const readCore = name => fs.readFileSync(path.join(__dirname, '../src/sql_agent/static/js/core', name), 'utf8');
const moduleUrl = source => 'data:text/javascript;base64,' + Buffer.from(source).toString('base64');
const modulePromise = import(moduleUrl(readCore('model-catalog.js').replace('@core/api', moduleUrl(readCore('api.js')))));

const catalog = {
  providers: [{ id: 'sample', name: 'Sample', models: ['alpha', 'beta'] }],
  active: { provider_id: 'sample', model: 'alpha' },
};
const empty = { providers: [], active: null };
const unavailable = () => Response.json({ detail: '目录暂时不可用' }, { status: 503 });

test('failed refresh retains the last good catalog and selection until a successful retry', async t => {
  const { ModelCatalogStore } = await modulePromise;
  const store = new ModelCatalogStore();
  const replies = [Response.json(catalog), unavailable(), Response.json(empty)];
  t.mock.method(globalThis, 'fetch', async () => replies.shift());
  assert.equal(await store.load(), true);

  const snapshots = [];
  const unsubscribe = store.subscribe(snapshot => snapshots.push(snapshot));
  assert.equal(await store.load(), false);
  unsubscribe();

  assert.deepEqual(store.snapshot().catalog, catalog);
  assert.deepEqual(store.getSelectedModelPayload(), { model_provider_id: 'sample', model_id: 'alpha' });
  assert.ok(snapshots.every(snapshot => snapshot.configured));
  assert.equal(snapshots.at(-1).loading, false);
  assert.equal(snapshots.at(-1).switching, false);
  assert.equal(snapshots.at(-1).loadError, '目录暂时不可用');

  // A successful empty response, unlike a failed request, really does clear the selection.
  assert.equal(await store.load(), true);
  assert.deepEqual(store.snapshot().catalog, empty);
  assert.deepEqual(store.getSelectedModelPayload(), {});
  assert.equal(store.snapshot().loadError, '');
});

test('an initial failure leaves the store unconfigured and a retry can populate it', async t => {
  const { ModelCatalogStore } = await modulePromise;
  const store = new ModelCatalogStore();
  const replies = [unavailable(), Response.json(catalog)];
  t.mock.method(globalThis, 'fetch', async () => replies.shift());
  assert.equal(await store.load(), false);
  assert.deepEqual(store.snapshot().catalog, empty);
  assert.equal(store.snapshot().configured, false);
  assert.equal(store.snapshot().loadError, '目录暂时不可用');
  assert.equal(store.isBusy(), false);

  assert.equal(await store.load(), true);
  assert.equal(store.snapshot().configured, true);
  assert.deepEqual(store.snapshot().catalog, catalog);
  assert.equal(store.snapshot().loadError, '');
});

test('a late failure cannot mark a newer successful refresh as failed', async t => {
  const { ModelCatalogStore } = await modulePromise;
  const store = new ModelCatalogStore();
  let resolveFirst;
  const pending = new Promise(resolve => { resolveFirst = resolve; });
  const replies = [pending, Response.json(catalog)];
  t.mock.method(globalThis, 'fetch', async () => replies.shift());

  const first = store.load();
  assert.equal(await store.load(), true);
  resolveFirst(unavailable());
  assert.equal(await first, false);
  assert.deepEqual(store.snapshot().catalog, catalog);
  assert.equal(store.snapshot().loadError, '');
  assert.equal(store.isBusy(), false);
});
