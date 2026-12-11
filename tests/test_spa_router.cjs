const { test } = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const root = path.join(__dirname, '../src/sql_agent/static/js/core');
const encode = code => 'data:text/javascript;base64,' + Buffer.from(code).toString('base64');
const routeUrl = encode(fs.readFileSync(path.join(root, 'spa-route.js'), 'utf8'));
const modulePromise = import(encode(fs.readFileSync(path.join(root, 'spa-router.js'), 'utf8').replace("'./spa-route.js'", JSON.stringify(routeUrl))));
const home = 'http://127.0.0.1:8010';
const tick = () => new Promise(resolve => setImmediate(resolve));

function harness() {
  const win = new EventTarget();
  win.document = new EventTarget();
  let entries = [{ href: '/', state: null }], cursor = 0;
  const location = () => new URL(entries[cursor].href, home);
  Object.defineProperty(win, 'location', { get: location });
  win.history = {
    get state() { return entries[cursor].state; },
    replaceState(state, _, href) { entries[cursor] = { state, href }; },
    pushState(state, _, href) { entries = entries.slice(0, cursor + 1); entries.push({ state, href }); cursor++; },
    go(delta) {
      cursor += delta;
      const event = new Event('popstate');
      event.state = entries[cursor].state;
      win.dispatchEvent(event);
    },
  };
  return { win, get length() { return entries.length; }, get cursor() { return cursor; } };
}

async function setup(overrides = {}) {
  const { createSpaRouter } = await modulePromise;
  const h = harness(), errors = [], log = [];
  const router = createSpaRouter({ win: h.win, onError: e => errors.push(e.message),
    prepare: async route => ({ commit: () => log.push(route.page), discard: () => log.push('discard') }), ...overrides });
  return { ...h, router, errors, log, get length() { return h.length; }, get cursor() { return h.cursor; } };
}

test('navigation commits before history; back and forward are same-document', async () => {
  const h = await setup();
  assert.equal(await h.router.navigate('/sources'), true);
  assert.equal(await h.router.navigate('/settings'), true);
  assert.equal(h.win.location.pathname, '/settings');
  assert.equal(h.length, 3);
  h.win.history.go(-1); await tick();
  assert.equal(h.router.current.page, 'sources');
  h.win.history.go(1); await tick();
  assert.equal(h.router.current.page, 'settings');
  assert.deepEqual(h.log, ['sources', 'settings', 'sources', 'settings']);
  h.router.destroy();
});

test('denied push and rejected back preserve view and history', async () => {
  let allowed = true;
  const h = await setup({canLeave: () => allowed});
  await h.router.navigate('/sources');
  allowed = false;
  assert.equal(await h.router.navigate('/settings'), false);
  h.win.history.go(-1); await tick();
  assert.equal(h.cursor, 1);
  assert.equal(h.length, 2);
  assert.equal(h.win.location.pathname, '/sources');
  assert.equal(h.router.current.page, 'sources');
  h.router.destroy();
});

test('latest preparation wins; obsolete transaction discarded', async () => {
  let release, firstSignal, discarded = 0, commits = [];
  const h = await setup({prepare: (route, {signal}) => {
    const stage = {commit: () => commits.push(route.page), discard: () => discarded++};
    if (route.page === 'sources') { firstSignal = signal; return new Promise(resolve => { release = () => resolve(stage); }); }
    return Promise.resolve(stage);
  }});
  const first = h.router.navigate('/sources'); await tick();
  const second = h.router.navigate('/settings');
  assert.equal(await second, true);
  assert.equal(firstSignal.aborted, true);
  release(); assert.equal(await first, false);
  assert.deepEqual(commits, ['settings']);
  assert.equal(discarded, 1); assert.equal(h.length, 2);
  h.router.destroy();
});

test('failed prepare and failed commit leave current URL intact', async () => {
  let discarded = 0;
  const h = await setup({prepare: async route => {
    if (route.page === 'sources') throw new Error('network');
    return { commit: () => { throw new Error('activation'); }, discard: () => discarded++ };
  }});
  assert.equal(await h.router.navigate('/sources'), false);
  assert.equal(await h.router.navigate('/settings'), false);
  assert.equal(h.router.current.page, 'workspace');
  assert.equal(h.length, 1); assert.equal(discarded, 1);
  assert.deepEqual(h.errors, ['network', 'activation']);
  h.router.destroy();
});

test('failed pop preparation restores history index', async () => {
  let fail = false;
  const h = await setup({prepare: async route => {
    if (fail && route.page === 'workspace') throw new Error('offline');
    return {commit() {}};
  }});
  await h.router.navigate('/evaluation'); fail = true;
  h.win.history.go(-1); await tick();
  assert.equal(h.cursor, 1); assert.equal(h.router.current.page, 'evaluation');
  assert.equal(h.win.location.pathname, '/evaluation');
  h.router.destroy();
});

test('guard is shared for competing push requests', async () => {
  let release, count = 0;
  const h = await setup({canLeave: () => { count++; return new Promise(resolve => { release = resolve; }); }});
  const first = h.router.navigate('/sources'); await tick();
  const second = h.router.navigate('/settings'); await tick();
  release(true);
  assert.deepEqual(await Promise.all([first, second]), [false, true]);
  assert.equal(count, 1); assert.deepEqual(h.log, ['settings']);
  h.router.destroy();
});

test('destroy invalidates pending work and detaches pop listener', async () => {
  let release, discarded = 0;
  const h = await setup({prepare: () => new Promise(resolve => { release = resolve; })});
  const result = h.router.navigate('/sources'); await tick();
  h.router.destroy();
  release({commit: () => assert.fail('stale commit'), discard: () => discarded++});
  assert.equal(await result, false); assert.equal(discarded, 1);
  assert.equal(await h.router.navigate('/settings'), false);
  assert.equal(h.length, 1);
});

test('consume a deep link without adding history and reject stale consumption', async () => {
  const h = await setup();
  const command = '/?source=orders#analysis';
  assert.equal(await h.router.navigate(command), true);
  assert.equal(h.router.replaceCurrent('/#analysis', command), true);
  assert.equal(h.length, 2);
  assert.equal(h.router.current.href, '/#analysis');
  assert.equal(await h.router.navigate('/settings'), true);
  assert.equal(h.router.replaceCurrent('/#analysis', command), false);
  h.win.history.go(-1); await tick();
  assert.equal(h.router.current.href, '/#analysis');
  assert.equal(h.win.location.search, '');
  h.router.destroy();
});

test('recheck target guard after async preparation, discard blocked stage', async () => {
  let allow = true, release, discarded = 0;
  const h = await setup({
    canEnter: () => allow,
    prepare: () => new Promise(resolve => { release = resolve; }),
  });
  const pending = h.router.navigate('/sources'); await tick();
  allow = false;
  release({commit: () => assert.fail('blocked commit'), discard: () => discarded++});
  assert.equal(await pending, false);
  assert.equal(h.router.current.page, 'workspace');
  assert.equal(discarded, 1);
  assert.equal(h.length, 1);
  h.router.destroy();
});

test('denied unmarked history entry restores the current visible URL', async () => {
  let allow = true;
  const h = await setup({canLeave: () => allow});
  h.win.history.pushState(null, '', '/#native-fragment');
  await h.router.navigate('/sources');
  allow = false;
  h.win.history.go(-1); await tick();
  assert.equal(h.router.current.href, '/sources');
  assert.equal(h.win.location.pathname, '/sources');
  assert.equal(h.win.location.hash, '');
  assert.deepEqual(h.log, ['sources']);
  h.router.destroy();
});


test('restores the browser history index after router recreation before rejecting back', async () => {
  const { createSpaRouter } = await modulePromise;
  const h = harness();
  const prepare = async route => ({commit() {}, discard() {}});
  let router = createSpaRouter({win: h.win, prepare});
  await router.navigate('/sources');
  await router.navigate('/evaluation');
  await router.navigate('/settings');
  router.destroy();

  router = createSpaRouter({win: h.win, prepare, canLeave: () => false});
  h.win.history.go(-1);
  await tick();

  assert.equal(h.cursor, 3);
  assert.equal(h.win.location.pathname, '/settings');
  assert.equal(router.current.page, 'settings');
  router.destroy();
});
