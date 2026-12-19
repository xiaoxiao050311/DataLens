const {test} = require('node:test');
const assert = require('node:assert/strict');
const charts = require('../src/datalens/static/charts.js');

// Lightweight DOM mock for verifying real browser ES Modules & chart geometry in Node.
class Element {
  constructor(tag) {
    this.tag = tag;
    this.ownerDocument = globalThis.document ?? null;
    this.children = [];
    this.attributes = {};
    this.style = {
      setProperty(name, value) { this[name] = String(value); },
      getPropertyValue(name) { return this[name] ?? ''; },
      removeProperty(name) { const previous = this[name] ?? ''; delete this[name]; return previous; },
    };
    this.handlers = {};
    this.value = '';
    this.clientWidth = 0;
    this.scrollHeight = 100;
    this.scrollTop = 0;
    this.disabled = false;
    this.className = '';
    this.hidden = false;
    this.open = false;
    this.dataset = {};
    this._text = '';
    this.classList = {
      add: name => { this.className = (this.className + ' ' + name).trim(); },
      toggle: () => {},
      remove: () => {},
      contains: () => false,
    };
  }
  append(...children) { this.children.push(...children); }
  prepend(...children) { this.children.unshift(...children); }
  insertBefore(child, anchor) { this.children.splice(this.children.indexOf(anchor), 0, child); }
  focus() {}
  showModal() { this.open = true; }
  close() { this.open = false; }
  remove() {}
  contains() { return false; }
  closest() { return null; }
  querySelectorAll() { return []; }
  querySelector() { return null; }
  getBoundingClientRect() { return {width: 100, height: 30, top: 0, right: 100, bottom: 30, left: 0}; }
  replaceChildren(...children) { this.children = children; this._text = ''; }
  set textContent(text) { this._text = String(text); this.children = []; }
  get textContent() { return this._text + this.children.map(x => typeof x === 'string' ? x : x.textContent).join(''); }
  setAttribute(key, value) {
    this.attributes[key] = String(value);
    if (key === 'class') this.className = String(value);
  }
  getAttribute(key) { return Object.hasOwn(this.attributes, key) ? this.attributes[key] : null; }
  removeAttribute(key) { delete this.attributes[key]; }
  hasAttribute(key) { return Object.hasOwn(this.attributes, key); }
  addEventListener(name, fn) { this.handlers[name] = fn; }
}

const mockDocument = {
  createElement: name => new Element(name),
  createElementNS: (_, name) => new Element(name),
  createTextNode: text => String(text),
  addEventListener: () => {},
  querySelectorAll: () => [],
  getElementById: () => null,
  body: new Element('body'),
};

function descendants(element) {
  return [element, ...element.children.flatMap(x => typeof x === 'string' ? [] : descendants(x))];
}

function byClass(element, className) {
  return descendants(element).filter(x => x.className.split(/\s+/).includes(className));
}

function query(columns, rows, extras = {}) {
  return {sql: 'SELECT fixture', status: 'success', columns, rows, truncated: false, duration_ms: 1.5, error: null, ...extras};
}

function withDOM(fn) {
  const previous = global.document;
  global.document = mockDocument;
  try { return fn(); } finally { global.document = previous; }
}

async function withDOMAsync(fn) {
  const previous = global.document;
  global.document = mockDocument;
  try { return await fn(); } finally { global.document = previous; }
}

test('native SVG line skips null points, exposes exact values and keyboard readout', () => withDOM(() => {
  const target = new Element('div');
  const count = charts.renderCharts(target, [query(['month', 'revenue_cny'], [
    ['2025-01', 68400], ['2025-02', null], ['2025-03', 76465]
  ])]);
  assert.equal(count, 1);
  assert.equal(byClass(target, 'chart-point').length, 2);
  const path = byClass(target, 'chart-line')[0];
  assert.equal((path.attributes.d.match(/M /g) || []).length, 2, 'NULL separates segments');
  byClass(target, 'chart-point')[0].handlers.focus();
  assert.match(byClass(target, 'chart-readout')[0].textContent, /2025-01.*68,400/);
  assert.match(target.textContent, /无数据.*不按 0 处理/);
  assert.match(target.textContent, /单位：万/);
}));

test('line chart adapts viewBox width to narrow container without crowding X ticks', () => withDOM(() => {
  const target = new Element('div');
  const rows = Array.from({length: 12}, (_, i) => [`2025-${String(i + 1).padStart(2, '0')}`, (i + 1) * 1000]);
  charts.renderCharts(target, [query(['month', 'revenue_cny'], rows)], true, null, {}, '', 340);
  const svgNode = byClass(target, 'line-chart')[0];
  assert.equal(svgNode.attributes.viewBox, '0 0 340 204');
  const tickLabels = descendants(svgNode)
    .filter(n => n.tag === 'text' && n.attributes.y === '194')
    .map(n => n.textContent);
  assert.ok(tickLabels.length <= 5, `expected thinned X ticks on 340px, got ${tickLabels.length}`);
  assert.equal(tickLabels[0], '2025-01');
  assert.equal(tickLabels[tickLabels.length - 1], '2025-12');
}));

test('chart grid exposes count-aware layouts and keeps generic field labels neutral', () => withDOM(() => {
  const target = new Element('div');
  const makeQuery = (metricCount, offset = 0) => query(
    ['group_key', ...Array.from({length: metricCount}, (_, i) => 'metric_' + (offset + i + 1))],
    [['north', ...Array.from({length: metricCount}, (_, i) => i + 1)],
     ['south', ...Array.from({length: metricCount}, (_, i) => (i + 1) * 2)]]
  );
  const cases = [
    {count: 1, queries: [makeQuery(1)]},
    {count: 2, queries: [makeQuery(2)]},
    {count: 3, queries: [makeQuery(3)]},
    {count: 4, queries: [makeQuery(2), makeQuery(2, 2)]},
    {count: 5, queries: [makeQuery(3), makeQuery(2, 3)]},
    {count: 6, queries: [makeQuery(3), makeQuery(3, 3)]}
  ];
  for (const item of cases) {
    assert.equal(charts.renderCharts(target, item.queries, true), item.count);
    const grid = byClass(target, 'query-chart-grid')[0];
    assert.ok(grid.className.split(/\s+/).includes('charts-count-' + item.count), grid.className);
    assert.equal(byClass(target, 'query-chart-card').length, item.count);
  }
  charts.renderCharts(target, [makeQuery(1)], true);
  assert.equal(byClass(target, 'chart-source')[0].textContent,
    '查询 1 · 分组字段：group_key · 2 个类别');
  assert.match(byClass(target, 'query-chart-title')[0].textContent, /metric_1/);
  assert.doesNotMatch(target.textContent, /销售额|商品类别|订单量|城市/);
}));

test('generic charts preserve schema names and confirmed units in the UI and SVG export', () => withDOM(() => {
  const target = new Element('div');
  const fixture = query(['dteday', 'cnt'], [
    ['2011-01-01', 100], ['2011-01-02', 200]
  ]);
  charts.renderCharts(target, [fixture], true, null, {cnt: 'rentals'});
  const title = byClass(target, 'query-chart-title')[0].textContent;
  assert.match(title, /cnt（rentals）/);
  assert.match(byClass(target, 'chart-source')[0].textContent, /时间字段：dteday/);
  assert.doesNotMatch(target.textContent, /销售额|商品类别|城市/);
  const readout = byClass(target, 'chart-readout')[0];
  assert.equal(readout.textContent, '选择数据点查看数值');
  byClass(target, 'chart-point')[0].handlers.focus();
  assert.match(readout.textContent, /cnt（rentals）/);
  assert.match(readout.textContent, /rentals/);
  const spec = charts.buildChartSpecs([fixture], true).charts[0];
  const svg = charts.exportSVG(spec, true, {cnt: 'rentals'});
  assert.match(svg, /cnt（rentals）/);
  assert.match(svg, /DataLens/);
  assert.doesNotMatch(svg, /Sales Studio/);
}));

test('category and composition charts render direct labels and never leak prior data', () => withDOM(() => {
  const target = new Element('div');
  charts.renderCharts(target, [query(['city', 'profit_cny'], [['A', -10], ['B', 30]])]);
  assert.equal(byClass(target, 'result-bar-row').length, 2);
  assert.match(byClass(target, 'result-bar-row')[0].textContent, /B30/);
  const negative = byClass(target, 'negative')[0];
  assert.equal(negative.style.width, '25%');
  assert.equal(negative.style.left, '0%');
  charts.renderCharts(target, [query(['category', 'share_pct'], [['电子', 60], ['日用', 40]])]);
  assert.equal(byClass(target, 'result-bar-row').length, 0);
  assert.equal(byClass(target, 'donut-chart').length, 1);
  assert.match(byClass(target, 'donut-legend')[0].textContent, /电子60%.*日用40%/);
  assert.match(byClass(target, 'donut-total')[0].textContent, /100%/);
}));

test('failed and legacy results do not create charts; truncated and scalar use table fallback', () => withDOM(() => {
  const target = new Element('div');
  assert.equal(charts.renderCharts(target, [query(['city', 'revenue'], [['A', 1], ['B', 2]], {truncated: true})]), 0);
  assert.match(target.textContent, /不适合自动生成图表/);
  assert.equal(charts.renderCharts(target, [query(['total'], [[1713]])]), 0);
  assert.equal(byClass(target, 'query-chart-card').length, 0);
  assert.equal(charts.renderCharts(target, [{status: 'error'}]), 0);
  assert.equal(target.hidden, true);
  assert.equal(charts.renderCharts(target, undefined), 0);
  assert.equal(target.hidden, true);
}));

test('explicit chart preferences flow from the user question into the multi-chart renderer', () => withDOM(() => {
  const target = new Element('div');
  const orders = query(['status', 'order_count'], [['cancelled', 87], ['completed', 1378], ['paid', 180], ['shipped', 155]]);
  const products = query(['category', 'product_count'], [['家居生活', 2], ['数码电器', 2], ['服饰配件', 2], ['美妆个护', 2], ['食品饮品', 2]]);
  const question = '请分别统计：\n1. 统计 orders 表中不同 status 对应的订单数量，使用柱状图展示。\n2. 统计 products 表中不同 category 对应的商品数量，使用环形图展示。\n要求：图表必须使用真实数据。';
  assert.equal(charts.renderCharts(target, [orders, products], false, null, {}, question), 2);
  assert.equal(byClass(target, 'result-bar-row').length, 4);
  assert.equal(byClass(target, 'donut-chart').length, 1);
  assert.match(byClass(target, 'query-chart-title')[1].textContent, /商品分类数量/);
  assert.match(byClass(target, 'donut-legend')[0].textContent, /家居生活2.*20%/);
  assert.match(byClass(target, 'donut-total')[0].textContent, /10/);
}));

test('DataLens theme palette uses #0066cc and #0d9488 in SVG export', () => {
  const spec = charts.buildChartSpecs([query(['month', 'revenue_cny'], [['2025-01', 10], ['2025-02', 20]])]).charts[0];
  const lineSvg = charts.exportSVG(spec);
  assert.match(lineSvg, /stroke="#0066cc"/);
  const donutSpec = charts.buildChartSpecs([query(['category', 'share_pct'], [['电子', 60], ['日用', 40]])]).charts[0];
  const donutSvg = charts.exportSVG(donutSpec);
  assert.match(donutSvg, /stroke="#0066cc"/);
  assert.match(donutSvg, /stroke="#0d9488"/);
});

test('markdown ES module constructs safe DOM, strips SVG, and extracts 1-based AI tables', async () => {
  const {renderMarkdownAnswer} = await import('../src/datalens/static/js/core/markdown.js');
  await withDOMAsync(async () => {
    const target = new Element('div');
    const clicked = [];
    const {aiTables} = renderMarkdownAnswer(
      target,
      '## 月度分析\n\n> 核心结论：**销售额持续增长**\n\n1. **高峰**\n2. `amount`\n\n```sql\nSELECT 1\n```\n<img src=x onerror=alert(1)>\n<svg><path d="M0 0"/></svg>\n\n| 月份 | **客单价** | 环比变化 |\n|---|---|---|\n| 2025-02 | ¥500.61 | +20.8% |\n\n| 分类 | 数量 |\n|---|---|\n| 日用 | 10 |',
      {
        collapseTablesAsAnchors: true,
        onTableClick: index => clicked.push(index),
      }
    );
    assert.deepEqual(target.children.slice(0, 4).map(n => n.tag), ['h2', 'blockquote', 'ol', 'pre']);
    assert.equal(descendants(target).filter(n => n.tag === 'img').length, 0);
    assert.match(target.textContent, /<img src=x/);
    assert.doesNotMatch(target.textContent, /<svg|<\/svg>/);
    assert.equal(aiTables.length, 2);
    assert.equal(aiTables[0].tableIndex, 1);
    assert.deepEqual(aiTables[0].rows, [['月份', '客单价', '环比变化'], ['2025-02', '¥500.61', '+20.8%']]);
    assert.equal(aiTables[1].tableIndex, 2);
    assert.deepEqual(aiTables[1].rows, [['分类', '数量'], ['日用', '10']]);
    const anchors = byClass(target, 'ai-table-anchor');
    assert.equal(anchors.length, 2);
    anchors[1].handlers.click();
    anchors[0].handlers.click();
    assert.deepEqual(clicked, [2, 1]);
  });
});

test('layout-state ES module enforces sidebar-dependent / 1016 / 768 breakpoints without clobbering manual preference', async () => {
  const {computeLayout} = await import('../src/datalens/static/js/core/layout-state.js');
  // With the default 294px sidebar, three columns fit at 1258px and above.
  const wide = computeLayout({viewportWidth: 1440, inspectorOpen: true, manualCollapsed: false});
  assert.equal(wide.sidebarEffective, 'expanded');
  assert.equal(wide.inspectorMode, 'docked');
  assert.equal(wide.inspectorWidth, 494);

  const w1280 = computeLayout({viewportWidth: 1280, inspectorOpen: true, manualCollapsed: false});
  assert.equal(w1280.sidebarEffective, 'expanded');
  assert.equal(w1280.inspectorWidth, 423);

  const boundary = computeLayout({viewportWidth: 1258, inspectorOpen: true, manualCollapsed: false});
  assert.equal(boundary.sidebarEffective, 'expanded');
  assert.equal(boundary.inspectorWidth, 420);
  const belowBoundary = computeLayout({viewportWidth: 1257, inspectorOpen: true, manualCollapsed: false});
  assert.equal(belowBoundary.sidebarEffective, 'collapsed');
  const w1216 = computeLayout({viewportWidth: 1216, inspectorOpen: true, manualCollapsed: false});
  assert.equal(w1216.sidebarEffective, 'collapsed');
  assert.equal(w1216.inspectorWidth, 502);
  const narrowerSidebar = computeLayout({viewportWidth: 1216, inspectorOpen: true, manualCollapsed: false, desiredSidebarWidth: 252});
  assert.equal(narrowerSidebar.sidebarEffective, 'expanded');
  assert.equal(narrowerSidebar.inspectorWidth, 420);

  // 1280px when inspector dragged wide enough to squeeze chat < 520 -> auto-collapse sidebar
  const squeezed = computeLayout({viewportWidth: 1280, inspectorOpen: true, manualCollapsed: false, desiredInspectorWidth: 560});
  assert.equal(squeezed.sidebarEffective, 'collapsed');

  // 1024px (1016 <= W < 1258 with the default sidebar) -> auto-collapse when inspector opens
  const medium = computeLayout({viewportWidth: 1024, inspectorOpen: true, manualCollapsed: false, desiredInspectorWidth: 460});
  assert.equal(medium.sidebarEffective, 'collapsed');
  assert.equal(medium.inspectorMode, 'docked');
  // When inspector closes at 1024px, manual preference (expanded) is restored
  const mediumClosed = computeLayout({viewportWidth: 1024, inspectorOpen: false, manualCollapsed: false});
  assert.equal(mediumClosed.sidebarEffective, 'expanded');

  // 1015px -> sheet overlay mode
  const tablet = computeLayout({viewportWidth: 1015, inspectorOpen: true, manualCollapsed: false});
  assert.equal(tablet.inspectorMode, 'sheet');

  // 768px / 390px -> drawer mode + sheet inspector
  const mobile = computeLayout({viewportWidth: 390, inspectorOpen: true, manualCollapsed: false});
  assert.equal(mobile.isMobile, true);
  assert.equal(mobile.sidebarEffective, 'drawer');
  assert.equal(mobile.inspectorMode, 'sheet');
});

test('charts-adapter ES module passes rawIndex and 1-based AI table index accurately', async () => {
  const mod = await import('../src/datalens/static/js/core/charts-adapter.js');
  const calls = [];
  const prevExports = globalThis.SalesExports;
  globalThis.SalesExports = {
    csvExport: async (...args) => calls.push(['csv', ...args]),
    aiTableExport: async (...args) => calls.push(['xlsx', ...args]),
  };
  try {
    const turn = {id: 7};
    const q = query(['a'], [[1]]);
    await mod.exportQueryCsvFile('sess-1', turn, 1, q);
    await mod.exportAiTableXlsxFile('sess-1', turn, 2, [['h'], ['v']]);
    assert.deepEqual(calls, [
      ['csv', 'sess-1', turn, 1, q],
      ['xlsx', 'sess-1', turn, 1, [['h'], ['v']]],
    ]);
  } finally {
    globalThis.SalesExports = prevExports;
  }
});

test('evidence-store ES module handles multi-page deletion, equal-count delete+append, and deleted completedBannerKey', async () => {
  const {
    EvidenceStore,
    isSameTurnSnapshot,
    needsFullConversationSync,
    fetchAuthoritativeConversationPages,
    runPostDeleteSync,
    runPostSubmitSync,
  } = await import('../src/datalens/static/js/core/evidence-store.js');

  await withDOMAsync(async () => {
    const store = new EvidenceStore();
    const mkTurn = (id) => ({
      id,
      question: `Q${id}`,
      answer: `A${id}`,
      query_results: [query(['x'], [[id]])],
    });

    // 0. Standalone deletion in another tab reduces turn_count -> triggers sync
    assert.equal(
      needsFullConversationSync({
        localTurns: [mkTurn(1), mkTurn(2), mkTurn(3)],
        localTotal: 3,
        localNextBefore: null,
        serverSyncNeeded: false,
        refreshedPage: {session_id: 's1', turn_count: 2, next_before_id: null, turns: [mkTurn(1), mkTurn(3)]},
      }),
      true
    );

    // 1. Delete + append in another tab cancels total count change (still 5 turns)
    const localTurns = [mkTurn(1), mkTurn(2), mkTurn(3), mkTurn(4), mkTurn(6)];
    store.loadSessionTurns('s1', localTurns);
    store.selectKey(EvidenceStore.turnKey('s1', 2));
    store.setSelectedQueryRawIndex(EvidenceStore.turnKey('s1', 2), 0);

    const pageLatest = {
      session_id: 's1',
      turn_count: 5,
      next_before_id: 4,
      turns: [mkTurn(4), mkTurn(5), mkTurn(6)],
    };
    const pageOlder = {
      session_id: 's1',
      turn_count: 5,
      next_before_id: null,
      turns: [mkTurn(1), mkTurn(3)], // turn 2 deleted!
    };

    assert.equal(
      needsFullConversationSync({
        localTurns,
        localTotal: 5,
        localNextBefore: null,
        serverSyncNeeded: false,
        refreshedPage: pageLatest,
      }),
      true
    );

    const fetched = [];
    const {pages, cursor} = await fetchAuthoritativeConversationPages({
      refreshedPage: pageLatest,
      localTurns,
      newlySavedId: 6,
      fetchPage: async (beforeId) => {
        fetched.push(beforeId);
        return pageOlder;
      },
    });
    assert.deepEqual(fetched, [4]);
    assert.equal(cursor, null);
    assert.equal(pages.length, 2);

    // Promote live turn 7 while inspector watches turn 2 -> sets completedBannerKey to turn 7
    const live = store.startLiveRun('Q7', 's1');
    const promoted = store.promoteLiveRun(live.key, 's1', mkTurn(7), true);
    assert.equal(promoted.showBanner, true);
    assert.equal(store.completedBannerKey, EvidenceStore.turnKey('s1', 7));

    // Suppose before sync completes, another tab deletes both turn 2 and newly saved turn 7
    const authoritativeIds = [1, 3, 4, 5, 6];
    for (const p of pages) {
      for (const t of p.turns) store.upsertSavedTurn('s1', t);
    }
    const {activeChanged, removedKeys} = store.syncSavedTurns('s1', authoritativeIds);
    assert.equal(activeChanged, true);
    assert.equal(removedKeys.includes(EvidenceStore.turnKey('s1', 2)), true);
    assert.equal(removedKeys.includes(EvidenceStore.turnKey('s1', 7)), true);
    assert.equal(store.byKey.has(EvidenceStore.turnKey('s1', 2)), false);
    assert.equal(store.byKey.has(EvidenceStore.turnKey('s1', 7)), false);
    assert.equal(store.activeQueryRawIndex.has(EvidenceStore.turnKey('s1', 2)), false);
    assert.equal(store.completedBannerKey, null);
    assert.equal(store.activeKey, EvidenceStore.turnKey('s1', 6));
    assert.deepEqual(store.order, authoritativeIds.map((id) => EvidenceStore.turnKey('s1', id)));

    // 2. Clean single-tab match does not trigger pagination sync
    assert.equal(
      needsFullConversationSync({
        localTurns: [mkTurn(1), mkTurn(2), mkTurn(3)],
        localTotal: 3,
        localNextBefore: null,
        serverSyncNeeded: false,
        refreshedPage: {session_id: 's1', turn_count: 3, next_before_id: null, turns: [mkTurn(1), mkTurn(2), mkTurn(3)]},
      }),
      false
    );

    // 3. Reused SQLite max turn ID (same id=2, turn_count=3, next_before_id=null, different content) triggers sync
    const replacedTurn2 = {
      id: 2,
      created_at: '2026-12-10T01:00:00Z',
      question: 'B new Q',
      answer: 'B new A',
      query_results: [query(['x'], [[99]])],
    };
    assert.equal(isSameTurnSnapshot(mkTurn(2), replacedTurn2), false);
    assert.equal(
      needsFullConversationSync({
        localTurns: [mkTurn(1), mkTurn(2), mkTurn(3)],
        localTotal: 3,
        localNextBefore: null,
        serverSyncNeeded: false,
        refreshedPage: {
          session_id: 's1',
          turn_count: 3,
          next_before_id: null,
          turns: [mkTurn(1), replacedTurn2, mkTurn(3)],
        },
      }),
      true
    );

    // 4. runPostSubmitSync handles sidebar failure cleanly and still reconciles conversation details
    let detailCalls = 0;
    let reconciledPages = null;
    await runPostSubmitSync({
      sessionId: 's1',
      newlySavedId: 3,
      getState: () => ({
        activeSessionId: 's1',
        localTurns: [mkTurn(1), mkTurn(2), mkTurn(3)],
        localTotal: 3,
        localNextBefore: null,
        serverSyncNeeded: false,
      }),
      refreshSidebar: async () => {
        throw new Error('sidebar down');
      },
      fetchConversation: async () => {
        detailCalls += 1;
        return {
          session_id: 's1',
          turn_count: 3,
          next_before_id: null,
          turns: [mkTurn(1), replacedTurn2, mkTurn(3)],
        };
      },
      onReconcile: (pages) => {
        reconciledPages = pages;
      },
      onError: (err) => {
        assert.fail('Unexpected error: ' + err.message);
      },
    });
    assert.equal(detailCalls, 1);
    assert.equal(reconciledPages?.length, 1);

    // 5. runPostSubmitSync fast path on multi-page single-tab append: strictly 1 detail GET, zero pagination
    let paginatedFetchCount = 0;
    let matchedCalled = false;
    await runPostSubmitSync({
      sessionId: 's1',
      newlySavedId: 5,
      getState: () => ({
        activeSessionId: 's1',
        localTurns: [mkTurn(1), mkTurn(2), mkTurn(3), mkTurn(4), mkTurn(5)],
        localTotal: 5,
        localNextBefore: null,
        serverSyncNeeded: false,
      }),
      refreshSidebar: async () => ({session_id: 's1', turn_count: 5}),
      fetchConversation: async (_sid, beforeId) => {
        paginatedFetchCount += 1;
        assert.equal(beforeId, null);
        return {
          session_id: 's1',
          turn_count: 5,
          next_before_id: 3,
          turns: [mkTurn(3), mkTurn(4), mkTurn(5)],
        };
      },
      onMatched: () => {
        matchedCalled = true;
      },
      onReconcile: () => {
        assert.fail('Should not paginate or reconcile on clean multi-page append');
      },
    });
    assert.equal(paginatedFetchCount, 1);
    assert.equal(matchedCalled, true);

    // 6. runPostSubmitSync hits maxExtraPages cap -> calls onIncomplete and preserves unverified earlier turns
    store.loadSessionTurns('s1', [mkTurn(1), mkTurn(2), mkTurn(3), mkTurn(4)]);
    store.selectKey(EvidenceStore.turnKey('s1', 1));
    let incompleteTriggered = false;
    let reconcileTriggered = false;
    await runPostSubmitSync({
      sessionId: 's1',
      newlySavedId: 4,
      maxExtraPages: 0,
      getState: () => ({
        activeSessionId: 's1',
        localTurns: [mkTurn(1), mkTurn(2), mkTurn(3), mkTurn(4)],
        localTotal: 4,
        localNextBefore: null,
        serverSyncNeeded: false,
      }),
      refreshSidebar: async () => null,
      fetchConversation: async () => ({
        session_id: 's1',
        turn_count: 4,
        next_before_id: 3,
        turns: [mkTurn(3), replacedTurn2, mkTurn(4)], // swapped id order simulates mismatch
      }),
      onReconcile: () => {
        reconcileTriggered = true;
      },
      onIncomplete: () => {
        incompleteTriggered = true;
      },
    });
    assert.equal(incompleteTriggered, true);
    assert.equal(reconcileTriggered, false);
    assert.equal(store.byKey.has(EvidenceStore.turnKey('s1', 1)), true);
    assert.equal(store.activeKey, EvidenceStore.turnKey('s1', 1));
    assert.equal(store.order.length, 4);

    // 7. promoteLiveRun with reused SQLite max turn ID clears old activeQueryRawIndex, avoids duplicate order keys, and flags wasViewingReplaced
    const prevTurn2 = {
      id: 2,
      created_at: '2026-12-10T00:10:00Z',
      question: 'Old Q2',
      answer: 'Old A2',
      query_results: [query(['x'], [[1]]), query(['y'], [[2]])],
    };
    const reusedTurn2 = {
      id: 2,
      created_at: '2026-12-10T02:00:00Z',
      question: 'New Q2 reused ID',
      answer: 'New A2 reused ID',
      query_results: [query(['z'], [[3]]), query(['w'], [[4]])],
    };
    store.loadSessionTurns('s1', [mkTurn(1), prevTurn2]);
    const key2 = EvidenceStore.turnKey('s1', 2);
    store.selectKey(key2);
    store.setSelectedQueryRawIndex(key2, 1);
    const liveReused = store.startLiveRun(reusedTurn2.question, 's1');
    const promoReused = store.promoteLiveRun(liveReused.key, 's1', reusedTurn2, true);
    assert.equal(promoReused.wasViewingReplaced, true);
    assert.equal(promoReused.wasFollowingLive, false);
    assert.equal(promoReused.showBanner, false);
    assert.equal(store.completedBannerKey, null);
    assert.equal(store.activeQueryRawIndex.has(key2), false);
    assert.deepEqual(store.order, [EvidenceStore.turnKey('s1', 1), key2]);
    assert.equal(store.get(key2).turn.question, 'New Q2 reused ID');

    // 8. runPostSubmitSync fast path with non-null next_before_id when older pages remain unloaded
    const pagedLocalTurns = [mkTurn(11), mkTurn(12), mkTurn(13), mkTurn(14), mkTurn(15)];
    let pagedDetailCalls = 0;
    let pagedMatched = false;
    await runPostSubmitSync({
      sessionId: 's1',
      newlySavedId: 15,
      getState: () => ({
        activeSessionId: 's1',
        localTurns: pagedLocalTurns,
        localTotal: 25,
        localNextBefore: 11,
        serverSyncNeeded: false,
      }),
      refreshSidebar: async () => ({session_id: 's1', turn_count: 25}),
      fetchConversation: async (_sid, beforeId) => {
        pagedDetailCalls += 1;
        assert.equal(beforeId, null);
        return {
          session_id: 's1',
          turn_count: 25,
          next_before_id: 11,
          turns: pagedLocalTurns,
        };
      },
      onMatched: () => {
        pagedMatched = true;
      },
      onReconcile: () => {
        assert.fail('Non-null cursor fast path should not paginate when latest window matches');
      },
    });
    assert.equal(pagedDetailCalls, 1);
    assert.equal(pagedMatched, true);

    // 9. fetchAuthoritativeConversationPages default dynamic budget scales beyond fixed 50 pages (>50 extra pages)
    const manyLocalTurns = Array.from({length: 56}, (_, i) => mkTurn(i + 1));
    let dynamicCalls = 0;
    const dynamicRes = await fetchAuthoritativeConversationPages({
      refreshedPage: {session_id: 's1', turn_count: 56, next_before_id: 56, turns: [mkTurn(56)]},
      localTurns: manyLocalTurns,
      newlySavedId: 56,
      fetchPage: async (beforeId) => {
        dynamicCalls += 1;
        const id = beforeId - 1;
        return {
          session_id: 's1',
          turn_count: 56,
          next_before_id: id > 1 ? id : null,
          turns: [mkTurn(id)],
        };
      },
    });
    assert.equal(dynamicCalls, 55);
    assert.equal(dynamicRes.complete, true);
    assert.equal(dynamicRes.cursor, null);

    // 10. fetchAuthoritativeConversationPages rejects stalled cursor even if corrupted page includes id <= oldestLocalId
    let badCursorCalls = 0;
    const badCursorRes = await fetchAuthoritativeConversationPages({
      refreshedPage: {session_id: 's1', turn_count: 3, next_before_id: 5, turns: [mkTurn(5)]},
      localTurns: [mkTurn(1), mkTurn(2), mkTurn(5)],
      newlySavedId: 5,
      fetchPage: async (beforeId) => {
        badCursorCalls += 1;
        return {
          session_id: 's1',
          turn_count: 3,
          next_before_id: beforeId, // stalled cursor before reaching turn 2
          turns: [mkTurn(1)],
        };
      },
    });
    assert.equal(badCursorCalls, 1);
    assert.equal(badCursorRes.complete, false);
    assert.equal(badCursorRes.pages.length, 1);

    // 11. Same-second reused ID with identical sql/question/answer/run_stats/query_results.length and ONLY rows changed triggers sync & inspector refresh
    const turn2Row1 = {
      id: 2,
      created_at: '2026-12-10T01:00:00Z',
      question: 'Same Q',
      answer: 'Same A',
      sql: ['SELECT x FROM metrics'],
      run_stats: {duration_ms: 100},
      query_results: [query(['x'], [[1]])],
    };
    const turn2Row99 = {
      id: 2,
      created_at: '2026-12-10T01:00:00Z',
      question: 'Same Q',
      answer: 'Same A',
      sql: ['SELECT x FROM metrics'],
      run_stats: {duration_ms: 100},
      query_results: [query(['x'], [[99]])],
    };
    assert.equal(isSameTurnSnapshot(turn2Row1, turn2Row99), false);
    assert.equal(
      needsFullConversationSync({
        localTurns: [mkTurn(1), turn2Row1, mkTurn(3)],
        localTotal: 3,
        localNextBefore: null,
        serverSyncNeeded: false,
        refreshedPage: {
          session_id: 's1',
          turn_count: 3,
          next_before_id: null,
          turns: [mkTurn(1), turn2Row99, mkTurn(3)],
        },
      }),
      true
    );

    const keyTurn2 = EvidenceStore.turnKey('s1', 2);
    store.loadSessionTurns('s1', [mkTurn(1), turn2Row1, mkTurn(3)]);
    store.selectKey(keyTurn2);
    store.setSelectedQueryRawIndex(keyTurn2, 0);
    let inspectorReRendered = false;
    await runPostSubmitSync({
      sessionId: 's1',
      newlySavedId: 3,
      getState: () => ({
        activeSessionId: 's1',
        localTurns: [mkTurn(1), turn2Row1, mkTurn(3)],
        localTotal: 3,
        localNextBefore: null,
        serverSyncNeeded: false,
      }),
      refreshSidebar: async () => ({session_id: 's1', turn_count: 3}),
      fetchConversation: async () => ({
        session_id: 's1',
        turn_count: 3,
        next_before_id: null,
        turns: [mkTurn(1), turn2Row99, mkTurn(3)],
      }),
      onReconcile: (pages) => {
        const {needsInspectorRender} = store.reconcileTurnPages('s1', pages);
        inspectorReRendered = needsInspectorRender;
      },
    });
    assert.equal(inspectorReRendered, true);
    assert.equal(store.activeKey, keyTurn2);
    assert.deepEqual(store.get(keyTurn2).rawQueries[0].rows, [[99]]);

    // 12. Stalled/pending refreshSidebar never blocks fetchConversation or runPostSubmitSync completion
    let resolveSidebar;
    const sidebarPending = new Promise((resolve) => {
      resolveSidebar = resolve;
    });
    let concurrentDetailCalls = 0;
    let concurrentReconciled = false;
    let lateMeta = null;
    await runPostSubmitSync({
      sessionId: 's1',
      newlySavedId: 3,
      getState: () => ({
        activeSessionId: 's1',
        localTurns: [mkTurn(1), turn2Row1, mkTurn(3)],
        localTotal: 3,
        localNextBefore: null,
        serverSyncNeeded: false,
      }),
      refreshSidebar: () => sidebarPending,
      fetchConversation: async () => {
        concurrentDetailCalls += 1;
        return {
          session_id: 's1',
          turn_count: 3,
          next_before_id: null,
          turns: [mkTurn(1), turn2Row99, mkTurn(3)],
        };
      },
      onSidebarMeta: (meta) => {
        lateMeta = meta;
      },
      onReconcile: () => {
        concurrentReconciled = true;
      },
      onError: (err) => {
        assert.fail('Unexpected error: ' + err.message);
      },
    });
    assert.equal(concurrentDetailCalls, 1);
    assert.equal(concurrentReconciled, true);
    assert.equal(lateMeta, null);
    resolveSidebar({session_id: 's1', title: 'Late Sidebar Title'});
    await new Promise((resolve) => setTimeout(resolve, 0));
    assert.deepEqual(lateMeta, {session_id: 's1', title: 'Late Sidebar Title'});
  });
});

test('sidebar-store ES module prevents stale concurrent refresh from resurrecting deleted sessions', async () => {
  const {SidebarStore} = await import('../src/datalens/static/js/core/sidebar-store.js');
  await withDOMAsync(async () => {
    const store = new SidebarStore();

    // 1. Start stale refresh #1 (sessions has deleted 's1', groups waits)
    let resolveStaleGroups;
    const staleGroupsPending = new Promise((resolve) => {
      resolveStaleGroups = resolve;
    });
    const pStale = store.refresh({
      fetchSessions: async () => [{session_id: 's1', title: 'Deleted Session'}],
      fetchGroups: () => staleGroupsPending,
    });

    // 2. Newer post-delete refresh #2 finishes first with empty []
    const resNew = await store.refresh({
      fetchSessions: async () => [],
      fetchGroups: async () => ({items: []}),
    });
    assert.equal(resNew.stale, false);
    assert.deepEqual(store.sessions, []);
    assert.equal(store.listReady, true);

    // 3. Stale refresh #1 resolves later -> must NOT overwrite newer empty list
    resolveStaleGroups({items: [{id: 9, name: 'Old Group'}]});
    const resStale = await pStale;
    assert.equal(resStale.stale, true);
    assert.deepEqual(store.sessions, []);
    assert.deepEqual(store.groups, []);

    // 4. Stale refresh #3 rejecting after newer refresh #4 succeeded must NOT clobber listReady
    let rejectStaleFetch;
    const staleRejectPending = new Promise((_, reject) => {
      rejectStaleFetch = reject;
    });
    const pStaleReject = store.refresh({
      fetchSessions: () => staleRejectPending,
      fetchGroups: async () => ({items: []}),
    });
    const resFresh = await store.refresh({
      fetchSessions: async () => [{session_id: 's2', title: 'Active Session'}],
      fetchGroups: async () => ({items: []}),
    });
    assert.equal(resFresh.stale, false);
    assert.deepEqual(store.sessions, [{session_id: 's2', title: 'Active Session'}]);

    rejectStaleFetch(new Error('late network error'));
    const resLateErr = await pStaleReject;
    assert.equal(resLateErr.stale, true);
    assert.equal(store.listReady, true);
    assert.equal(store.loadError, null);
    assert.deepEqual(store.sessions, [{session_id: 's2', title: 'Active Session'}]);

    // 4b. Non-stale refresh failure sets listReady=false and loadError, then recovers cleanly
    await assert.rejects(
      () => store.refresh({
        fetchSessions: async () => [{session_id: 's2', title: 'Active Session'}],
        fetchGroups: async () => {
          throw new Error('Not Found');
        },
      }),
      /Not Found/
    );
    assert.equal(store.listReady, false);
    assert.equal(store.loadError, 'Not Found');

    const resRecovered = await store.refresh({
      fetchSessions: async () => [{session_id: 's2', title: 'Active Session'}],
      fetchGroups: async () => ({items: [{id: 'g1', name: '电商'}]}),
    });
    assert.equal(resRecovered.stale, false);
    assert.equal(store.listReady, true);
    assert.equal(store.loadError, null);
    assert.equal(store.groups.length, 1);

    // 5. runPostDeleteSync clears workspace on HTTP 404 even if concurrent sidebar refresh returns stale=true with s1 still present
    const {runPostDeleteSync} = await import('../src/datalens/static/js/core/evidence-store.js');
    store.sessions = [{session_id: 's1', title: 'Last Turn Deleted'}];
    let resolveNewerPostDelete;
    const newerPostDeletePending = new Promise((resolve) => {
      resolveNewerPostDelete = resolve;
    });
    let appliedAfterDelete = 'unset';
    const postDeletePromise = runPostDeleteSync({
      sessionId: 's1',
      refreshSidebar: () => {
        const stalePromise = store.refresh({
          fetchSessions: async () => [{session_id: 's1', title: 'Stale s1'}],
          fetchGroups: async () => ({items: []}),
        });
        // Interleave a newer refresh right after deletion started
        store.refresh({
          fetchSessions: () => newerPostDeletePending,
          fetchGroups: async () => ({items: []}),
        });
        return stalePromise;
      },
      fetchConversation: async () => {
        const err = new Error('Not Found');
        err.status = 404;
        throw err;
      },
      onApplySession: async (session) => {
        appliedAfterDelete = session;
      },
    });
    await postDeletePromise;
    assert.equal(appliedAfterDelete, null);

    resolveNewerPostDelete([]);
    await new Promise((resolve) => setTimeout(resolve, 0));
    assert.deepEqual(store.sessions, []);

    // 6. Search-time folder collapse stays isolated from localStorage across re-renders and clears when filter clears
    const prevStorage = globalThis.localStorage;
    const storageMap = new Map();
    globalThis.localStorage = {
      getItem: (k) => (storageMap.has(k) ? storageMap.get(k) : null),
      setItem: (k, v) => { storageMap.set(k, String(v)); },
    };
    try {
      store.groups = [{id: 'g-search', name: '电商分组'}];
      store.sessions = [{session_id: 's-search', title: '销售分析', group_id: 'g-search', source_id: 'src1'}];
      store.setFolderCollapsed('g-search', false);
      assert.equal(globalThis.localStorage.getItem('datalens:v2:folder-collapsed:g-search'), '0');

      store.filterText = '电商';
      assert.equal(store.buildView().datasets[0].collapsed, false);
      store.setFolderCollapsed('g-search', true);
      assert.equal(globalThis.localStorage.getItem('datalens:v2:folder-collapsed:g-search'), '0', 'search-time collapse must not overwrite localStorage');

      store.filterText = '电商分';
      assert.equal(store.buildView().datasets[0].collapsed, true, 'search-time collapse must persist across filter updates');

      store.filterText = '';
      assert.equal(store.buildView().datasets[0].collapsed, false, 'clearing search restores persisted folder collapse preference');
    } finally {
      globalThis.localStorage = prevStorage;
    }
  });
});

test('workspace-app ES module handles collapsed sidebar error reveal, decoupled write refresh, and draft-preserving retry', async () => {
  const path = require('node:path');
  const {pathToFileURL} = require('node:url');
  const {registerHooks} = require('node:module');

  const jsRoot = path.resolve(__dirname, '../src/datalens/static/js');
  const hook = registerHooks({
    resolve(specifier, context, nextResolve) {
      if (specifier.startsWith('@core/')) {
        return nextResolve(pathToFileURL(path.join(jsRoot, 'core', specifier.slice(6) + '.js')).href, context);
      }
      if (specifier.startsWith('@components/')) {
        return nextResolve(pathToFileURL(path.join(jsRoot, 'components', specifier.slice(12) + '.js')).href, context);
      }
      return nextResolve(specifier, context);
    },
  });

  const prevWindow = globalThis.window;
  const prevFetch = globalThis.fetch;
  const prevLocation = globalThis.location;
  const prevHistory = globalThis.history;
  const prevGetComputedStyle = globalThis.getComputedStyle;
  const prevCSS = globalThis.CSS;
  const prevGetById = mockDocument.getElementById;

  const elements = new Map();
  const getEl = (id) => {
    if (!elements.has(id)) {
      const node = new Element(id === 'question' ? 'textarea' : id === 'chat-source' ? 'select' : 'div');
      node.id = id;
      // WorkspaceApp owns a page root; this fixture supplies its existing ID-indexed nodes.
      if (id === 'analysis') {
        node.querySelector = selector => /^#[a-zA-Z][\w-]*$/.test(selector) ? getEl(selector.slice(1)) : null;
      }
      elements.set(id, node);
    }
    return elements.get(id);
  };

  try {
    // The unified SPA entry owns boot; importing WorkspaceApp is inert.
    const {WorkspaceApp} = await import('../src/datalens/static/js/pages/workspace.js');

    globalThis.window = {
      innerWidth: 1440,
      addEventListener: () => {},
      getComputedStyle: () => ({maxHeight: '200px'}),
    };
    globalThis.getComputedStyle = globalThis.window.getComputedStyle;
    // Fixture IDs are simple ASCII identifiers; reject unexpected inputs rather than mask selector errors.
    globalThis.CSS = {escape(value) {
      assert.match(value, /^[a-zA-Z][\w-]*$/);
      return value;
    }};
    globalThis.history = {replaceState: () => {}};
    globalThis.location = {search: '', pathname: '/', hash: ''};
    mockDocument.getElementById = getEl;

    await withDOMAsync(async () => {
      const fetchLog = [];
      let groupsShouldFail = true;
      let assignShouldFail = false;
      let concurrentRefreshGate = null;
      let slowPinGate = null;
      let s3PinnedOnServer = false;

      globalThis.fetch = async (url, opts) => {
        const u = String(url);
        const method = opts?.method || 'GET';
        fetchLog.push(`${method} ${u}`);
        if (u === '/api/conversation-groups' && method === 'POST') {
          return {ok: true, status: 201, json: async () => ({group: {id: 'g-new', name: '自动新分组'}})};
        }
        if (u === '/api/conversations/s3' && method === 'PATCH') {
          if (slowPinGate) {
            const gate = slowPinGate;
            slowPinGate = null;
            await gate;
          }
          s3PinnedOnServer = true;
          return {
            ok: true,
            status: 200,
            json: async () => ({session_id: 's3', title: 'Other Session', pinned: true, pinned_at: '2026-12-10'}),
          };
        }
        if (u.startsWith('/api/conversations/s2') && method === 'PATCH') {
          if (assignShouldFail) {
            return {ok: false, status: 500, json: async () => ({detail: 'Assign Err'})};
          }
          return {
            ok: true,
            status: 200,
            json: async () => ({session_id: 's2', title: 'Active Session', pinned: true, pinned_at: '2026-12-10'}),
          };
        }
        if (u === '/api/conversation-groups') {
          if (concurrentRefreshGate) {
            const gate = concurrentRefreshGate;
            concurrentRefreshGate = null;
            await gate;
          }
          if (groupsShouldFail) {
            return {ok: false, status: 404, json: async () => ({detail: 'Not Found'})};
          }
          return {ok: true, status: 200, json: async () => ({items: [{id: 'g1', name: '电商'}]})};
        }
        if (u === '/api/conversations') {
          return {
            ok: true,
            status: 200,
            json: async () => [{session_id: 's2', title: 'Active Session', source_id: 'src1', pinned: true, turn_count: 1}],
          };
        }
        if (u === '/api/sources') {
          return {ok: true, status: 200, json: async () => [{id: 'src1', name: '电商库', archived: false}]};
        }
        if (u === '/api/model-catalog') {
          return {ok: true, status: 200, json: async () => ({providers: [], active: null})};
        }
        if (u.startsWith('/api/sources/src1/profile')) {
          return {ok: true, status: 200, json: async () => ({units: {}})};
        }
        if (u === '/api/conversations/s2') {
          return {
            ok: true,
            status: 200,
            json: async () => ({session_id: 's2', title: 'Active Session', source_id: 'src1', turns: []}),
          };
        }
        if (u === '/api/conversations/s3') {
          return {
            ok: true,
            status: 200,
            json: async () => ({
              session_id: 's3',
              title: 'Other Session',
              source_id: 'src1',
              pinned: s3PinnedOnServer,
              pinned_at: s3PinnedOnServer ? '2026-12-10' : null,
              turns: [],
            }),
          };
        }
        if (u === '/api/conversations/missing') {
          return {ok: false, status: 404, json: async () => ({detail: 'Not Found'})};
        }
        return {ok: true, status: 200, json: async () => ({})};
      };

      const app = new WorkspaceApp();
      const sidebarEl = getEl('sidebar');
      const questionEl = getEl('question');
      const noticeEl = getEl('notice');

      // 1. Collapsed `recent` section + real handleTogglePin write succeeds -> refresh fails -> sections force-expand & lock collapse
      app.sidebarStore.collapsed.recent = true;
      app.initialRestoreDone = true;
      app.sources = [{id: 'src1', name: '电商库', archived: false}];
      app.sourceId = 'src1';
      app.active = {session_id: 's2', title: 'Active Session', source_id: 'src1', pinned: false};
      questionEl.value = 'unsent draft';

      fetchLog.length = 0;
      await app.handleTogglePin(app.active);
      assert.equal(app.active.pinned, true);
      assert.equal(fetchLog[0], 'PATCH /api/conversations/s2');
      assert.ok(fetchLog.slice(1).includes('GET /api/conversations'));
      assert.ok(fetchLog.slice(1).includes('GET /api/conversation-groups'));
      assert.match(noticeEl.textContent, /会话列表加载失败/);
      assert.doesNotMatch(noticeEl.textContent, /更新置顶状态失败/);

      const sectionsOnError = byClass(sidebarEl, 'sidebar-group');
      assert.equal(sectionsOnError.length, 3);
      for (const sec of sectionsOnError) {
        assert.equal(sec.dataset.collapsed, 'false', `${sec.dataset.groupKey} should force-expand on error`);
      }
      const recentOnError = sectionsOnError.find((s) => s.dataset.groupKey === 'recent');
      const recentToggle = descendants(recentOnError).find((n) => n.className.includes('sidebar-group-toggle'));
      assert.equal(recentToggle.disabled, true);
      await recentToggle.handlers.click();
      assert.equal(recentOnError.dataset.collapsed, 'false');
      assert.equal(app.sidebarStore.collapsed.recent, true);

      assert.match(sidebarEl.textContent, /数据集加载失败/);
      assert.match(sidebarEl.textContent, /置顶会话加载失败/);
      assert.match(sidebarEl.textContent, /会话加载失败。/);
      const retryBtn = descendants(sidebarEl).find((n) => n.id === 'retry-sessions');
      assert.ok(retryBtn, '#retry-sessions button must be rendered');

      // 2. Clicking real #retry-sessions -> retrySidebarLoad() recovers, clears sidebar error notice, fetches zero detail GETs, preserves draft
      groupsShouldFail = false;
      fetchLog.length = 0;
      await retryBtn.handlers.click();
      assert.equal(descendants(sidebarEl).some((n) => n.id === 'retry-sessions'), false);
      assert.equal(app.sidebarStore.listReady, true);
      assert.equal(app.sidebarStore.loadError, null);
      assert.equal(noticeEl.textContent, '');
      assert.equal(noticeEl.hidden, true);
      assert.equal(fetchLog.includes('GET /api/conversations/s2'), false);
      const recentAfterRecovery = byClass(sidebarEl, 'sidebar-group').find((s) => s.dataset.groupKey === 'recent');
      assert.equal(recentAfterRecovery.dataset.collapsed, 'true', 'user collapse state restored after recovery');
      assert.equal(app.active.session_id, 's2');
      assert.equal(questionEl.value, 'unsent draft');

      // 3. Brand-new WorkspaceApp (`sourceId === ''`) with ?source=src1&prompt=from-url fails -> #question enabled -> edit draft -> retry never sets value to '' or 'from-url'
      elements.clear();
      const freshApp = new WorkspaceApp();
      const freshSidebar = getEl('sidebar');
      const freshQ = getEl('question');
      assert.equal(freshApp.sourceId, '');
      assert.equal(freshApp.initialRestoreDone, false);

      globalThis.location = {search: '?source=src1&prompt=from-url', pathname: '/', hash: ''};
      groupsShouldFail = true;
      await freshApp.initialize();
      assert.equal(freshApp.initialRestoreDone, false);
      assert.equal(freshApp.sourceId, 'src1');
      assert.equal(freshQ.disabled, false, 'composer must stay enabled when initial sidebar load fails');
      assert.equal(freshQ.value, 'from-url');
      const sendButton = getEl('send');
      freshQ.value = '';
      freshApp.syncSendAvailability();
      assert.equal(sendButton.disabled, false, 'empty composer keeps the send action clickable');
      await freshApp.submitQuestion({preventDefault() {}});
      assert.equal(getEl('notice').textContent, '请先输入问题');
      freshQ.value = 'from-url';
      const retryInitBtn = descendants(freshSidebar).find((n) => n.id === 'retry-sessions');
      assert.ok(retryInitBtn);

      freshQ.value = 'edited before retry';
      const assignedValues = [];
      let backingQ = freshQ.value;
      Object.defineProperty(freshQ, 'value', {
        configurable: true,
        get: () => backingQ,
        set: (v) => {
          assignedValues.push(String(v));
          backingQ = String(v);
        },
      });
      groupsShouldFail = false;
      await retryInitBtn.handlers.click();
      assert.equal(freshApp.initialRestoreDone, true);
      assert.equal(freshQ.value, 'edited before retry');
      assert.equal(assignedValues.includes(''), false, 'retry must never blank draft during applySession');
      assert.equal(assignedValues.includes('from-url'), false, 'retry must never overwrite draft with URL prompt');

      // 4. Create succeeds + assign fails + concurrent stale refresh & second refresh both fail -> preserves BOTH notices, then recovery clears sidebar notice while keeping action notice
      const prevBodyAppend = mockDocument.body.append.bind(mockDocument.body);
      mockDocument.body.append = (dialog) => {
        prevBodyAppend(dialog);
        queueMicrotask(() => {
          const input = descendants(dialog).find((n) => n.tag === 'input');
          if (input) input.value = '自动新分组';
          const form = descendants(dialog).find((n) => n.tag === 'form');
          form?.handlers.submit?.({preventDefault: () => {}});
        });
      };
      try {
        freshApp.sidebarStore.groups = [];
        assignShouldFail = true;
        groupsShouldFail = true;
        let releaseFirstRefresh;
        concurrentRefreshGate = new Promise((resolve) => {
          releaseFirstRefresh = resolve;
        });

        const assignPromise = freshApp.handleAssignGroup({session_id: 's2', title: 'Active Session'});
        // Wait until first refresh has been superseded by a concurrent second refresh
        await new Promise((resolve) => setTimeout(resolve, 10));
        const secondRefreshPromise = freshApp.refreshSidebarLists();
        releaseFirstRefresh();
        await Promise.all([assignPromise, secondRefreshPromise]);

        const freshNotice = getEl('notice');
        assert.match(freshNotice.textContent, /数据集分组已创建，但会话归类失败：Assign Err/);
        assert.match(freshNotice.textContent, /会话列表加载失败：Not Found/);

        // When sidebar list later recovers, sidebar failure clears while unresolved assign error stays
        groupsShouldFail = false;
        await freshApp.retrySidebarLoad();
        assert.match(freshNotice.textContent, /数据集分组已创建，但会话归类失败：Assign Err/);
        assert.doesNotMatch(freshNotice.textContent, /会话列表加载失败/);

        // 5. Session navigation stays clickable during a sidebar write and opens the latest requested session after it completes.
        let releaseSlowPin;
        slowPinGate = new Promise((resolve) => {
          releaseSlowPin = resolve;
        });
        fetchLog.length = 0;
        const pinPromise = freshApp.handleTogglePin({session_id: 's3', title: 'Other Session', pinned: false});
        await new Promise((resolve) => setTimeout(resolve, 10));
        assert.equal(freshApp.sidebarMutationBusy, true);
        assert.equal(freshApp.busy, false, 'sidebar writes do not lock the chat workspace');
        const firstQueuedSelection = await freshApp.selectSession('s2');
        assert.equal(firstQueuedSelection, false);
        const queuedSelection = await freshApp.selectSession('s3');
        assert.equal(queuedSelection, false, 'the click is queued rather than starting a concurrent request');
        assert.equal(freshApp.pendingSessionSelection.id, 's3', 'the latest requested session wins');
        assert.equal(fetchLog.includes('GET /api/conversations/s2'), false);
        assert.equal(fetchLog.includes('GET /api/conversations/s3'), false, 'the conversation request waits for the write to finish');
        releaseSlowPin();
        await pinPromise;
        for (let attempt = 0; attempt < 20 && freshApp.active?.session_id !== 's3'; attempt++) {
          await new Promise((resolve) => setTimeout(resolve, 5));
        }
        assert.equal(freshApp.busy, false);
        assert.equal(fetchLog.includes('GET /api/conversations/s3'), true, 'queued navigation runs after the write');
        assert.equal(freshApp.active.session_id, 's3');
        assert.equal(freshApp.active.pinned, true);

        // 6. Switching sessions closes stale topbar menu, disables #chat-title-btn while busy, and ignores stale menu clicks for previous session
        await freshApp.selectSession('s2');
        assert.equal(freshApp.active.session_id, 's2');
        const titleBtn = getEl('chat-title-btn');
        assert.equal(titleBtn.disabled, false);

        let openedMenu = null;
        const captureAppend = mockDocument.body.append.bind(mockDocument.body);
        mockDocument.body.append = (node) => {
          if (node.id === 'topbar-session-menu') openedMenu = node;
          return captureAppend(node);
        };
        try {
          freshApp.openSessionActionsMenu(titleBtn);
        } finally {
          mockDocument.body.append = prevBodyAppend;
        }
        assert.ok(openedMenu, 'topbar session menu should open for s2');
        const stalePinBtn = descendants(openedMenu).find((n) => n.tag === 'button' && n.textContent.includes('置顶'));
        assert.ok(stalePinBtn, 'stale menu should contain pin button');

        fetchLog.length = 0;
        const switchToS3 = freshApp.selectSession('s3');
        assert.equal(freshApp.busy, true);
        assert.equal(titleBtn.disabled, true);
        assert.equal(freshApp._topbarMenuEl, null, 'switching session must close previous topbar menu');
        freshApp.openSessionActionsMenu(titleBtn);
        assert.equal(freshApp._topbarMenuEl, null, 'cannot open topbar menu while session switch is busy');
        await switchToS3;
        assert.equal(freshApp.active.session_id, 's3');

        stalePinBtn.handlers.click();
        assert.equal(fetchLog.some((entry) => entry.startsWith('PATCH /api/conversations/s2')), false, 'stale menu click must never PATCH previous session');

        // 7. serverSyncNeeded allows re-fetching active session while preserving draft
        freshApp.serverSyncNeeded = true;
        getEl('question').value = 'keep draft during resync';
        fetchLog.length = 0;
        await freshApp.selectSession('s3');
        assert.equal(fetchLog.includes('GET /api/conversations/s3'), true, 'serverSyncNeeded must re-fetch active session');
        assert.equal(freshApp.serverSyncNeeded, false);
        assert.equal(getEl('question').value, 'keep draft during resync');

        // 8. ?session=s3 and ?new=1 deep links + missing ?session=missing fallback
        elements.clear();
        const urlApp = new WorkspaceApp();
        globalThis.location = {search: '?session=s3', pathname: '/', hash: '#analysis'};
        await urlApp.initialize();
        assert.equal(urlApp.active?.session_id, 's3');

        elements.clear();
        const missingApp = new WorkspaceApp();
        globalThis.location = {search: '?session=missing', pathname: '/', hash: '#analysis'};
        await missingApp.initialize();
        assert.equal(missingApp.active, null);
        assert.match(getEl('notice').textContent, /指定会话不存在/);

        elements.clear();
        const newApp = new WorkspaceApp();
        globalThis.location = {search: '?new=1', pathname: '/', hash: '#analysis'};
        await newApp.initialize();
        assert.equal(newApp.active, null);
      } finally {
        mockDocument.body.append = prevBodyAppend;
      }
    });
  } finally {
    mockDocument.getElementById = prevGetById;
    globalThis.window = prevWindow;
    globalThis.fetch = prevFetch;
    globalThis.location = prevLocation;
    globalThis.history = prevHistory;
    globalThis.getComputedStyle = prevGetComputedStyle;
    if (prevCSS === undefined) delete globalThis.CSS;
    else globalThis.CSS = prevCSS;
    hook.deregister();
  }
});

test('SidebarView supports read-only secondary mode and idempotent destroy()', async () => {
  const Module = require('node:module');
  const fs = require('node:fs');
  const path = require('node:path');
  const {pathToFileURL} = require('node:url');
  const staticRoot = path.resolve(__dirname, '../src/datalens/static/js');
  const aliasMap = {
    '@core/api': path.join(staticRoot, 'core/api.js'),
    '@core/sidebar-store': path.join(staticRoot, 'core/sidebar-store.js'),
    '@components/icons': path.join(staticRoot, 'components/icons.js'),
    '@components/sidebar': path.join(staticRoot, 'components/sidebar.js'),
  };
  const hook = Module.registerHooks({
    resolve(specifier, context, nextResolve) {
      const [base, query] = specifier.split('?');
      if (aliasMap[base]) {
        const href = pathToFileURL(aliasMap[base]).href + (query ? `?${query}` : '');
        return {url: href, shortCircuit: true};
      }
      return nextResolve(specifier, context);
    },
    load(url, context, nextLoad) {
      if (url.startsWith('file://') && url.endsWith('.js')) {
        return {format: 'module', source: fs.readFileSync(new URL(url), 'utf8'), shortCircuit: true};
      }
      return nextLoad(url, context);
    },
  });
  const docListeners = [];
  const viewportListeners = [];
  const prevWindow = globalThis.window;
  globalThis.window = {
    addEventListener(type, fn) { viewportListeners.push({type, fn}); },
    removeEventListener(type, fn) {
      const idx = viewportListeners.findIndex((item) => item.type === type && item.fn === fn);
      if (idx !== -1) viewportListeners.splice(idx, 1);
    },
  };
  const prevDocAdd = mockDocument.addEventListener;
  const prevDocRemove = mockDocument.removeEventListener;
  mockDocument.addEventListener = (type, fn) => { docListeners.push({type, fn}); };
  mockDocument.removeEventListener = (type, fn) => {
    const idx = docListeners.findIndex((item) => item.type === type && item.fn === fn);
    if (idx !== -1) docListeners.splice(idx, 1);
  };
  try {
    await withDOMAsync(async () => {
      const {SidebarStore} = await import(`@core/sidebar-store?test=${Date.now()}`);
      const {SidebarView} = await import(`@components/sidebar?test=${Date.now()}`);
      const store = new SidebarStore();
      store.groups = [{id: 'g1', name: '分组一'}];
      store.sessions = [{session_id: 's1', title: '测试会话', group_id: 'g1', pinned: true, turn_count: 1}];
      store.listReady = true;
      const root = new Element('aside');
      const view = new SidebarView(root, {
        store,
        activePage: 'sources',
        allowSessionMutations: false,
      });
      view.renderSessions();
      assert.equal(descendants(root).some((n) => n.id === 'create-group-btn'), false);
      assert.equal(byClass(root, 'session-row-more').length, 0);
      assert.equal(byClass(root, 'folder-row-more').length, 0);
      const currentLinks = descendants(root).filter((n) => n.attributes['aria-current'] === 'page');
      assert.equal(currentLinks.length, 1);
      assert.equal(currentLinks[0].href, '/sources');
      assert.equal(docListeners.length, 3, 'pointer, keyboard and capture-phase scroll listeners are registered');
      assert.equal(viewportListeners.length, 1, 'viewport resize listener is registered');
      view.setState({busy: true});
      const sessionLinks = descendants(root).filter((node) => node.className.includes('session-link'));
      assert.ok(sessionLinks.length > 0);
      assert.equal(sessionLinks.every((node) => !node.disabled), true, 'session navigation stays clickable while lists refresh');
      view.setState({busy: false});
      view.destroy();
      view.destroy();
      assert.equal(docListeners.length, 0);
      assert.equal(viewportListeners.length, 0);
      assert.equal(root.children.length, 0);
      view.setState({busy: true});
      view.renderSessions();
      assert.equal(root.children.length, 0);
    });
  } finally {
    mockDocument.addEventListener = prevDocAdd;
    mockDocument.removeEventListener = prevDocRemove;
    globalThis.window = prevWindow;
    hook.deregister();
  }
});

test('evaluation-controller keeps AI suggest clickable while generation runs and ignores stale responses', async () => {
  const path = require('node:path');
  const {pathToFileURL} = require('node:url');
  const {createEvaluationController} = await import(
    pathToFileURL(path.resolve(__dirname, '../src/datalens/static/js/core/evaluation-controller.js')).href
  );
  const byId = new Map();
  const makeFakeEl = (tag, id) => {
    const node = new Element(tag);
    node.id = id;
    node.tBodies = [new Element('tbody')];
    node.options = node.children;
    return node;
  };
  const ensure = (id) => {
    if (!byId.has(id)) {
      const tag = id.includes('table') || id === 'eval-comparison' ? 'table' : 'div';
      const node = makeFakeEl(tag, id);
      byId.set(id, node);
    }
    return byId.get(id);
  };
  const doc = {
    createElement: (t) => makeFakeEl(t, null),
    getElementById: ensure,
    querySelectorAll: () => [],
    addEventListener: () => {},
    removeEventListener: () => {},
  };
  const flush = () => new Promise((r) => setTimeout(r, 0));
  let resolveSuggest;
  let resolveSecondSuggest;
  let resolveThirdSuggest;
  let suggestCalls = 0;
  let rejectPreview;
  let previewCalls = 0;
  const firstSuggestPending = new Promise((r) => { resolveSuggest = r; });
  const secondSuggestPending = new Promise((r) => { resolveSecondSuggest = r; });
  const thirdSuggestPending = new Promise((r) => { resolveThirdSuggest = r; });
  const previewPending = new Promise((_, rej) => { rejectPreview = rej; });
  const ok = (payload) => ({ok: true, status: 200, json: async () => payload});
  const fetchFn = async (url) => {
    if (url.endsWith('/cases/suggest-sql')) {
      suggestCalls += 1;
      if (suggestCalls === 1) {
        await firstSuggestPending;
        return ok({sql: 'SELECT 1'});
      }
      if (suggestCalls === 2) {
        await secondSuggestPending;
        return ok({sql: 'SELECT 2'});
      }
      await thirdSuggestPending;
      return ok({sql: 'SELECT 3'});
    }
    if (url.endsWith('/cases/preview')) {
      previewCalls += 1;
      await previewPending;
    }
    if (url === '/api/model-catalog') return ok({providers: [], active: null});
    if (url === '/api/sources') return ok([{id: 's1', name: 'S1', archived: false}]);
    if (url === '/api/evaluation/datasets') return ok({items: [{id: 'ds1', source_id: 's1', name: 'D1'}]});
    if (url === '/api/evaluation/datasets/ds1') {
      return ok({dataset: {id: 'ds1', source_id: 's1', name: 'D1', cases: [], source_available: true, reference_protocol: 2, reference_uncapped_checks: true}});
    }
    if (url.startsWith('/api/evaluation/history')) return ok({items: []});
    if (url === '/api/evaluation/cases') return ok({safety_cases: [], safety_count: 22});
    if (url === '/api/evaluation/run') return ok({run: null});
    return ok({});
  };
  let decision;
  let confirmationCalls = 0;
  const ctrl = createEvaluationController({
    document: doc,
    window: {},
    fetch: fetchFn,
    showConfirmDialog: (opts) => new Promise((resolve) => {
      confirmationCalls += 1;
      decision = {opts, resolve};
      opts.signal.addEventListener('abort', () => resolve(false), {once: true});
    }),
    setInterval: () => 1,
    clearInterval: () => {},
  });
  await ctrl.ready;

  const suggest = ensure('eval-case-suggest');
  ensure('eval-case-dialog').open = true;
  ensure('eval-case-format').value = 'table';
  ensure('eval-case-question').value = 'original question';
  const cancelled = suggest.handlers.click();
  assert.equal(decision.opts.focusCancel, true);
  assert.equal(decision.opts.trigger, suggest);
  await suggest.handlers.click();
  assert.equal(confirmationCalls, 1, 'multiple clicks share a single confirmation');
  decision.resolve(false);
  await cancelled;
  assert.equal(suggestCalls, 0, 'cancelling does not start a request');
  const firstFlight = suggest.handlers.click();
  decision.resolve(true);
  await flush();
  assert.equal(suggestCalls, 1);
  assert.equal(suggest.disabled, false);
  assert.equal(suggest.getAttribute('aria-busy'), 'true');
  await ensure('eval-case-preview').handlers.click();
  assert.equal(previewCalls, 0, 'preview cannot race a pending SQL generation');
  assert.equal(suggest.disabled, false);

  // Editing the question invalidates the pending response but does not lock the action.
  ensure('eval-case-question').value = 'edited question';
  await ensure('eval-case-question').handlers.input();
  assert.equal(suggest.disabled, false);
  assert.equal(suggest.getAttribute('aria-busy'), 'true');

  // A second click during generation stays clickable and reports the in-flight operation.
  await suggest.handlers.click();
  assert.equal(suggestCalls, 1);
  assert.equal(suggest.disabled, false);

  resolveSuggest();
  await firstFlight;
  await flush();
  assert.equal(ensure('eval-case-sql').value, '');
  assert.equal(suggest.disabled, false);
  assert.equal(suggest.getAttribute('aria-busy'), null);

  const secondFlight = suggest.handlers.click();
  decision.resolve(true);
  await flush();
  assert.equal(suggestCalls, 2);
  assert.equal(suggest.disabled, false);
  resolveSecondSuggest();
  await secondFlight;
  await flush();
  assert.equal(ensure('eval-case-sql').value, 'SELECT 2');
  assert.equal(suggest.disabled, false);
  assert.equal(suggest.getAttribute('aria-busy'), null);

  // A stale preview failure must not overwrite a newer AI-generated SQL result.
  ensure('eval-case-sql').value = 'SELECT old_preview';
  const previewFlight = ensure('eval-case-preview').handlers.click();
  await flush();
  assert.equal(previewCalls, 1);
  const confirmsBeforePreview = confirmationCalls;
  await suggest.handlers.click();
  assert.equal(confirmationCalls, confirmsBeforePreview, 'pending preview cannot open a competing confirmation');
  assert.equal(suggestCalls, 2);
  ensure('eval-case-question').value = 'third question';
  await ensure('eval-case-question').handlers.input();
  const thirdFlight = suggest.handlers.click();
  decision.resolve(true);
  await flush();
  assert.equal(suggestCalls, 3);
  rejectPreview(new Error('stale preview timeout'));
  await previewFlight;
  await flush();
  assert.equal(suggest.disabled, false);
  assert.equal(suggest.getAttribute('aria-busy'), 'true');
  resolveThirdSuggest();
  await thirdFlight;
  await flush();
  assert.equal(ensure('eval-case-sql').value, 'SELECT 3');
  assert.equal(suggest.disabled, false);
  assert.equal(suggest.getAttribute('aria-busy'), null);
  assert.equal(ensure('eval-case-preview').disabled, false);
  const abandoned = suggest.handlers.click();
  assert.equal(decision.opts.signal.aborted, false);
  ctrl.destroy();
  assert.equal(decision.opts.signal.aborted, true);
  await abandoned;
  assert.equal(suggestCalls, 3, 'leaving the route while confirming does not start a request');
});

test('model context displays only numeric estimates and notable budget changes per call', async () => {
  const {resolve} = require('node:path');
  const {pathToFileURL} = require('node:url');
  const {registerHooks} = require('node:module');
  const hook = registerHooks({
    resolve(specifier, context, nextResolve) {
      const alias = specifier.match(/^@(components|core)\/(.+)$/);
      return nextResolve(alias
        ? pathToFileURL(resolve(__dirname, '../src/datalens/static/js', alias[1], alias[2] + '.js')).href
        : specifier, context);
    },
  });
  try {
    const {InspectorPanel} = await import('../src/datalens/static/js/components/inspector-panel.js');
    withDOM(() => {
      const context = {question_chars: 6, system_chars: 20, history_turns: 2, history_sample_turns: 0,
        tools: [], schema_results: 0, sql_results: 0, sql_rows: 0};
      const budget = {estimated: true, input_tokens_before: 990, input_tokens_after: 550, input_budget: 800,
        mode: 'compacted', compacted_turns: 2, dropped_turns: 0, summary: 'never expose this'};
      const target = new Element('div');
      InspectorPanel.prototype._renderModelContext({runStats: {steps: [
        {type: 'model_start', context: {...context, budget}},
        {type: 'model_end'},
        {type: 'model_start', context: {...context, budget: {...budget, mode: 'degraded',
          input_tokens_after: 850, compacted_turns: 0, dropped_turns: 1}}},
        {type: 'model_end'},
        {type: 'model_start', context: {...context, budget: {...budget, mode: 'unchanged',
          input_tokens_before: 550, compacted_turns: 0}}},
        {type: 'model_end'},
        {type: 'model_start', context},
        {type: 'model_end'},
      ]}}, target);
      const [compacted, degraded, unchanged, legacy] = byClass(target, 'model-context-call').map(card => card.textContent);
      assert.match(compacted, /估算输入：990 → 550 Token/);
      assert.match(compacted, /输入上限：800 Token，余量 250 Token/);
      assert.match(compacted, /压缩历史：2 轮/);
      assert.doesNotMatch(compacted, /降级|省略历史|never expose this/);
      assert.match(degraded, /超出 50 Token/);
      assert.match(degraded, /省略历史：1 轮/);
      assert.match(degraded, /已降级/);
      assert.doesNotMatch(degraded, /压缩历史/);
      assert.match(unchanged, /估算输入：550 Token/);
      assert.doesNotMatch(unchanged, /→|压缩历史|省略历史|降级/);
      assert.match(legacy, /供应商未返回 Token/);
      assert.doesNotMatch(legacy, /估算输入|输入上限|压缩历史|省略历史|降级/);
    });
  } finally {
    hook.deregister();
  }
});

test('turn plan renders validated lifecycle stages without assuming success', async () => {
  const {resolve} = require('node:path');
  const {pathToFileURL} = require('node:url');
  const {registerHooks} = require('node:module');
  const hook = registerHooks({
    resolve(specifier, context, nextResolve) {
      const alias = specifier.match(/^@(components|core)\/(.+)$/);
      return nextResolve(alias
        ? pathToFileURL(resolve(__dirname, '../src/datalens/static/js', alias[1], alias[2] + '.js')).href
        : specifier, context);
    },
  });
  try {
    const {createPendingTurn, renderCompletedTurn} = await import('../src/datalens/static/js/components/turn-view.js');
    withDOM(() => {
      const steps = [
        {id: 'scope', title: '明确销售额口径', status: 'completed'},
        {id: 'evidence', title: '<img onerror=alert(1)>查证据', status: 'running', query_indices: [1]},
        {id: 'summary', title: '总结结果', status: 'pending'},
      ];
      const turn = {id: 1, question: 'Why did sales drop?', answer: 'Not yet.'};
      const pending = createPendingTurn(turn.question);
      assert.equal(byClass(pending.group, 'analysis-plan').length, 0);
      assert.equal(pending.setPlan({status: 'running', steps}), true);
      const plan = byClass(pending.group, 'analysis-plan')[0];
      assert.deepEqual(byClass(plan, 'analysis-plan-step').map(step => step.dataset.status),
        ['completed', 'running', 'pending']);
      assert.equal(plan.textContent.includes('<img onerror=alert(1)>查证据'), true);
      assert.equal(descendants(plan).some(node => node.tag === 'img'), false);
      assert.equal(pending.setPlan({status: 'running', steps: [{id: 'fake'}]}), false);
      assert.equal(byClass(pending.group, 'analysis-plan')[0], plan);

      const resumed = renderCompletedTurn({...turn, run_stats: {
        analysis_plan: {status: 'running', steps}, partial_analysis: {status: 'incomplete'},
      }});
      assert.deepEqual(byClass(resumed, 'analysis-plan-step').map(step => step.dataset.status),
        ['completed', 'paused', 'pending']);
      assert.equal(byClass(renderCompletedTurn(turn), 'analysis-plan').length, 0);
    });
  } finally {
    hook.deregister();
  }
});
