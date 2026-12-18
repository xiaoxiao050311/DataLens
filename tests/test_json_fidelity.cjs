const { test } = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const Module = require('node:module');
const { pathToFileURL } = require('node:url');

const staticRoot = path.resolve(__dirname, '../src/datalens/static');
const jsRoot = path.join(staticRoot, 'js');
const coreRoot = path.join(jsRoot, 'core');

const encode = (code) => 'data:text/javascript;base64,' + Buffer.from(code).toString('base64');

async function loadApiAndSse() {
  const apiSource = fs.readFileSync(path.join(coreRoot, 'api.js'), 'utf8');
  const apiUrl = encode(apiSource);
  const sseSource = fs
    .readFileSync(path.join(coreRoot, 'sse.js'), 'utf8')
    .replace("'@core/api'", JSON.stringify(apiUrl));
  const apiMod = await import(apiUrl);
  const sseMod = await import(encode(sseSource));
  return { apiMod, sseMod };
}

function useFetch(t, fetcher) {
  const original = globalThis.fetch;
  globalThis.fetch = fetcher;
  t.after(() => { globalThis.fetch = original; });
}

function createFakeEl(tag = 'div') {
  return {
    tagName: String(tag).toUpperCase(),
    className: '',
    textContent: '',
    value: '',
    title: '',
    type: '',
    href: '',
    hidden: false,
    disabled: false,
    open: false,
    checked: false,
    dataset: {},
    style: { setProperty() {} },
    attributes: {},
    children: [],
    listeners: {},
    classList: {
      toggle() {},
      add() {},
      remove() {},
      contains() { return false; },
    },
    setAttribute(k, v) { this.attributes[k] = String(v); },
    getAttribute(k) { return this.attributes[k] ?? null; },
    removeAttribute(k) { delete this.attributes[k]; },
    append(...nodes) { this.children.push(...nodes); },
    replaceChildren(...nodes) { this.children = [...nodes]; },
    addEventListener(type, fn) { (this.listeners[type] ||= []).push(fn); },
    removeEventListener() {},
    closest() { return null; },
    focus() {},
    showModal() { this.open = true; },
    close() { this.open = false; },
    cloneNode() { return { ...this, children: this.children.map((c) => (c?.cloneNode ? c.cloneNode(true) : c)) }; },
    querySelector(sel) {
      if (sel === 'tbody') {
        if (!this._tbody) this._tbody = createFakeEl('tbody');
        return this._tbody;
      }
      if (sel === 'thead') {
        if (!this._thead) this._thead = createFakeEl('thead');
        return this._thead;
      }
      return createFakeEl('div');
    },
    querySelectorAll() { return []; },
  };
}

function collectText(node) {
  if (!node) return [];
  const out = [];
  if (typeof node.textContent === 'string' && node.textContent) out.push(node.textContent);
  for (const child of node.children || []) out.push(...collectText(child));
  if (node._tbody) out.push(...collectText(node._tbody));
  if (node._thead) out.push(...collectText(node._thead));
  return out;
}

// ============================================================================
// Layer 1: Universal JSON fidelity parser & ExactInteger contract tests
// ============================================================================

test('Layer 1: parseJsonPreserveIntegers handles safe/unsafe integers, floats, strings, null, bool, nested structures', async () => {
  const { apiMod } = await loadApiAndSse();
  assert.equal(typeof apiMod.parseJsonPreserveIntegers, 'function', 'api.js must export parseJsonPreserveIntegers');
  assert.equal(typeof apiMod.isExactInteger, 'function', 'api.js must export isExactInteger');
  assert.equal(typeof apiMod.snapshotStringify, 'function', 'api.js must export snapshotStringify');

  const rawJson = `{
    "safeSmall": 42,
    "safeMax": 9007199254740991,
    "safeMin": -9007199254740991,
    "unsafePosEven": 9007199254740992,
    "unsafePosOdd": 9007199254740993,
    "int64Max": 9223372036854775807,
    "int64Min": -9223372036854775808,
    "floatVal": 3.14159,
    "negFloat": -0.25,
    "sciVal": 1e20,
    "floatLikeInt": 9007199254740992.0,
    "numStr": "9007199254740993",
    "negNumStr": "-9223372036854775808",
    "escapedStr": "quote \\"9007199254740993\\" slash \\\\ 9223372036854775807",
    "unicodeStr": "\\u0039007199254740993",
    "nullVal": null,
    "boolTrue": true,
    "boolFalse": false,
    "nested": { "arr": [42, 9007199254740993, "9007199254740993", { "deep": -9223372036854775808 }] }
  }`;

  for (const mode of ['default', 'fallback']) {
    const parsed = mode === 'fallback'
      ? apiMod.parseJsonPreserveIntegers(rawJson, { forceFallback: true })
      : apiMod.parseJsonPreserveIntegers(rawJson);

    // Safe integers remain primitive Number
    assert.strictEqual(parsed.safeSmall, 42);
    assert.strictEqual(parsed.safeMax, 9007199254740991);
    assert.strictEqual(parsed.safeMin, -9007199254740991);
    assert.equal(apiMod.isExactInteger(parsed.safeMax), false);

    // Unsafe integers become ExactInteger with exact decimal string
    for (const [key, expected] of [
      ['unsafePosEven', '9007199254740992'],
      ['unsafePosOdd', '9007199254740993'],
      ['int64Max', '9223372036854775807'],
      ['int64Min', '-9223372036854775808'],
    ]) {
      const val = parsed[key];
      assert.equal(apiMod.isExactInteger(val), true, `${mode}: ${key} should be ExactInteger`);
      assert.notEqual(typeof val, 'string', `${mode}: ${key} must not be primitive string`);
      assert.notEqual(typeof val, 'number', `${mode}: ${key} must not be primitive number`);
      assert.strictEqual(String(val), expected, `${mode}: String(${key})`);
      assert.strictEqual(`${val}`, expected, `${mode}: template(${key})`);
      assert.equal(Number.isNaN(Number(val)), true, `${mode}: Number(${key}) must fail-safe to NaN`);
    }

    // Floats remain Number
    assert.strictEqual(parsed.floatVal, 3.14159);
    assert.strictEqual(parsed.negFloat, -0.25);
    assert.strictEqual(parsed.sciVal, 1e20);
    assert.strictEqual(typeof parsed.floatLikeInt, 'number');
    assert.equal(apiMod.isExactInteger(parsed.floatLikeInt), false);

    // Numeric strings remain primitive string and never become ExactInteger
    assert.strictEqual(parsed.numStr, '9007199254740993');
    assert.strictEqual(typeof parsed.numStr, 'string');
    assert.equal(apiMod.isExactInteger(parsed.numStr), false);
    assert.strictEqual(parsed.negNumStr, '-9223372036854775808');
    assert.strictEqual(parsed.escapedStr, 'quote "9007199254740993" slash \\ 9223372036854775807');
    assert.strictEqual(parsed.unicodeStr, '9007199254740993');
    assert.equal(apiMod.isExactInteger(parsed.unicodeStr), false);

    // Null & booleans
    assert.strictEqual(parsed.nullVal, null);
    assert.strictEqual(parsed.boolTrue, true);
    assert.strictEqual(parsed.boolFalse, false);

    // Nested structures & shallow copy preservation
    assert.strictEqual(parsed.nested.arr[0], 42);
    assert.equal(apiMod.isExactInteger(parsed.nested.arr[1]), true);
    assert.strictEqual(String(parsed.nested.arr[1]), '9007199254740993');
    assert.strictEqual(parsed.nested.arr[2], '9007199254740993');
    assert.strictEqual(String(parsed.nested.arr[3].deep), '-9223372036854775808');

    const shallowCopy = { ...parsed.nested, arr: parsed.nested.arr.slice() };
    assert.equal(apiMod.isExactInteger(shallowCopy.arr[1]), true);
    assert.strictEqual(String(shallowCopy.arr[1]), '9007199254740993');
  }
});

test('Layer 1: fallback parser rejects invalid JSON and resists adversarial sentinel strings', async () => {
  const { apiMod } = await loadApiAndSse();
  assert.equal(typeof apiMod.parseJsonPreserveIntegers, 'function');

  for (const bad of ['', '{', '[9007199254740993,]', '{"a": 01}', '{"a": +9007199254740993}', 'undefined', '{"a": NaN}']) {
    assert.throws(() => apiMod.parseJsonPreserveIntegers(bad, { forceFallback: true }), SyntaxError, `invalid JSON must throw: ${bad}`);
  }

  // Adversarial string containing potential internal marker prefix and escaped unicode
  const adversarial = '{"s1":"__DL_EXACT_INT_0__:9007199254740993","s2":"\\u005f_DL_EXACT_INT_0__:9007199254740993","n":9007199254740993}';
  const parsed = apiMod.parseJsonPreserveIntegers(adversarial, { forceFallback: true });
  assert.strictEqual(typeof parsed.s1, 'string');
  assert.strictEqual(parsed.s1, '__DL_EXACT_INT_0__:9007199254740993');
  assert.strictEqual(typeof parsed.s2, 'string');
  assert.strictEqual(parsed.s2, '__DL_EXACT_INT_0__:9007199254740993');
  assert.equal(apiMod.isExactInteger(parsed.n), true);
  assert.strictEqual(String(parsed.n), '9007199254740993');
});

test('Layer 1: snapshotStringify distinguishes ExactInteger, Number, numeric string, and adversarial objects with zero collision', async () => {
  const { apiMod } = await loadApiAndSse();
  assert.equal(typeof apiMod.snapshotStringify, 'function');

  const exactOdd = apiMod.parseJsonPreserveIntegers('9007199254740993');
  const exactEven = apiMod.parseJsonPreserveIntegers('9007199254740992');
  const floatEven = apiMod.parseJsonPreserveIntegers('9007199254740992.0');
  const numStr = apiMod.parseJsonPreserveIntegers('"9007199254740993"');
  const fakeObj1 = { $datalensExactInteger: '9007199254740993' };
  const fakeObj2 = { __datalens_exact_integer__: '9007199254740993' };
  const fakeObj3 = { raw: '9007199254740993' };

  const representations = [
    apiMod.snapshotStringify(exactOdd),
    apiMod.snapshotStringify(exactEven),
    apiMod.snapshotStringify(floatEven),
    apiMod.snapshotStringify(numStr),
    apiMod.snapshotStringify(fakeObj1),
    apiMod.snapshotStringify(fakeObj2),
    apiMod.snapshotStringify(fakeObj3),
  ];
  assert.equal(new Set(representations).size, representations.length, 'all 7 semantic values must have distinct snapshots');

  // Same value parsed via primary path vs fallback path produces identical snapshot
  const exactOddFallback = apiMod.parseJsonPreserveIntegers('9007199254740993', { forceFallback: true });
  assert.strictEqual(apiMod.snapshotStringify(exactOdd), apiMod.snapshotStringify(exactOddFallback));
});

// ============================================================================
// Layer 2: DataLens real module integration tests (API, SSE, History, Eval, Charts, Sources)
// ============================================================================

test('Layer 2: core/api.js request() preserves unsafe integers and distinguishes numeric strings', async (t) => {
  const { apiMod } = await loadApiAndSse();
  const payloadText = '{"id":7,"query_results":[{"status":"success","columns":["big_int","big_str","safe_int","flt","nil"],"rows":[[9007199254740993,"9007199254740993",42,1.5,null],[9223372036854775807,"-9223372036854775808",9007199254740991,-9223372036854775808,null]]}]}';
  useFetch(t, async () => new Response(payloadText, { status: 200, headers: { 'Content-Type': 'application/json' } }));

  const data = await apiMod.request('/api/conversations/s1/turns/7');
  const row0 = data.query_results[0].rows[0];
  const row1 = data.query_results[0].rows[1];
  assert.strictEqual(String(row0[0]), '9007199254740993', 'API must preserve 9007199254740993 without rounding to 9007199254740992');
  assert.notEqual(typeof row0[0], 'string', 'unsafe integer must be distinguishable from numeric string');
  assert.strictEqual(row0[1], '9007199254740993');
  assert.strictEqual(typeof row0[1], 'string');
  assert.strictEqual(row0[2], 42);
  assert.strictEqual(row0[3], 1.5);
  assert.strictEqual(row0[4], null);
  assert.strictEqual(String(row1[0]), '9223372036854775807');
  assert.strictEqual(row1[1], '-9223372036854775808');
  assert.strictEqual(row1[2], 9007199254740991);
  assert.strictEqual(String(row1[3]), '-9223372036854775808');
});

test('Layer 2: core/sse.js streamQuery() preserves unsafe integers across chunked SSE frames', async (t) => {
  const { sseMod } = await loadApiAndSse();
  const frame1 = 'data: {"type":"started","run_id":"run-big"}\n\n';
  const frame2 = 'data: {"type":"finished","result":{"id":9,"session_id":"s1","question":"q","answer":"ok","sql":["SELECT 1"],"query_results":[{"status":"success","columns":["id_val","min64","max64","str_val"],"rows":[[9007199254740993,-9223372036854775808,9223372036854775807,"9007199254740993"]],"truncated":false}],"run_stats":{}}}\n\n';
  const fullBytes = new TextEncoder().encode(frame1 + frame2);
  // Split right inside the unsafe integer digits to test chunked decoding
  const splitPoints = [0, 30, 120, 215, 225, 240, fullBytes.length];
  let idx = 0;

  useFetch(t, async () => ({
    ok: true,
    body: {
      getReader: () => ({
        async read() {
          if (idx >= splitPoints.length - 1) return { done: true, value: undefined };
          const slice = fullBytes.slice(splitPoints[idx], splitPoints[idx + 1]);
          idx += 1;
          return { done: false, value: slice };
        },
        async cancel() {},
      }),
    },
  }));

  const result = await sseMod.streamQuery({ question: 'q' });
  const row = result.query_results[0].rows[0];
  assert.strictEqual(String(row[0]), '9007199254740993', 'SSE must preserve 9007199254740993');
  assert.strictEqual(String(row[1]), '-9223372036854775808', 'SSE must preserve -9223372036854775808');
  assert.strictEqual(String(row[2]), '9223372036854775807', 'SSE must preserve 9223372036854775807');
  assert.strictEqual(row[3], '9007199254740993');
  assert.notEqual(typeof row[0], 'string');
  assert.strictEqual(typeof row[3], 'string');
});

test('Layer 2: evidence-store.js isSameTurnSnapshot aligns SSE vs history and separates ExactInteger from string/float/object', async () => {
  const { apiMod } = await loadApiAndSse();
  assert.equal(typeof apiMod.parseJsonPreserveIntegers, 'function');
  const { isSameTurnSnapshot } = await import(pathToFileURL(path.join(coreRoot, 'evidence-store.js')).href);

  const turnInt = apiMod.parseJsonPreserveIntegers(
    '{"id":1,"created_at":"2026-12-17","question":"q","answer":"a","sql":["SELECT 1"],"query_results":[{"status":"success","columns":["v"],"rows":[[9007199254740993]]}],"run_stats":{}}'
  );
  const turnIntFallback = apiMod.parseJsonPreserveIntegers(
    '{"id":1,"created_at":"2026-12-17","question":"q","answer":"a","sql":["SELECT 1"],"query_results":[{"status":"success","columns":["v"],"rows":[[9007199254740993]]}],"run_stats":{}}',
    { forceFallback: true }
  );
  const turnStr = apiMod.parseJsonPreserveIntegers(
    '{"id":1,"created_at":"2026-12-17","question":"q","answer":"a","sql":["SELECT 1"],"query_results":[{"status":"success","columns":["v"],"rows":[["9007199254740993"]]}],"run_stats":{}}'
  );
  const turnEvenExact = apiMod.parseJsonPreserveIntegers(
    '{"id":1,"created_at":"2026-12-17","question":"q","answer":"a","sql":["SELECT 1"],"query_results":[{"status":"success","columns":["v"],"rows":[[9007199254740992]]}],"run_stats":{}}'
  );
  const turnEvenFloat = apiMod.parseJsonPreserveIntegers(
    '{"id":1,"created_at":"2026-12-17","question":"q","answer":"a","sql":["SELECT 1"],"query_results":[{"status":"success","columns":["v"],"rows":[[9007199254740992.0]]}],"run_stats":{}}'
  );
  const turnFakeObj = apiMod.parseJsonPreserveIntegers(
    '{"id":1,"created_at":"2026-12-17","question":"q","answer":"a","sql":["SELECT 1"],"query_results":[{"status":"success","columns":["v"],"rows":[[{"$datalensExactInteger":"9007199254740993"}]]}],"run_stats":{}}'
  );

  assert.equal(isSameTurnSnapshot(turnInt, turnIntFallback), true);
  assert.equal(isSameTurnSnapshot(turnInt, turnStr), false, 'ExactInteger must not match numeric string');
  assert.equal(isSameTurnSnapshot(turnEvenExact, turnEvenFloat), false, 'ExactInteger 9007199254740992 must not match float 9007199254740992.0');
  assert.equal(isSameTurnSnapshot(turnInt, turnFakeObj), false, 'ExactInteger must not collide with real object');
});

test('Layer 2: evaluation-controller.js preserves unsafe integers even when JSON.parse lacks context.source', async (t) => {
  const originalParse = JSON.parse;
  // Simulate legacy browser without ES2025 JSON.parse reviver context.source
  JSON.parse = function legacyParse(text, reviver) {
    if (typeof reviver !== 'function') return originalParse.call(this, text);
    return originalParse.call(this, text, function (key, value) {
      return reviver.call(this, key, value);
    });
  };
  t.after(() => { JSON.parse = originalParse; });

  const cacheBust = `?legacy-test=${Date.now()}`;
  const { createEvaluationController } = await import(
    pathToFileURL(path.join(coreRoot, 'evaluation-controller.js')).href + cacheBust
  );

  const elements = new Map();
  const ensureEl = (id) => {
    if (!elements.has(id)) elements.set(id, createFakeEl('div'));
    return elements.get(id);
  };
  const doc = {
    createElement: (tag) => createFakeEl(tag),
    getElementById: (id) => ensureEl(id),
    querySelectorAll: () => [],
    querySelector: () => null,
    addEventListener() {},
  };

  const previewJson = JSON.stringify({
    preview: {
      preview_id: 'a'.repeat(32),
      ready: true,
      reference_sql: 'SELECT 9007199254740993 AS big_int, \'9007199254740993\' AS big_str',
      expected_result: {
        columns: ['big_int', 'big_str'],
        rows: [['__PLACEHOLDER__', '9007199254740993']],
      },
    },
  }).replace('"__PLACEHOLDER__"', '9007199254740993');

  const fetchMock = async (url) => {
    const okText = (txt) => ({ ok: true, status: 200, text: async () => txt, headers: { get: () => null } });
    if (url === '/api/model-catalog') return okText('{"providers":[],"active":null}');
    if (url === '/api/sources') return okText('[{"id":"src1","name":"Big","archived":false}]');
    if (url === '/api/evaluation/datasets') return okText('{"items":[{"id":"ds1","name":"DS","source_id":"src1","case_count":1,"reference_protocol":2,"reference_uncapped_checks":true}]}');
    if (url === '/api/evaluation/datasets/ds1') {
      return okText(
        '{"dataset":{"id":"ds1","name":"DS","source_id":"src1","reference_protocol":2,"reference_uncapped_checks":true,"cases":[{"id":"c1","question":"q","category":"自定义","answer_format":"table","reference_sql":"SELECT 1","expected_result":{"columns":["big_int","big_str"],"rows":[[9007199254740993,"9007199254740993"]]}}]}}'
      );
    }
    if (url.startsWith('/api/evaluation/history')) return okText('{"items":[]}');
    if (url === '/api/evaluation/cases') return okText('{"safety_cases":[],"safety_count":0}');
    if (url === '/api/evaluation/run') return okText('{"run":null}');
    if (url === '/api/evaluation/datasets/ds1/cases/preview') return okText(previewJson);
    throw new Error('Unexpected URL: ' + url);
  };

  const controller = createEvaluationController({
    document: doc,
    window: { addEventListener() {} },
    fetch: fetchMock,
    setInterval: () => 1,
    clearInterval: () => {},
  });
  await controller.ready;
  controller.destroy();

  const loadedCase = controller.state.cases[0];
  assert.ok(loadedCase, 'dataset case should load');
  const cellInt = loadedCase.expected_result.rows[0][0];
  const cellStr = loadedCase.expected_result.rows[0][1];
  assert.strictEqual(String(cellInt), '9007199254740993', 'legacy environment without context.source must not silently round 9007199254740993 to 9007199254740992');
  assert.notEqual(typeof cellInt, 'string', 'evaluation controller must distinguish ExactInteger from numeric string');
  assert.strictEqual(cellStr, '9007199254740993');
  assert.strictEqual(typeof cellStr, 'string');
});

test('Layer 2: charts.js skips unsafe integer metrics without misclassifying as text dimension or disabling sibling valid metrics', async () => {
  const { apiMod } = await loadApiAndSse();
  assert.equal(typeof apiMod.parseJsonPreserveIntegers, 'function');
  const charts = require(path.join(staticRoot, 'charts.js'));

  // Case A: query has category + unsafe integer metric + safe revenue metric
  const mixedQuery = apiMod.parseJsonPreserveIntegers(
    '{"status":"success","truncated":false,"columns":["city","big_tx_total","revenue_cny"],"rows":[["上海",9007199254740993,120],["北京",9223372036854775807,260]]}'
  );
  const mixedSpecs = charts.buildChartSpecs([mixedQuery]);
  assert.equal(mixedSpecs.charts.length, 1, 'safe sibling metric revenue_cny must still be charted');
  assert.equal(mixedSpecs.charts[0].metric, 'revenue_cny');
  assert.equal(mixedSpecs.charts[0].dimension, 'city');

  // Case B: query has ONLY category + unsafe integer metric -> must not forge approximate chart
  const unsafeOnly = apiMod.parseJsonPreserveIntegers(
    '{"status":"success","truncated":false,"columns":["city","big_tx_total"],"rows":[["上海",9007199254740993],["北京",9007199254740995]]}'
  );
  const unsafeSpecs = charts.buildChartSpecs([unsafeOnly]);
  assert.equal(unsafeSpecs.charts.length, 0, 'unsafe integer metric must not be coerced to lossy float chart');

  // Case C: query has unsafe integer column + safe numeric column (no text dimension) -> unsafe integer must NOT become text category dimension
  const unsafeDimCandidate = apiMod.parseJsonPreserveIntegers(
    '{"status":"success","truncated":false,"columns":["account_key","revenue_cny"],"rows":[[9007199254740993,100],[9007199254740995,200]]}'
  );
  const dimSpecs = charts.buildChartSpecs([unsafeDimCandidate]);
  assert.equal(dimSpecs.charts.length, 0, 'unsafe integer must not be misclassified as text dimension');

  // Case D: formatValue on ExactInteger never rounds
  const exactVal = apiMod.parseJsonPreserveIntegers('9007199254740993');
  assert.strictEqual(charts.formatValue(exactVal), '9007199254740993');
});

test('Layer 2: sources-page.js profile rendering preserves unsafe integer minimum/maximum without Number() precision loss', async () => {
  const aliasMap = {
    '@core/api': path.join(coreRoot, 'api.js'),
    '@components/confirm-dialog': path.join(jsRoot, 'components/confirm-dialog.js'),
    '@components/icons': path.join(jsRoot, 'components/icons.js'),
  };
  const hook = Module.registerHooks({
    resolve(specifier, context, nextResolve) {
      const [base, query] = specifier.split('?');
      if (aliasMap[base]) {
        return { url: pathToFileURL(aliasMap[base]).href + (query ? `?${query}` : ''), shortCircuit: true };
      }
      return nextResolve(specifier, context);
    },
    load(url, context, nextLoad) {
      if (url.startsWith('file://') && url.split('?')[0].endsWith('.js')) {
        return { format: 'module', source: fs.readFileSync(new URL(url), 'utf8'), shortCircuit: true };
      }
      return nextLoad(url, context);
    },
  });

  const prevFetch = globalThis.fetch;
  try {
    globalThis.fetch = async (url) => {
      if (url === '/api/sources') {
        return new Response('[{"id":"s1","name":"BigIntSrc","kind":"db","table_count":1,"row_count":2,"archived":false}]', { status: 200 });
      }
      if (url === '/api/sources/s1') {
        return new Response('{"id":"s1","name":"BigIntSrc","kind":"db","table_count":1,"row_count":2,"archived":false,"tables":[{"name":"big_t","row_count":2}]}', { status: 200 });
      }
      if (url.startsWith('/api/sources/s1/preview')) {
        return new Response('{"row_count":2,"columns":[{"name":"big_col","original_name":"big_col","type":"INTEGER","primary_key":false}],"rows":[[-9223372036854775808],[9223372036854775807]]}', { status: 200 });
      }
      if (url.startsWith('/api/sources/s1/profile')) {
        return new Response('{"tables":[{"name":"big_t","row_count":2,"column_count":1,"null_cells":0,"null_ratio":0,"columns":[{"name":"big_col","original_name":"big_col","storage_type":"INTEGER","non_null_count":2,"null_count":0,"null_ratio":0,"distinct_count":2,"distinct_ratio":1,"minimum":-9223372036854775808,"maximum":9223372036854775807,"semantic":{"status":"auto","suggested_role":"identifier","confidence":0.9,"evidence":[]}}]}]}', { status: 200 });
      }
      throw new Error('Unexpected URL: ' + url);
    };

    const els = new Map();
    const byId = (id) => {
      if (!els.has(id)) {
        const node = createFakeEl('div');
        node.parentElement = createFakeEl('div');
        node.closest = () => createFakeEl('div');
        els.set(id, node);
      }
      return els.get(id);
    };
    byId('source-table').value = 'big_t';
    const doc = {
      createElement: (tag) => createFakeEl(tag),
      getElementById: byId,
      querySelector: () => createFakeEl('div'),
      querySelectorAll: () => [],
      addEventListener() {},
      defaultView: {
        ResizeObserver: class { observe() {} disconnect() {} },
        fetch: (...args) => globalThis.fetch(...args),
        addEventListener() {},
        removeEventListener() {},
      },
    };
    const scope = {
      document: doc,
      fetch: (...args) => globalThis.fetch(...args),
      run: (fn, _m, opts) => fn(opts),
      activate() {},
      deactivate() {},
      destroy() {},
      destroyed: false,
      active: true,
    };

    const { mountSourcesPage } = await import(
      pathToFileURL(path.join(jsRoot, 'pages/sources-page.js')).href + `?t=${Date.now()}`
    );
    const page = mountSourcesPage({ scope, sharedShell: { setBusy() {} } });
    await page.ready;
    // Trigger selecting the source
    const firstSourceRow = byId('source-list').children[0];
    const sourceBtn = firstSourceRow.children[0];
    for (const fn of sourceBtn.listeners.click || []) await fn();
    // Wait microtasks
    await new Promise((r) => setTimeout(r, 30));

    const previewTexts = collectText(byId('source-preview'));
    assert.ok(previewTexts.includes('-9223372036854775808'), 'source preview must show exact int64 min');
    assert.ok(previewTexts.includes('9223372036854775807'), 'source preview must show exact int64 max');

    const profileTexts = collectText(byId('quality-fields'));
    const rangeText = profileTexts.find((s) => s.includes('–')) || '';
    assert.ok(
      rangeText.includes('-9223372036854775808') && rangeText.includes('9223372036854775807'),
      `profile range must not lose precision via Number().toLocaleString, got: ${rangeText}`
    );
    page.destroy();
  } finally {
    globalThis.fetch = prevFetch;
    hook.deregister();
  }
});
