const { test } = require('node:test');
const assert = require('node:assert/strict');
const path = require('node:path');
const { pathToFileURL } = require('node:url');

class FakeClassList {
  constructor() { this.set = new Set(); }
  add(...names) { names.forEach((n) => this.set.add(n)); }
  remove(...names) { names.forEach((n) => this.set.delete(n)); }
  toggle(name, force) {
    if (force === undefined) {
      if (this.set.has(name)) this.set.delete(name);
      else this.set.add(name);
      return this.set.has(name);
    }
    if (force) this.set.add(name);
    else this.set.delete(name);
    return Boolean(force);
  }
  contains(name) { return this.set.has(name); }
}

class FakeEl {
  constructor(tag = 'div', id = '') {
    this.tagName = String(tag).toUpperCase();
    this.id = id;
    this.className = '';
    this.classList = new FakeClassList();
    this.textContent = '';
    this.value = '';
    this.title = '';
    this.type = '';
    this.href = '';
    this.hidden = false;
    this.disabled = false;
    this.checked = false;
    this.open = false;
    this.dataset = {};
    this.style = {};
    this.attributes = {};
    this.children = [];
    this.parentElement = null;
    this.listeners = {};
    this.isConnected = true;
    this.tBodies = tag === 'table' ? [new FakeEl('tbody')] : [];
  }
  get options() { return this.children; }
  setAttribute(k, v) { this.attributes[k] = String(v); }
  getAttribute(k) { return this.attributes[k] ?? null; }
  removeAttribute(k) { delete this.attributes[k]; }
  append(...nodes) {
    for (const n of nodes) {
      if (n && typeof n === 'object') n.parentElement = this;
      this.children.push(n);
    }
  }
  prepend(...nodes) {
    for (const n of nodes) {
      if (n && typeof n === 'object') n.parentElement = this;
    }
    this.children.unshift(...nodes);
  }
  replaceChildren(...nodes) {
    this.children = [];
    this.append(...nodes);
  }
  addEventListener(type, fn) { (this.listeners[type] ||= []).push(fn); }
  removeEventListener() {}
  focus() {}
  showModal() { this.open = true; }
  close() { this.open = false; }
  closest() { return new FakeEl('div'); }
  contains(target) {
    if (target === this) return true;
    return this.children.some((c) => c && typeof c.contains === 'function' && c.contains(target));
  }
  querySelector() { return new FakeEl('span'); }
  querySelectorAll() { return []; }
}

function collectText(node) {
  if (!node) return [];
  if (typeof node === 'string') return [node];
  const out = [];
  if (node.textContent) out.push(node.textContent);
  for (const c of node.children || []) out.push(...collectText(c));
  for (const tb of node.tBodies || []) out.push(...collectText(tb));
  return out;
}

test('evaluation-controller renders missing and partial historical summaries as N/A without fabricating 0%', async () => {
  const byId = new Map();
  const ensureEl = (id) => {
    if (!byId.has(id)) {
      const tag = id === 'eval-comparison' || id === 'eval-case-table' ? 'table' : 'div';
      byId.set(id, new FakeEl(tag, id));
    }
    return byId.get(id);
  };
  ensureEl('eval-history-mode').value = 'all';
  ensureEl('eval-history-status').value = 'all';
  ensureEl('eval-history-columns').parentElement = new FakeEl('div');
  ensureEl('eval-history-sort').value = 'desc';
  ensureEl('eval-filter-status').value = 'all';
  ensureEl('eval-case-model').value = '0';

  const runIdMissing = 'run-missing-summary';
  const runIdPartial = 'run-partial-summary';

  const missingRun = {
    id: runIdMissing,
    mode: 'live',
    status: 'completed',
    phase: 'finished',
    created_at: '2026-12-01T00:00:00Z',
    dataset: '旧评估集',
    dataset_id: 'ds-legacy',
    source_id: 'src-legacy',
    source_name: '旧库',
    case_ids: ['q1'],
    case_questions: { q1: '旧题' },
    progress: { completed: 1, total: 1 },
    safety_progress: { completed: 0, total: null },
    metrics_version: 1,
    scoring_version: null,
    scoring_versions: null,
    models: [
      {
        model: 'legacy-m1',
        summary: {},
        summary_missing: true,
        cases: [{ id: 'q1', category: '旧', question: '旧题', status: 'passed', passed: true, scored: true }],
      },
    ],
    safety: [],
    report_available: true,
  };

  const partialRun = {
    ...missingRun,
    id: runIdPartial,
    dataset: '部分统计集',
    case_ids: ['q1', 'q2'],
    models: [
      {
        model: 'legacy-m2',
        summary: { overall: { passed: 1, total: 2, rate: 0.5 } },
        summary_missing: false,
        cases: [
          { id: 'q1', category: '旧', question: '旧题', status: 'passed', passed: true, scored: true },
          { id: 'q2', category: '新', question: '新题', status: 'failed', passed: false, scored: true },
        ],
      },
    ],
  };

  const historyItems = [
    {
      id: runIdMissing,
      mode: 'live',
      status: 'completed',
      created_at: missingRun.created_at,
      dataset: missingRun.dataset,
      source_name: missingRun.source_name,
      models: [{ model: 'legacy-m1', summary: {}, summary_missing: true }],
      case_count: 1,
      total: 1,
      completed: 1,
      metrics_version: 1,
      scoring_version: null,
      scoring_versions: null,
      report_available: true,
    },
    {
      id: runIdPartial,
      mode: 'live',
      status: 'completed',
      created_at: '2026-12-02T00:00:00Z',
      dataset: partialRun.dataset,
      source_name: partialRun.source_name,
      models: [{ model: 'legacy-m2', summary: { overall: { passed: 1, total: 2, rate: 0.5 } }, summary_missing: false }],
      case_count: 1,
      total: 1,
      completed: 1,
      metrics_version: 1,
      scoring_version: null,
      scoring_versions: null,
      report_available: true,
    },
  ];

  const ok = (payload) => ({
    ok: true,
    status: 200,
    text: async () => JSON.stringify(payload),
    headers: { get: () => null },
  });

  const fetchMock = async (url) => {
    if (url === '/api/model-catalog') return ok({ providers: [], active: null });
    if (url === '/api/sources') return ok([]);
    if (url === '/api/evaluation/datasets') return ok({ items: [] });
    if (url.startsWith('/api/evaluation/history?')) return ok({ items: historyItems });
    if (url === `/api/evaluation/history/${runIdMissing}`) return ok({ run: missingRun });
    if (url === `/api/evaluation/history/${runIdPartial}`) return ok({ run: partialRun });
    if (url === `/api/evaluation/run/${runIdPartial}/cases/0/q1`) {
      return ok({question: '旧题', status: 'passed', duration_ms: 20, answer: '旧答复'});
    }
    if (url === `/api/evaluation/run/${runIdPartial}/cases/0/q2`) {
      return ok({question: '新题', status: 'failed', duration_ms: 20, scoring_version: 3,
        answer_format: 'table', ordered: false, tolerance: 0});
    }
    if (url === '/api/evaluation/cases') return ok({ safety_cases: [], safety_count: 0 });
    if (url === '/api/evaluation/run') return ok({ run: missingRun });
    throw new Error('Unexpected fetch: ' + url);
  };

  const doc = {
    createElement: (tag) => new FakeEl(tag),
    getElementById: ensureEl,
    querySelector: () => null,
    querySelectorAll: () => [],
    addEventListener() {},
  };

  const controllerUrl = pathToFileURL(
    path.join(__dirname, '../src/datalens/static/js/core/evaluation-controller.js')
  ).href;
  const { createEvaluationController } = await import(controllerUrl);
  const controller = createEvaluationController({
    document: doc,
    window: { addEventListener() {}, removeEventListener() {} },
    workbench: true,
    fetch: fetchMock,
    setInterval: () => 1,
    clearInterval: () => {},
  });
  await controller.ready;

  // Workbench KPI cards are populated after opening a historical report.

  const historyText = collectText(ensureEl('eval-history-list'));
  assert.ok(historyText.some((t) => t.includes('N/A')), `history list should show N/A for missing summary: ${historyText}`);
  assert.ok(historyText.some((t) => t.includes('50.0%')), `history list should preserve partial summary 50.0%: ${historyText}`);

  const historyRows = ensureEl('eval-history-list').children;
  const partialRow = historyRows.find((r) => collectText(r).some((t) => t.includes('部分统计集')));
  assert.ok(partialRow, 'partial summary row must be rendered');
  const openBtn = partialRow.children.find((c) => c.listeners?.click?.length);
  assert.ok(openBtn, 'history row open button must exist');
  for (const fn of openBtn.listeners.click) await fn();
  await new Promise((r) => setTimeout(r, 20));

  const comparisonText = collectText(ensureEl('eval-comparison').tBodies[0]);
  assert.ok(comparisonText.includes('N/A'), 'comparison table should show N/A for missing metrics');
  assert.ok(!comparisonText.some((t) => t.trim() === '0.0%'), `must not fabricate 0.0%: ${comparisonText}`);

  assert.equal(ensureEl('eval-overall').textContent, '50.0%');
  assert.equal(ensureEl('eval-sql').textContent, 'N/A');
  assert.equal(ensureEl('eval-answer').textContent, 'N/A');
  assert.equal(ensureEl('eval-execution-success').textContent, 'N/A');

  const detailButtons = ensureEl('eval-case-table').tBodies[0].children.map((row) =>
    row.children.flatMap((cell) => cell.children).find((element) => element.dataset?.detailCase));
  assert.equal(detailButtons.filter(Boolean).length, 2);
  for (const fn of detailButtons[0].listeners.click) await fn();
  const legacyDetail = collectText(ensureEl('eval-detail-body')).join(' ');
  assert.match(legacyDetail, /旧答复/);
  assert.doesNotMatch(legacyDetail, /绝对容差|评分 V/);
  ensureEl('eval-detail').close();
  for (const fn of detailButtons[1].listeners.click) await fn();
  assert.match(collectText(ensureEl('eval-detail-body')).join(' '), /评分 V3 · 表格回答 · 忽略行顺序 · 绝对容差 0/);

  controller.destroy();
});
