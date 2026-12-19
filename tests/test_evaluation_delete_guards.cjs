const {test} = require('node:test');
const assert = require('node:assert/strict');
const path = require('node:path');
const {pathToFileURL} = require('node:url');

function deferred() {
  let resolve, reject;
  const promise = new Promise((res, rej) => { resolve = res; reject = rej; });
  return {promise, resolve, reject};
}

class FakeClassList {
  constructor(el) { this.el = el; }
  _set() { return new Set(this.el.className.split(/\s+/).filter(Boolean)); }
  add(...names) { const s = this._set(); names.forEach(n => s.add(n)); this.el.className = [...s].join(' '); }
  remove(...names) { const s = this._set(); names.forEach(n => s.delete(n)); this.el.className = [...s].join(' '); }
  toggle(name, force) {
    const s = this._set();
    const on = force === undefined ? !s.has(name) : Boolean(force);
    if (on) s.add(name); else s.delete(name);
    this.el.className = [...s].join(' ');
    return on;
  }
  contains(name) { return this._set().has(name); }
}

class FakeEl {
  constructor(tag = 'div', id = null) {
    this.tagName = tag.toUpperCase();
    this.id = id;
    this.children = [];
    this.parentNode = null;
    this.attributes = {};
    this.dataset = {};
    this.style = {};
    this.handlers = {};
    this.className = '';
    this.classList = new FakeClassList(this);
    this.disabled = false;
    this.hidden = false;
    this.checked = false;
    this.open = false;
    this.type = '';
    this.value = '';
    this.title = '';
    this.selectedIndex = -1;
    this._text = '';
    if (tag === 'table') {
      this.tBodies = [new FakeEl('tbody')];
      this.tBodies[0].parentNode = this;
    }
  }
  get parentElement() { return this.parentNode; }
  get options() {
    return this.children;
  }
  append(...nodes) {
    for (const node of nodes) {
      if (node && typeof node === 'object') node.parentNode = this;
      this.children.push(node);
    }
  }
  prepend(...nodes) {
    for (const node of [...nodes].reverse()) {
      if (node && typeof node === 'object') node.parentNode = this;
      this.children.unshift(node);
    }
  }
  replaceChildren(...nodes) {
    this.children = [];
    this._text = '';
    this.append(...nodes);
    if (this.tagName === 'SELECT') {
      const hasValue = this.children.some(opt => opt && opt.value === this.value);
      if (!hasValue && this.children.length) this.selectedIndex = 0;
    }
  }
  set textContent(v) {
    this._text = v == null ? '' : String(v);
    this.children = [];
  }
  get textContent() {
    return this._text + this.children.map(c => (typeof c === 'string' ? c : c.textContent)).join('');
  }
  setAttribute(k, v) {
    const str = String(v);
    this.attributes[k] = str;
    if (k === 'class') this.className = str;
    if (k === 'id') this.id = str;
  }
  removeAttribute(k) { delete this.attributes[k]; }
  hasAttribute(k) {
    if (k === 'data-case-edit') return Object.prototype.hasOwnProperty.call(this.dataset, 'caseEdit');
    if (k === 'data-case-delete') return Object.prototype.hasOwnProperty.call(this.dataset, 'caseDelete');
    return Object.prototype.hasOwnProperty.call(this.attributes, k);
  }
  addEventListener(type, fn) {
    (this.handlers[type] ||= []).push(fn);
  }
  async dispatch(type, extra = {}) {
    let defaultPrevented = false;
    const event = {
      type, target: extra.target || this, currentTarget: this, ...extra,
      preventDefault() { defaultPrevented = true; },
      get defaultPrevented() { return defaultPrevented; }
    };
    for (const fn of (this.handlers[type] || [])) {
      await fn(event);
    }
    return event;
  }
  focus() {}
  showModal() { this.open = true; }
  close() { this.open = false; }
  _all() {
    const out = [];
    for (const child of this.children) {
      if (child && typeof child === 'object') {
        out.push(child, ...child._all());
      }
    }
    return out;
  }
  closest(selector) {
    let cur = this;
    while (cur) {
      if (matches(cur, selector)) return cur;
      cur = cur.parentNode;
    }
    return null;
  }
  querySelectorAll(selector) {
    const selectors = selector.split(',').map(s => s.trim()).filter(Boolean);
    return this._all().filter(node => selectors.some(sel => matches(node, sel)));
  }
  querySelector(selector) { return this.querySelectorAll(selector)[0] || null; }
}

function matches(el, selector) {
  if (selector === 'input' || selector === 'input[type=checkbox]') {
    return el.tagName === 'INPUT' && (selector === 'input' || el.type === 'checkbox');
  }
  if (selector === '[data-case-edit]') return el.hasAttribute('data-case-edit');
  if (selector === '[data-case-delete]') return el.hasAttribute('data-case-delete');
  if (selector === '[data-current-elapsed]') return Boolean(el.dataset.currentElapsed);
  if (selector === '.eval-history-item') return el.classList.contains('eval-history-item');
  if (selector.startsWith('.')) return el.classList.contains(selector.slice(1));
  return false;
}

async function makeHarness({datasets, casesByDataset, initialRun = null, fetchHandler = null, workbench = false}) {
  const byId = new Map();
  const root = new FakeEl('body');
  const selectIds = new Set([
    'eval-dataset-select', 'eval-category', 'eval-case-model',
    'eval-filter-status', 'eval-history-mode', 'eval-history-status', 'eval-history-sort'
  ]);
  const tableIds = new Set(['eval-comparison', 'eval-case-table']);
  function ensureEl(id) {
    if (!byId.has(id)) {
      const tag = tableIds.has(id) ? 'table' : selectIds.has(id) ? 'select' : 'div';
      const el = new FakeEl(tag, id);
      if (id === 'eval-category' || id === 'eval-filter-status' ||
          id === 'eval-history-mode' || id === 'eval-history-status') {
        el.value = 'all';
      } else if (id === 'eval-history-sort') {
        el.value = 'desc';
      } else if (id === 'eval-notice' || id === 'eval-selection-toast') {
        el.hidden = true;
      }
      byId.set(id, el);
      root.append(el);
    }
    return byId.get(id);
  }

  let runState = initialRun;
  const calls = [];
  const confirmQueue = [];
  const intervals = [];

  const document = {
    handlers: {},
    createElement: tag => new FakeEl(tag),
    getElementById: id => ensureEl(id),
    querySelectorAll: selector => root.querySelectorAll(selector),
    querySelector: selector => root.querySelector(selector),
    addEventListener(type, fn) { (this.handlers[type] ||= []).push(fn); }
  };

  async function defaultFetch(url, options = {}) {
    const method = (options.method || 'GET').toUpperCase();
    calls.push({method, url, body: options.body ? JSON.parse(options.body) : null});

    if (fetchHandler) {
      const custom = await fetchHandler({method, url, options, calls, setRun: r => { runState = r; }});
      if (custom) return custom;
    }

    const ok = (payload, status = 200) => ({
      ok: status >= 200 && status < 300,
      status,
      json: async () => payload
    });

    if (url === '/api/model-catalog' && method === 'GET') {
      return ok({providers: [{id: 'p1', name: 'OpenAI', models: ['gpt-test']}], active: {provider_id: 'p1', model: 'gpt-test'}});
    }
    if (url === '/api/sources' && method === 'GET') {
      return ok([
        {id: 'src1', name: 'Sales', archived: false},
        {id: 'src2', name: 'Finance', archived: false}
      ]);
    }
    if (url === '/api/evaluation/datasets' && method === 'GET') {
      return ok({
        items: [...datasets.values()].map(d => ({
          id: d.id, name: d.name, source_id: d.source_id, source_name: d.source_id === 'src2' ? 'Finance' : 'Sales',
          case_count: (casesByDataset.get(d.id) || []).length,
          needs_confirmation_count: 0, stale: false, source_available: true, source_archived: false
        }))
      });
    }
    const dsMatch = url.match(/^\/api\/evaluation\/datasets\/([^/]+)$/);
    if (dsMatch && method === 'GET') {
      const ds = datasets.get(dsMatch[1]);
      if (!ds) return ok({detail: '自定义测试集不存在。'}, 404);
      const list = casesByDataset.get(ds.id) || [];
      return ok({
        dataset: {
          ...ds,
          source_name: ds.source_id === 'src2' ? 'Finance' : 'Sales',
          case_count: list.length,
          needs_confirmation_count: 0,
          stale: false,
          source_available: true,
          source_archived: false,
          cases: list
        }
      });
    }
    if (dsMatch && method === 'DELETE') {
      if (runState && ['running', 'cancelling'].includes(runState.status)) {
        return ok({detail: '评估任务正在运行或停止中，请等待任务结束后再删除测试集。'}, 409);
      }
      if (!datasets.has(dsMatch[1])) return ok({detail: '自定义测试集不存在。'}, 404);
      datasets.delete(dsMatch[1]);
      casesByDataset.delete(dsMatch[1]);
      return ok({deleted: true});
    }
    const caseMatch = url.match(/^\/api\/evaluation\/datasets\/([^/]+)\/cases\/([^/]+)$/);
    if (caseMatch && method === 'DELETE') {
      if (runState && ['running', 'cancelling'].includes(runState.status)) {
        return ok({detail: '评估任务正在运行或停止中，请等待任务结束后再删除测试题。'}, 409);
      }
      const list = casesByDataset.get(caseMatch[1]);
      if (!list) return ok({detail: '自定义测试集不存在。'}, 404);
      const next = list.filter(item => item.id !== caseMatch[2]);
      if (next.length === list.length) return ok({detail: '测试题不存在。'}, 404);
      casesByDataset.set(caseMatch[1], next);
      return ok({deleted: true});
    }
    if (url.startsWith('/api/evaluation/history') && method === 'GET') return ok({items: []});
    if (url === '/api/evaluation/cases' && method === 'GET') return ok({safety_cases: [], safety_count: 22});
    if (url === '/api/evaluation/run' && method === 'GET') return ok({run: runState});
    if (url === '/api/evaluation/run' && method === 'POST') {
      runState = {
        id: 'run1', mode: 'safety', status: 'running', phase: 'safety',
        created_at: new Date().toISOString(), progress: {completed: 0, total: 22}, models: [], case_ids: [], safety: []
      };
      return ok({run: runState}, 202);
    }
    throw new Error(`Unexpected fetch: ${method} ${url}`);
  }

  const windowObj = {
    addEventListener() {},
    confirm: () => true,
    showConfirmDialog: async opts => {
      if (confirmQueue.length) {
        const next = confirmQueue.shift();
        return typeof next === 'function' ? await next(opts) : next;
      }
      return true;
    }
  };

  const controllerUrl = pathToFileURL(
    path.join(__dirname, '../src/datalens/static/js/core/evaluation-controller.js')
  ).href;
  const {createEvaluationController} = await import(controllerUrl);
  const controller = createEvaluationController({
    document,
    workbench,
    window: windowObj,
    fetch: defaultFetch,
    showConfirmDialog: windowObj.showConfirmDialog,
    setInterval: (fn, ms) => { intervals.push({fn, ms}); return intervals.length; },
    clearInterval: () => {},
  });

  return {
    el: ensureEl,
    calls,
    confirmQueue,
    intervals,
    controller,
    setRun: next => { runState = next; },
    pollNow: () => intervals[0].fn(),
    flush: async () => {
      await controller.ready.catch(() => {});
      for (let i = 0; i < 4; i++) {
        await new Promise(resolve => setImmediate(resolve));
      }
    }
  };
}

function baseFixture() {
  const datasets = new Map([
    ['ds1', {id: 'ds1', name: 'Set One', source_id: 'src1'}],
    ['ds2', {id: 'ds2', name: 'Set Two', source_id: 'src1'}],
    ['ds3', {id: 'ds3', name: 'Finance Set', source_id: 'src2'}]
  ]);
  const casesByDataset = new Map([
    ['ds1', [{id: 'c1', question: 'Q1', category: '聚合', reference_sql: 'SELECT 1', expected_result: {columns: ['a'], rows: [[1]]}, answer_format: 'scalar'}]],
    ['ds2', [{id: 'c2', question: 'Q2', category: '聚合', reference_sql: 'SELECT 2', expected_result: {columns: ['a'], rows: [[2]]}, answer_format: 'scalar'}]],
    ['ds3', [{id: 'c3', question: 'Q3', category: '聚合', reference_sql: 'SELECT 3', expected_result: {columns: ['a'], rows: [[3]]}, answer_format: 'scalar'}]]
  ]);
  return {datasets, casesByDataset};
}

async function startSourceSwitch(h, sourceId) {
  if (h.el('eval-source-menu').hidden) {
    await h.el('eval-source-switch').dispatch('click');
  } else {
    await h.el('eval-source-switch').dispatch('click');
    await h.el('eval-source-switch').dispatch('click');
  }
  const opt = h.el('eval-source-menu').children.find(node => node.dataset?.sourceId === sourceId);
  assert.ok(opt, `source option ${sourceId} must exist`);
  return {done: opt.dispatch('click')};
}

test('normal deleteCase and deleteDataset issue single DELETE and clear UI', async () => {
  const {datasets, casesByDataset} = baseFixture();
  const h = await makeHarness({datasets, casesByDataset});
  await h.flush();

  const caseDeleteBtn = h.el('eval-case-list').querySelector('[data-case-delete]');
  assert.ok(caseDeleteBtn);
  await h.el('eval-case-list').dispatch('click', {target: caseDeleteBtn});
  await h.flush();

  const deleteCallsAfterCase = h.calls.filter(c => c.method === 'DELETE');
  assert.equal(deleteCallsAfterCase.length, 1);
  assert.equal(deleteCallsAfterCase[0].url, '/api/evaluation/datasets/ds1/cases/c1');
  assert.equal(h.el('eval-selection-toast').hidden, true);
  assert.equal(h.el('eval-case-list').querySelectorAll('[data-case-delete]').length, 0);

  await h.el('eval-dataset-delete').dispatch('click');
  await h.flush();

  const deleteCalls = h.calls.filter(c => c.method === 'DELETE');
  assert.equal(deleteCalls.length, 2);
  assert.equal(deleteCalls[1].url, '/api/evaluation/datasets/ds1');
  assert.equal(datasets.has('ds1'), false);
  assert.equal(h.el('eval-selection-toast').hidden, true);
});

for (const status of ['running', 'cancelling']) {
  test(`blocks deleteDataset and deleteCase when another tab starts eval (${status}) during open confirm`, async () => {
    const {datasets, casesByDataset} = baseFixture();
    const h = await makeHarness({datasets, casesByDataset});
    await h.flush();

    const dsDialog = deferred();
    h.confirmQueue.push(() => dsDialog.promise);
    const pendingDs = h.el('eval-dataset-delete').dispatch('click');
    await h.flush();

    h.setRun({
      id: 'other-tab-run', mode: 'safety', status, phase: 'safety',
      created_at: new Date().toISOString(), progress: {completed: 0, total: 22}, models: [], case_ids: [], safety: []
    });
    await h.pollNow();
    await h.flush();

    dsDialog.resolve(true);
    await pendingDs;

    assert.equal(h.calls.filter(c => c.method === 'DELETE').length, 0);
    assert.equal(h.el('eval-selection-toast').hidden, false);
    assert.match(h.el('eval-selection-toast').textContent, /评估任务正在运行或停止中/);
    assert.equal(h.el('eval-dataset-delete').disabled, false);

    // Recover idle state to open case confirm dialog, then start eval again while open.
    h.setRun({
      id: 'other-tab-run', mode: 'safety', status: 'completed', phase: 'finished',
      created_at: new Date().toISOString(), progress: {completed: 22, total: 22}, models: [], case_ids: [], safety: []
    });
    await h.pollNow();
    await h.flush();

    const caseBtn = h.el('eval-case-list').querySelector('[data-case-delete]');
    const caseDialog = deferred();
    h.confirmQueue.push(() => caseDialog.promise);
    const pendingCase = h.el('eval-case-list').dispatch('click', {target: caseBtn});
    await h.flush();

    h.setRun({
      id: 'other-tab-run-2', mode: 'live', status, phase: 'evaluating',
      created_at: new Date().toISOString(), progress: {completed: 0, total: 1}, models: [], case_ids: [], safety: []
    });
    await h.pollNow();
    await h.flush();

    caseDialog.resolve(true);
    await pendingCase;

    assert.equal(h.calls.filter(c => c.method === 'DELETE').length, 0);
    assert.match(h.el('eval-selection-toast').textContent, /评估任务正在运行或停止中/);
    assert.equal(h.el('eval-case-list').querySelector('[data-case-delete]').disabled, false);
  });
}

for (const targetKind of ['dataset', 'case']) {
  test(`409 delete conflict for ${targetKind} preserves error notice when an in-flight ordinary poll fails`, async () => {
    const {datasets, casesByDataset} = baseFixture();
    const stalePoll = deferred();
    let runGetCount = 0;

    const h = await makeHarness({
      datasets,
      casesByDataset,
      fetchHandler: async ({method, url}) => {
        if (url === '/api/evaluation/run' && method === 'GET') {
          runGetCount += 1;
          if (runGetCount === 2) {
            return await stalePoll.promise;
          }
          if (runGetCount >= 3) {
            return {
              ok: true,
              status: 200,
              json: async () => ({
                run: {
                  id: 'tab2', mode: 'safety', status: 'running', phase: 'safety',
                  created_at: new Date().toISOString(), progress: {completed: 1, total: 22}, models: [], case_ids: [], safety: []
                }
              })
            };
          }
        }
        return null;
      }
    });
    await h.flush();

    // Start an in-flight ordinary poll that will reject with a network error AFTER 409 queues a refresh.
    const stalePollPromise = h.pollNow();
    h.setRun({
      id: 'tab2', mode: 'safety', status: 'running', phase: 'safety',
      created_at: new Date().toISOString(), progress: {completed: 0, total: 22}, models: [], case_ids: [], safety: []
    });

    if (targetKind === 'dataset') {
      await h.el('eval-dataset-delete').dispatch('click');
    } else {
      const caseBtn = h.el('eval-case-list').querySelector('[data-case-delete]');
      await h.el('eval-case-list').dispatch('click', {target: caseBtn});
    }
    await h.flush();

    assert.match(h.el('eval-selection-toast').textContent, /评估任务正在运行或停止中/);
    assert.equal(datasets.has('ds1'), true);
    assert.equal(casesByDataset.get('ds1').length, 1);

    // Stale poll fails with network error; must NOT overwrite the 409 notice and must run queued refresh once.
    stalePoll.reject(new Error('network timeout'));
    await stalePollPromise;
    await h.flush();

    assert.equal(runGetCount, 3, 'exactly one queued refresh should run after stale poll settles');
    assert.equal(h.el('eval-dataset-delete').disabled, false);
    assert.equal(h.el('eval-case-list').querySelector('[data-case-delete]').disabled, false);
    assert.match(h.el('eval-selection-toast').textContent, /评估任务正在运行或停止中/);
    assert.doesNotMatch(h.el('eval-selection-toast').textContent, /无法读取评估状态/);
  });
}

test('blocks deletion while page is locally busy starting an evaluation', async () => {
  const {datasets, casesByDataset} = baseFixture();
  const postRun = deferred();
  const h = await makeHarness({
    datasets,
    casesByDataset,
    fetchHandler: async ({method, url}) => {
      if (url === '/api/evaluation/run' && method === 'POST') return await postRun.promise;
      return null;
    }
  });
  await h.flush();

  const startPromise = h.el('eval-safety-start').dispatch('click');
  await h.flush();

  // Bypass disabled button attribute to invoke handler directly while state.busy === true.
  await h.el('eval-dataset-delete').dispatch('click');
  assert.equal(h.calls.filter(c => c.method === 'DELETE').length, 0);
  assert.match(h.el('eval-selection-toast').textContent, /正在处理评估操作/);

  const caseBtn = h.el('eval-case-list').querySelector('[data-case-delete]');
  await h.el('eval-case-list').dispatch('click', {target: caseBtn});
  assert.equal(h.calls.filter(c => c.method === 'DELETE').length, 0);
  assert.match(h.el('eval-selection-toast').textContent, /正在处理评估操作/);

  postRun.resolve({
    ok: true,
    status: 202,
    json: async () => ({
      run: {
        id: 'local-run', mode: 'safety', status: 'running', phase: 'safety',
        created_at: new Date().toISOString(), progress: {completed: 0, total: 22}, models: [], case_ids: [], safety: []
      }
    })
  });
  await startPromise;
});

for (const targetKind of ['dataset', 'case']) {
  test(`blocks ${targetKind} deletion when switching source before confirm or while confirm dialog is open`, async () => {
    const {datasets, casesByDataset} = baseFixture();
    let pendingDs3 = deferred();
    const h = await makeHarness({
      datasets,
      casesByDataset,
      fetchHandler: async ({method, url}) => {
        if (url === '/api/evaluation/datasets/ds3' && method === 'GET') return await pendingDs3.promise;
        return null;
      }
    });
    await h.flush();

    // Path A: User switches source to src2; BEFORE GET /ds3 returns, clicks delete on stale src1 UI.
    const switchA = await startSourceSwitch(h, 'src2');
    await h.flush();

    if (targetKind === 'dataset') {
      await h.el('eval-dataset-delete').dispatch('click');
    } else {
      const caseBtn = h.el('eval-case-list').querySelector('[data-case-delete]');
      await h.el('eval-case-list').dispatch('click', {target: caseBtn});
    }
    assert.equal(h.calls.filter(c => c.method === 'DELETE').length, 0);
    assert.match(h.el('eval-selection-toast').textContent, /数据源或测试集正在切换/);
    assert.equal(datasets.has('ds1'), true);
    assert.equal(casesByDataset.get('ds1').length, 1);

    pendingDs3.resolve({
      ok: true,
      status: 200,
      json: async () => ({
        dataset: {
          id: 'ds3', name: 'Finance Set', source_id: 'src2', source_name: 'Finance',
          case_count: 1, needs_confirmation_count: 0, stale: false, source_available: true, source_archived: false,
          cases: casesByDataset.get('ds3')
        }
      })
    });
    await switchA.done;
    await h.flush();

    // Switch back to src1 (instant) for Path B.
    await (await startSourceSwitch(h, 'src1')).done;
    await h.flush();

    // Path B: Open confirm dialog for ds1/c1, THEN switch source to src2 while dialog is open, then confirm!
    pendingDs3 = deferred();
    const confirmDialog = deferred();
    h.confirmQueue.push(() => confirmDialog.promise);
    const caseBtn = h.el('eval-case-list').querySelector('[data-case-delete]');
    const delPromise = targetKind === 'dataset'
      ? h.el('eval-dataset-delete').dispatch('click')
      : h.el('eval-case-list').dispatch('click', {target: caseBtn});
    await h.flush();

    const switchB = await startSourceSwitch(h, 'src2');
    await h.flush();

    confirmDialog.resolve(true);
    await delPromise;
    await h.flush();

    assert.equal(h.calls.filter(c => c.method === 'DELETE').length, 0);
    assert.match(h.el('eval-selection-toast').textContent, /当前数据源或测试集已切换/);
    assert.equal(datasets.has('ds1'), true);
    assert.equal(casesByDataset.get('ds1').length, 1);

    pendingDs3.resolve({
      ok: true,
      status: 200,
      json: async () => ({
        dataset: {
          id: 'ds3', name: 'Finance Set', source_id: 'src2', source_name: 'Finance',
          case_count: 1, needs_confirmation_count: 0, stale: false, source_available: true, source_archived: false,
          cases: casesByDataset.get('ds3')
        }
      })
    });
    await switchB.done;
    await h.flush();
  });
}

for (const targetKind of ['dataset', 'case']) {
  test(`blocks ${targetKind} deletion when dataset selector switches within same source during confirm`, async () => {
    const {datasets, casesByDataset} = baseFixture();
    const pendingDs2 = deferred();
    const h = await makeHarness({
      datasets,
      casesByDataset,
      fetchHandler: async ({method, url}) => {
        if (url === '/api/evaluation/datasets/ds2' && method === 'GET') return await pendingDs2.promise;
        return null;
      }
    });
    await h.flush();

    const confirmDialog = deferred();
    h.confirmQueue.push(() => confirmDialog.promise);
    const caseBtn = h.el('eval-case-list').querySelector('[data-case-delete]');
    const delPromise = targetKind === 'dataset'
      ? h.el('eval-dataset-delete').dispatch('click')
      : h.el('eval-case-list').dispatch('click', {target: caseBtn});
    await h.flush();

    h.el('eval-dataset-select').value = 'ds2';
    const switchDsPromise = h.el('eval-dataset-select').dispatch('change');
    confirmDialog.resolve(true);
    await delPromise;
    await h.flush();

    assert.equal(h.calls.filter(c => c.method === 'DELETE').length, 0);
    assert.match(h.el('eval-selection-toast').textContent, /当前数据源或测试集已切换/);

    pendingDs2.resolve({
      ok: true,
      status: 200,
      json: async () => ({
        dataset: {
          id: 'ds2', name: 'Set Two', source_id: 'src1', source_name: 'Sales',
          case_count: 1, needs_confirmation_count: 0, stale: false, source_available: true, source_archived: false,
          cases: casesByDataset.get('ds2')
        }
      })
    });
    await switchDsPromise;
    await h.flush();
  });
}

for (const targetKind of ['dataset', 'case']) {
  test(`409 refresh queued while busy issues only one GET after busy clears for ${targetKind}`, async () => {
    const {datasets, casesByDataset} = baseFixture();
    const stalePoll = deferred();
    const deleteGate = deferred();
    const postRun = deferred();
    let runGetCount = 0;

    const h = await makeHarness({
      datasets,
      casesByDataset,
      fetchHandler: async ({method, url}) => {
        if (url === '/api/evaluation/run' && method === 'GET') {
          runGetCount += 1;
          if (runGetCount === 2) return await stalePoll.promise;
          if (runGetCount >= 3) {
            return {
              ok: true,
              status: 200,
              json: async () => ({
                run: {
                  id: 'tab2', mode: 'safety', status: 'running', phase: 'safety',
                  created_at: new Date().toISOString(), progress: {completed: 1, total: 22}, models: [], case_ids: [], safety: []
                }
              })
            };
          }
        }
        if (url === '/api/evaluation/run' && method === 'POST') return await postRun.promise;
        if (method === 'DELETE' && url.startsWith('/api/evaluation/datasets/ds1')) {
          return await deleteGate.promise;
        }
        return null;
      }
    });
    await h.flush();
    assert.equal(runGetCount, 1);

    // 1. Ordinary poll is in-flight.
    const stalePollPromise = h.pollNow();
    // 2. Delete dialog confirms and DELETE request is in-flight BEFORE busy is set.
    const caseBtn = h.el('eval-case-list').querySelector('[data-case-delete]');
    const delPromise = targetKind === 'dataset'
      ? h.el('eval-dataset-delete').dispatch('click')
      : h.el('eval-case-list').dispatch('click', {target: caseBtn});
    await h.flush();

    // 3. Another action on this page enters state.busy via start('safety').
    const startPromise = h.el('eval-safety-start').dispatch('click');
    await h.flush();

    // 4. DELETE settles with 409 while both pollBusy and busy are true -> queues refreshStatus.
    deleteGate.resolve({
      ok: false,
      status: 409,
      json: async () => ({detail: '评估任务正在运行或停止中，请等待任务结束后再删除。'})
    });
    await delPromise;
    await h.flush();
    assert.match(h.el('eval-selection-toast').textContent, /评估任务正在运行或停止中/);

    // 5. In-flight ordinary poll fails BEFORE busy clears -> preserves 409 notice and keeps queue.
    stalePoll.reject(new Error('network timeout'));
    await stalePollPromise;
    await h.flush();
    assert.equal(runGetCount, 2);
    assert.match(h.el('eval-selection-toast').textContent, /评估任务正在运行或停止中/);
    assert.doesNotMatch(h.el('eval-selection-toast').textContent, /无法读取评估状态/);

    // 6. start() finishes (e.g. another tab had already started -> 409 or active run) and calls refreshStatus() in finally.
    postRun.resolve({
      ok: true,
      status: 202,
      json: async () => ({
        run: {
          id: 'tab2', mode: 'safety', status: 'running', phase: 'safety',
          created_at: new Date().toISOString(), progress: {completed: 0, total: 22}, models: [], case_ids: [], safety: []
        }
      })
    });
    await startPromise;
    await h.flush();

    // Expect EXACTLY 1 status GET after busy clears (total 3, NOT 4!).
    assert.equal(runGetCount, 3, 'busy clear must consume queued refresh in a single GET');
    assert.match(h.el('eval-selection-toast').textContent, /评估任务正在运行或停止中/);
    assert.doesNotMatch(h.el('eval-selection-toast').textContent, /无法读取评估状态/);
    assert.equal(h.el('eval-dataset-delete').disabled, false);
    assert.equal(h.el('eval-case-list').querySelector('[data-case-delete]').disabled, false);
  });
}

for (const targetKind of ['dataset', 'case']) {
  test(`deduplicates rapid ${targetKind} delete triggers and restores deletion after evaluation completes`, async () => {
    const {datasets, casesByDataset} = baseFixture();
    if (targetKind === 'case') {
      casesByDataset.set('ds1', [
        ...casesByDataset.get('ds1'),
        {id: 'c1b', question: 'Q1b', category: '聚合', reference_sql: 'SELECT 11', expected_result: {columns: ['a'], rows: [[11]]}, answer_format: 'scalar'}
      ]);
    }
    const deleteGate = deferred();
    const h = await makeHarness({
      datasets,
      casesByDataset,
      fetchHandler: async ({method, url}) => {
        if (targetKind === 'case' && url === '/api/evaluation/datasets/ds1/cases/c1' && method === 'DELETE') {
          await deleteGate.promise;
          casesByDataset.set('ds1', casesByDataset.get('ds1').filter(item => item.id !== 'c1'));
          return {ok: true, status: 200, json: async () => ({deleted: true})};
        }
        if (targetKind === 'dataset' && url === '/api/evaluation/datasets/ds1' && method === 'DELETE') {
          await deleteGate.promise;
          datasets.delete('ds1');
          casesByDataset.delete('ds1');
          return {ok: true, status: 200, json: async () => ({deleted: true})};
        }
        return null;
      }
    });
    await h.flush();

    const caseBtn = h.el('eval-case-list').querySelector('[data-case-delete]');
    const firstClick = targetKind === 'dataset'
      ? h.el('eval-dataset-delete').dispatch('click')
      : h.el('eval-case-list').dispatch('click', {target: caseBtn});
    await h.flush();

    if (targetKind === 'dataset') {
      assert.equal(h.el('eval-dataset-delete').disabled, false);
      await h.el('eval-dataset-delete').dispatch('click');
    } else {
      assert.equal(h.el('eval-case-list').querySelector('[data-case-delete]').disabled, false);
      await h.el('eval-case-list').dispatch('click', {target: caseBtn});
    }
    assert.equal(h.calls.filter(c => c.method === 'DELETE').length, 1);
    assert.match(h.el('eval-selection-toast').textContent, /删除请求正在处理/);

    deleteGate.resolve();
    await firstClick;
    await h.flush();

    // Start another run; delete remains clickable but is guarded until the run completes.
    h.setRun({
      id: 'run-recovery', mode: 'safety', status: 'running', phase: 'safety',
      created_at: new Date().toISOString(), progress: {completed: 0, total: 22}, models: [], case_ids: [], safety: []
    });
    await h.pollNow();
    await h.flush();
    assert.equal(h.el('eval-dataset-delete').disabled, false);
    if (targetKind === 'case') {
      assert.equal(h.el('eval-case-list').querySelector('[data-case-delete]').disabled, false);
    }

    h.setRun({
      id: 'run-recovery', mode: 'safety', status: 'completed', phase: 'finished',
      created_at: new Date().toISOString(), progress: {completed: 22, total: 22}, models: [], case_ids: [], safety: []
    });
    await h.pollNow();
    await h.flush();
    assert.equal(h.el('eval-dataset-delete').disabled, false);

    if (targetKind === 'case') {
      const remainingCaseBtn = h.el('eval-case-list').querySelector('[data-case-delete]');
      assert.ok(remainingCaseBtn);
      assert.equal(remainingCaseBtn.dataset.caseDelete, 'c1b');
      assert.equal(remainingCaseBtn.disabled, false);
      await h.el('eval-case-list').dispatch('click', {target: remainingCaseBtn});
      await h.flush();
      const caseDeletes = h.calls.filter(c => c.method === 'DELETE' && c.url.endsWith('/cases/c1b'));
      assert.equal(caseDeletes.length, 1);
      assert.deepEqual(casesByDataset.get('ds1'), []);
    } else {
      await h.el('eval-dataset-delete').dispatch('click');
      await h.flush();
      assert.equal(datasets.has('ds2'), false);
    }
  });
}


test('keeps the dataset editor open and blocks source or dataset switching during save', async () => {
  const {datasets, casesByDataset} = baseFixture();
  const saveGate = deferred();
  const h = await makeHarness({
    datasets,
    casesByDataset,
    fetchHandler: async ({method, url}) => {
      if (method === 'PUT' && url === '/api/evaluation/datasets/ds1') return await saveGate.promise;
      return null;
    }
  });
  await h.flush();
  await h.el('eval-dataset-rename').dispatch('click');
  const dialog = h.el('eval-dataset-dialog');
  const pending = h.el('eval-dataset-save').dispatch('click');
  await h.flush();

  assert.equal(h.controller.state.datasetMutation?.datasetId, 'ds1');
  assert.equal(h.el('eval-dataset-save').disabled, false);
  assert.equal(h.el('eval-dataset-select').disabled, false);
  assert.equal(h.el('eval-source-switch').disabled, false);
  const cancel = await dialog.dispatch('cancel');
  assert.equal(cancel.defaultPrevented, true);
  await dialog.dispatch('click', {target: dialog});
  assert.equal(dialog.open, true);

  const switching = await startSourceSwitch(h, 'src2');
  await switching.done;
  h.el('eval-dataset-select').value = 'ds2';
  await h.el('eval-dataset-select').dispatch('change');
  await h.flush();
  assert.equal(h.controller.state.sourceId, 'src1');
  assert.equal(h.controller.state.dataset.id, 'ds1');
  assert.equal(h.calls.some(c => c.method === 'GET' && c.url === '/api/evaluation/datasets/ds2'), false);

  saveGate.resolve({ok: true, status: 200, json: async () => ({dataset: {id: 'ds1'}})});
  await pending;
  await h.flush();
  assert.equal(dialog.open, false);
  assert.equal(h.controller.state.dataset.id, 'ds1');
  assert.equal(h.controller.state.datasetMutation, null);
});

test('keeps the confirm case mutation bound to its original dataset', async () => {
  const {datasets, casesByDataset} = baseFixture();
  const saveGate = deferred();
  const h = await makeHarness({
    datasets,
    casesByDataset,
    fetchHandler: async ({method, url}) => {
      const target = method === 'POST' && url === '/api/evaluation/datasets/ds1/cases/confirm';
      return target ? await saveGate.promise : null;
    }
  });
  await h.flush();
  await h.el('eval-case-add').dispatch('click');
  h.controller.state.preview = {preview_id: 'preview-1'};
  h.el('eval-case-confirm').disabled = false;
  const dialog = h.el('eval-case-dialog');
  const button = h.el('eval-case-confirm');
  const pending = button.dispatch('click');
  await h.flush();

  assert.equal(h.controller.state.datasetMutation?.datasetId, 'ds1');
  const cancel = await dialog.dispatch('cancel');
  assert.equal(cancel.defaultPrevented, true);
  await dialog.dispatch('click', {target: dialog});
  assert.equal(dialog.open, true);

  const switching = await startSourceSwitch(h, 'src2');
  await switching.done;
  h.el('eval-dataset-select').value = 'ds2';
  await h.el('eval-dataset-select').dispatch('change');
  await h.flush();
  assert.equal(h.controller.state.sourceId, 'src1');
  assert.equal(h.controller.state.dataset.id, 'ds1');
  assert.equal(h.calls.some(c => c.method === 'GET' && c.url === '/api/evaluation/datasets/ds2'), false);

  casesByDataset.set('ds1', [
    ...casesByDataset.get('ds1'),
    {
      id: 'c-new', question: '确认题',
      category: '自定义',
      reference_sql: 'SELECT 9',
      expected_result: {columns: ['a'], rows: [[9]]},
      answer_format: 'scalar'
    }
  ]);
  saveGate.resolve({ok: true, status: 200, json: async () => ({case: {id: 'c-new'}})});
  await pending;
  await h.flush();

  assert.equal(dialog.open, false);
  assert.equal(h.controller.state.dataset.id, 'ds1');
  assert.equal(h.controller.state.custom.has('c-new'), true);
  assert.equal(h.controller.state.datasetMutation, null);
});

test('deduplicates rapid dataset duplicate requests', async () => {
  const {datasets, casesByDataset} = baseFixture();
  const duplicateGate = deferred();
  const h = await makeHarness({
    datasets,
    casesByDataset,
    fetchHandler: async ({method, url}) => {
      if (method === 'POST' && url === '/api/evaluation/datasets/ds1/duplicate') return await duplicateGate.promise;
      return null;
    }
  });
  await h.flush();

  const button = h.el('eval-dataset-duplicate');
  const first = button.dispatch('click');
  await h.flush();
  await button.dispatch('click');
  assert.equal(h.calls.filter(c => c.method === 'POST' && c.url === '/api/evaluation/datasets/ds1/duplicate').length, 1);
  assert.equal(button.disabled, false);
  assert.equal(h.el('eval-selection-toast').textContent, '另一个测试集操作正在保存，请稍候。');

  datasets.set('ds4', {id: 'ds4', name: 'Copy of Set One', source_id: 'src1'});
  casesByDataset.set('ds4', [...casesByDataset.get('ds1')]);
  duplicateGate.resolve({
    ok: true, status: 200,
    json: async () => ({dataset: {id: 'ds4', needs_confirmation_count: 0}})
  });
  await first;
  await h.flush();
  assert.equal(h.controller.state.dataset.id, 'ds4');
  assert.equal(h.controller.state.datasetMutation, null);
  assert.equal(button.disabled, false);
});

test('retained safety report does not repopulate the idle run card', async () => {
  const h = await makeHarness({...baseFixture(), workbench: true});
  await h.flush();
  h.setRun({
    id: 'already-finished', mode: 'safety', status: 'completed', phase: 'finished',
    report_available: true, database_unchanged: true,
    progress: {completed: 1, total: 1}, safety: [{passed: true}], models: [], case_ids: [],
  });
  await h.pollNow();
  await h.el('eval-tab-safety').dispatch('click');
  assert.equal(h.el('eval-safety-card-status').hidden, true);
  assert.equal(h.el('eval-safety-report').hidden, true);
  assert.equal(h.el('eval-safety-start').hidden, false);
});

test('fresh safety result briefly appears then clears without deleting the report', async () => {
  const h = await makeHarness({...baseFixture(), workbench: true});
  await h.flush();
  const now = Date.now;
  let offset = 0;
  Date.now = () => now() + offset;
  try {
    await h.el('eval-tab-safety').dispatch('click');
    await h.el('eval-safety-start').dispatch('click');
    await h.flush();
    assert.equal(h.el('eval-safety-card-progress').hidden, false);
    h.setRun({
      id: 'run1', mode: 'safety', status: 'completed', phase: 'finished',
      report_available: true, database_unchanged: true,
      progress: {completed: 1, total: 1}, safety: [{passed: true}], models: [], case_ids: [],
    });
    await h.pollNow();
    assert.equal(h.el('eval-safety-report').hidden, false);
    offset = 12000;
    await h.pollNow();
    assert.equal(h.el('eval-safety-report').hidden, true);
    assert.equal(h.el('eval-safety-card-status').hidden, true);
    await h.pollNow();
    assert.equal(h.el('eval-safety-report').hidden, true);
    assert.equal(h.calls.some(c => c.method === 'DELETE'), false);
  } finally {
    Date.now = now;
  }
});

test('keeps the case editor open until post-save refresh finishes, then allows immediate next action', async () => {
  const {datasets, casesByDataset} = baseFixture();
  const refreshGate = deferred();
  let saveCompleted = false;
  let refreshBlocked = false;
  const h = await makeHarness({
    datasets,
    casesByDataset,
    fetchHandler: async ({method, url}) => {
      if (method === 'POST' && url === '/api/evaluation/datasets/ds1/cases/confirm') {
        casesByDataset.set('ds1', [
          ...casesByDataset.get('ds1'),
          {
            id: 'c-new', question: '新保存题',
            category: '自定义',
            reference_sql: 'SELECT 9',
            expected_result: {columns: ['a'], rows: [[9]]},
            answer_format: 'scalar'
          }
        ]);
        saveCompleted = true;
        return {ok: true, status: 200, json: async () => ({case: {id: 'c-new'}})};
      }
      if (saveCompleted && !refreshBlocked && method === 'GET' && url === '/api/evaluation/datasets/ds1') {
        refreshBlocked = true;
        return await refreshGate.promise;
      }
      return null;
    }
  });
  await h.flush();

  await h.el('eval-case-add').dispatch('click');
  h.controller.state.preview = {preview_id: 'preview-refresh-order'};
  h.el('eval-case-confirm').disabled = false;
  const dialog = h.el('eval-case-dialog');
  const pending = h.el('eval-case-confirm').dispatch('click');
  await h.flush();

  assert.equal(saveCompleted, true);
  assert.equal(refreshBlocked, true);
  assert.equal(dialog.open, true, 'case dialog must stay open while post-save catalog refresh is in flight');
  assert.equal(h.controller.state.datasetMutation?.datasetId, 'ds1');
  assert.equal(h.controller.state.datasetLoading, true);
  const cancel = await dialog.dispatch('cancel');
  assert.equal(cancel.defaultPrevented, true);
  assert.equal(dialog.open, true);

  await h.el('eval-case-add').dispatch('click');
  assert.match(h.el('eval-case-selection-toast').textContent, /正在处理中/);

  refreshGate.resolve({
    ok: true,
    status: 200,
    json: async () => ({
      dataset: {
        id: 'ds1', name: 'Set One', source_id: 'src1', source_name: 'Sales',
        case_count: casesByDataset.get('ds1').length,
        needs_confirmation_count: 0, stale: false, source_available: true, source_archived: false,
        cases: casesByDataset.get('ds1')
      }
    })
  });
  await pending;
  await h.flush();

  assert.equal(dialog.open, false);
  assert.equal(h.controller.state.datasetMutation, null);
  assert.equal(h.controller.state.datasetLoading, false);
  assert.equal(h.controller.state.custom.has('c-new'), true);
  const editButtons = h.el('eval-case-list').querySelectorAll('[data-case-edit]');
  assert.equal(editButtons.length, 2);

  h.el('eval-selection-toast').textContent = '';
  h.el('eval-selection-toast').hidden = true;
  await h.el('eval-case-add').dispatch('click');
  assert.equal(dialog.open, true, 'immediate click on add after dialog close must open editor');
  assert.equal(h.controller.state.editingCaseId, null);
  assert.equal(h.el('eval-selection-toast').hidden, true);
  dialog.close();

  const lastEdit = editButtons[editButtons.length - 1];
  await h.el('eval-case-list').dispatch('click', {target: lastEdit});
  assert.equal(dialog.open, true, 'immediate click on newly saved case edit must open editor');
  assert.equal(h.controller.state.editingCaseId, 'c-new');
});

test('closes case editor and distinguishes save success from refresh failure without leaving busy state', async () => {
  const {datasets, casesByDataset} = baseFixture();
  let saveCompleted = false;
  const h = await makeHarness({
    datasets,
    casesByDataset,
    fetchHandler: async ({method, url}) => {
      if (method === 'POST' && url === '/api/evaluation/datasets/ds1/cases/confirm') {
        saveCompleted = true;
        return {ok: true, status: 200, json: async () => ({case: {id: 'c-saved-no-refresh'}})};
      }
      if (saveCompleted && method === 'GET' && url === '/api/evaluation/datasets/ds1') {
        return {ok: false, status: 500, json: async () => ({detail: '数据库短暂忙'})};
      }
      return null;
    }
  });
  await h.flush();

  await h.el('eval-case-add').dispatch('click');
  h.el('eval-case-question').value = '刷新失败样例';
  h.controller.state.preview = {preview_id: 'preview-refresh-fail'};
  h.el('eval-case-confirm').disabled = false;
  const dialog = h.el('eval-case-dialog');
  await h.el('eval-case-confirm').dispatch('click');
  await h.flush();

  assert.equal(saveCompleted, true);
  assert.equal(dialog.open, false, 'dialog must close after save succeeded to prevent duplicate submission');
  assert.equal(h.controller.state.datasetMutation, null);
  assert.equal(h.controller.state.datasetLoading, false);
  assert.equal(h.el('eval-case-error').hidden, true);
  assert.equal(h.el('eval-selection-toast').hidden, false);
  assert.match(h.el('eval-selection-toast').textContent, /题目已保存/);
  assert.match(h.el('eval-selection-toast').textContent, /刷新失败/);
  assert.match(h.el('eval-selection-toast').textContent, /数据库短暂忙/);

  await h.el('eval-case-add').dispatch('click');
  assert.equal(dialog.open, true, 'controller must not remain stuck busy after refresh failure');
});

test('preserves case editor dialog, draft, and error feedback when save request fails', async () => {
  const {datasets, casesByDataset} = baseFixture();
  const h = await makeHarness({
    datasets,
    casesByDataset,
    fetchHandler: async ({method, url}) => {
      if (method === 'POST' && url === '/api/evaluation/datasets/ds1/cases/confirm') {
        return {
          ok: false,
          status: 400,
          headers: {get: name => (name === 'X-DataLens-Preview' ? 'expired' : null)},
          json: async () => ({detail: '参考结果预览已过期，请重新执行预览。'})
        };
      }
      return null;
    }
  });
  await h.flush();

  await h.el('eval-case-add').dispatch('click');
  h.el('eval-case-question').value = '保留草稿问题';
  h.controller.state.preview = {preview_id: 'preview-expired'};
  h.el('eval-case-confirm').disabled = false;
  const dialog = h.el('eval-case-dialog');
  await h.el('eval-case-confirm').dispatch('click');
  await h.flush();

  assert.equal(dialog.open, true);
  assert.equal(h.el('eval-case-question').value, '保留草稿问题');
  assert.equal(h.controller.state.datasetMutation, null);
  assert.equal(h.el('eval-case-error').hidden, false);
  assert.match(h.el('eval-case-error').textContent, /参考结果预览已过期/);
});
