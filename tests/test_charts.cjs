const {test} = require('node:test');
const assert = require('node:assert/strict');
const {
  buildChartSpecs, valueDomain, dateCoordinate, formatValue,
  niceScale, axisScaleUnit, selectXTicks, exportSVG, palette
} = require('../src/sql_agent/static/charts.js');

function result(columns, rows, options = {}) {
  return {status: 'success', columns, rows, truncated: false, ...options};
}

test('chronological monthly metrics retain SQL values and use separate line scales', () => {
  const rows = [['2025-03', 168, 76465], ['2025-01', 143, 68400], ['2025-02', 165, 82601]];
  const query = result(['month', 'order_count', 'revenue_cny'], rows);
  const before = JSON.stringify(query);
  const {charts} = buildChartSpecs([query]);
  assert.equal(charts.length, 2);
  assert.deepEqual(charts.map(spec => [spec.kind, spec.metric]), [['line', 'order_count'], ['line', 'revenue_cny']]);
  assert.deepEqual(charts[0].points.map(p => [p.label, p.value]), [['2025-01', 143], ['2025-02', 165], ['2025-03', 168]]);
  assert.deepEqual(charts[1].points.map(p => p.value), [68400, 82601, 76465]);
  assert.equal(JSON.stringify(query), before, 'never mutate original result rows');
});

test('time geometry uses actual intervals and preserves null gaps', () => {
  const {charts} = buildChartSpecs([result(['month', 'revenue_cny'],
    [['2025-01', 10], ['2025-02', null], ['2025-04', 30]])]);
  assert.equal(charts[0].kind, 'line');
  assert.deepEqual(charts[0].points.map(p => p.value), [10, null, 30]);
  const x = charts[0].points.map(p => p.x);
  assert.equal(x[2] - x[1], 2 * (x[1] - x[0]));
  assert.equal(dateCoordinate('2025-02-30'), null);
  assert.equal(dateCoordinate('2025-13'), null);
  assert.notEqual(dateCoordinate('2024-02-29'), null);
});

test('numeric year or month dimensions are time values, not metrics', () => {
  const {charts} = buildChartSpecs([result(['year', 'revenue'], [[2025, 8], [2024, 9]])]);
  assert.equal(charts[0].kind, 'line');
  assert.deepEqual(charts[0].points.map(p => p.label), ['2024', '2025']);
});

test('category comparisons sort numeric values and preserve negatives and zero', () => {
  const {charts} = buildChartSpecs([result(['city', 'profit_cny'], [['上海', -10], ['杭州', 0], ['广州', 30]])]);
  assert.equal(charts[0].kind, 'bar');
  assert.deepEqual(charts[0].points.map(p => [p.label, p.value]), [['广州', 30], ['杭州', 0], ['上海', -10]]);
  assert.deepEqual(valueDomain(charts[0].points), [-10, 30]);
  assert.deepEqual(valueDomain([{value: 0}, {value: 0}]), [0, 1]);
});

test('explicit chart requests are mapped to their matching SQL results and count data can become a donut', () => {
  const orders = result(['status','order_count'], [['cancelled',87],['completed',1378],['paid',180],['shipped',155]]);
  const products = result(['category','product_count'], [['家居生活',2],['数码电器',2],['服饰配件',2],['美妆个护',2],['食品饮品',2]]);
  const question = '请分别统计：\n1. 统计 orders 表中不同 status 对应的订单数量，使用柱状图展示。\n2. 统计 products 表中不同 category 对应的商品数量，使用环形图展示。\n要求：图表必须使用真实数据。';
  const {charts} = buildChartSpecs([orders, products], false, question);
  assert.deepEqual(charts.map(chart => [chart.queryIndex, chart.kind]), [[0,'bar'],[1,'donut']]);
  assert.equal(charts[1].valueMode, 'count');
  assert.deepEqual(charts[1].points.map(point => [point.label, point.value, point.percent]),
    [['家居生活',2,20],['数码电器',2,20],['服饰配件',2,20],['美妆个护',2,20],['食品饮品',2,20]]);
  assert.equal(charts[1].points.reduce((sum, point) => sum + point.value, 0), 10);
});

test('only a complete explicitly named share metric becomes a donut', () => {
  const {charts} = buildChartSpecs([result(['category', 'share_pct', 'revenue_cny'],
    [['A', 60, 600], ['B', 40, 400]])]);
  assert.deepEqual(charts.map(c => c.kind), ['donut', 'bar']);
  assert.deepEqual(charts[0].points.map(p => [p.value, p.percent]), [[60, 60], [40, 40]]);
  const fraction = buildChartSpecs([result(['category', 'share'], [['A', .6], ['B', .4]])]).charts[0];
  assert.equal(fraction.kind, 'donut');
  assert.deepEqual(fraction.points.map(p => p.percent), [60, 40]);
  for (const rows of [[['A', 60], ['B', 20]], [['A', 1.1], ['B', -.1]], [['A', 100], ['B', 0]]]) {
    assert.equal(buildChartSpecs([result(['category', 'share'], rows)]).charts[0].kind, 'bar');
  }
  assert.equal(buildChartSpecs([result(['category', 'revenue'], [['A', 60], ['B', 40]])]).charts[0].kind, 'bar');
  assert.equal(buildChartSpecs([result(['category', 'share_pct'], [['A', .6], ['B', .4]])]).charts[0].kind, 'bar');
});

test('never chart truncated, errored, empty, scalar, duplicate or ambiguous results', () => {
  const cases = [
    result(['city','revenue'], [['A', 1], ['B', 2]], {truncated:true}),
    result(['city','revenue'], [['A', 1], ['B', 2]], {status:'error'}),
    result(['city','revenue'], []),
    result(['total'], [[7]]),
    result(['city','revenue'], [['A', 1], ['A', 2]]),
    result(['city','name','revenue'], [['A','a',1], ['B','b',2]]),
    result(['city','revenue'], [['A',1], ['B','2']]),
    result(['city','id'], [['A',1], ['B',2]]),
    result(['customer_id','revenue'], [[1,4], [2,5]]),
    result(['city','revenue'], [['A',1], ['B']]),
    result(['city','revenue'], [['A',1], ['B',Infinity]]),
    result(['city','revenue'], Array.from({length:25}, (_, i) => ['C'+i,i])),
    result(['city','revenue'], [['A',1], ['B',2]], {columns:['city','city']}),
    result(['city','revenue'], [['A',1], ['B',null]]),
  ];
  for (const q of cases) assert.equal(buildChartSpecs([q]).charts.length, 0, JSON.stringify(q));
});

test('chart and metric count are bounded and failed queries keep original index', () => {
  const dataset = result(['city','m1','m2','m3','m4'], [['A',1,2,3,4], ['B',2,4,6,8]]);
  const {charts, limited} = buildChartSpecs([{status:'error'},dataset,dataset,dataset]);
  assert.equal(charts.length, 6);
  assert.deepEqual(charts.map(c => c.queryIndex), [1,1,1,2,2,2]);
  assert.equal(limited, true);
});

test('formatValue does not turn missing values into zero or tiny values into zero', () => {
  assert.equal(formatValue(null), '无数据');
  assert.equal(formatValue(0), '0');
  assert.notEqual(formatValue(.00000001), '0');
  assert.equal(formatValue(794173), '794,173');
});

test('niceScale and axisScaleUnit produce clean ticks and unified axis units', () => {
  const s1 = niceScale(0, 73, 4);
  assert.deepEqual(s1.ticks, [0, 20, 40, 60, 80]);
  const s2 = niceScale(0, 12500, 4);
  assert.equal(s2.low, 0);
  assert.ok(s2.ticks.every(v => Number.isInteger(v)));
  assert.deepEqual(axisScaleUnit(s2.ticks), {divisor: 1e4, suffix: '万'});
  const s3 = niceScale(-12, 28, 4);
  assert.ok(s3.ticks.includes(0));
  assert.ok(s3.low <= -12 && s3.high >= 28);
});

test('small decimal and ultra-tiny finite time series render distinct ticks without NaN or Infinity', () => {
  const smallSpec = buildChartSpecs([result(['month', 'rate'], [['2025-01', 0.002], ['2025-02', 0.006]])]).charts[0];
  const smallSvg = exportSVG(smallSpec);
  assert.match(smallSvg, />0\.002</);
  assert.match(smallSvg, />0\.004</);
  assert.match(smallSvg, />0\.006</);
  assert.doesNotMatch(smallSvg, /NaN|Infinity/);

  const tinySpec = buildChartSpecs([result(['month', 'eps'], [['2025-01', 1e-13], ['2025-02', 5e-13]])]).charts[0];
  const tinySvg = exportSVG(tinySpec);
  assert.doesNotMatch(tinySvg, /NaN|Infinity/);
  assert.match(tinySvg, /e-13/);

  const hugeSpec = buildChartSpecs([result(['month', 'huge'], [['2025-01', 1e307], ['2025-02', 1.7e308]])]).charts[0];
  const hugeSvg = exportSVG(hugeSpec);
  assert.doesNotMatch(hugeSvg, /NaN|Infinity/);
  assert.match(hugeSvg, /<path d=" M /);

  const crossZeroHuge = buildChartSpecs([result(['month', 'span'], [['2025-01', -1.7e308], ['2025-02', 1.7e308]])]).charts;
  assert.equal(crossZeroHuge.length, 1);
  const crossZeroSvg = exportSVG(crossZeroHuge[0]);
  assert.doesNotMatch(crossZeroSvg, /NaN|Infinity/);
  assert.match(crossZeroSvg, /<path d=" M /);
  const crossZeroScale = niceScale(-1.7e308, 1.7e308, 4);
  assert.deepEqual(crossZeroScale.ticks, [-1.7e308, -8.5e307, 0, 8.5e307, 1.7e308]);

  const hugePositiveScale = niceScale(0, 1.7e308, 4);
  assert.deepEqual(hugePositiveScale.ticks, [0, 4.25e307, 8.5e307, 1.275e308, 1.7e308]);

  const hugeBar = buildChartSpecs([result(['city', 'span'], [['A', -1.7e308], ['B', 1.7e308]])]).charts;
  assert.equal(hugeBar.length, 1);
  assert.equal(hugeBar[0].kind, 'bar');
  const hugeBarSvg = exportSVG(hugeBar[0]);
  assert.doesNotMatch(hugeBarSvg, /NaN|Infinity/);
  assert.match(hugeBarSvg, /<rect x="547\.5" y="92" width="237\.5" height="19" fill="#0066cc"/);
  assert.match(hugeBarSvg, /<rect x="310" y="124" width="237\.5" height="19" fill="#71717a"/);

  const subnormalLine = buildChartSpecs([result(['month', 'sub'], [['2025-01', 5e-324], ['2025-02', 1e-323]])]).charts;
  assert.equal(subnormalLine.length, 1);
  assert.equal(subnormalLine[0].kind, 'line');
  const subnormalLineSvg = exportSVG(subnormalLine[0]);
  assert.doesNotMatch(subnormalLineSvg, /NaN|Infinity/);
  const subnormalScale = niceScale(0, 1e-323, 4);
  assert.ok(subnormalScale.ticks.length >= 2 && subnormalScale.ticks[0] === 0 && subnormalScale.ticks[subnormalScale.ticks.length - 1] === 1e-323);
  const subCircleYs = [...subnormalLineSvg.matchAll(/<circle cx="[^"]+" cy="([^"]+)"/g)].map(m => Number(m[1]));
  assert.equal(subCircleYs.length, 2);
  assert.ok(subCircleYs[0] > subCircleYs[1], JSON.stringify(subCircleYs));

  const subnormalBar = buildChartSpecs([result(['city', 'sub'], [['A', 5e-324], ['B', 1e-323]])]).charts;
  assert.equal(subnormalBar.length, 1);
  assert.equal(subnormalBar[0].kind, 'bar');
  const subnormalBarSvg = exportSVG(subnormalBar[0]);
  assert.doesNotMatch(subnormalBarSvg, /NaN|Infinity/);
  assert.match(subnormalBarSvg, /<rect x="310" y="92" width="475" height="19" fill="#0066cc"/);
  assert.match(subnormalBarSvg, /<rect x="310" y="124" width="237\.5" height="19" fill="#0066cc"/);

  const symScale = niceScale(-9e307, 8.5e307, 4);
  assert.equal(symScale.ticks[0], -1e308);
  assert.equal(symScale.ticks[symScale.ticks.length - 1], 1e308);
  for (let i = 1; i < symScale.ticks.length; i++) {
    assert.ok(symScale.ticks[i] > symScale.ticks[i - 1]);
  }
});

test('selectXTicks thins dense time points dynamically for narrow viewports', () => {
  const points = Array.from({length: 12}, (_, i) => ({
    label: `2025-${String(i + 1).padStart(2, '0')}`,
    value: i * 10,
    x: i,
  }));
  const xNarrow = v => 52 + (v / 11) * (340 - 52 - 20);
  const ticks = selectXTicks(points, xNarrow, 64);
  assert.equal(ticks[0].index, 0);
  assert.equal(ticks[ticks.length - 1].index, 11);
  assert.ok(ticks.length <= 5, `expected <= 5 ticks on 340px chart, got ${ticks.length}`);
  for (let i = 1; i < ticks.length; i++) {
    assert.ok(xNarrow(ticks[i].point.x) - xNarrow(ticks[i - 1].point.x) >= 40);
  }
});

test('downloaded SVG has no active content and uses DataLens 2.0 branding and palette', () => {
  assert.equal(palette[0], '#0066cc');
  const {charts} = buildChartSpecs([
    result(['month','revenue_cny'],[['2025-01',10],['2025-02',null],['2025-04',30]]),
    result(['city','revenue_cny'],[['<script>alert(1)</script>',-5],['北京',10],['无记录',null]]),
    result(['city','share'],[['广州',0.4],['深圳',0.6]])
  ]);
  assert.deepEqual(charts.map(c=>c.kind), ['line','bar','donut']);
  const [line,bar,donut] = charts.map(c=>exportSVG(c));
  assert.match(line, /<path d=" M [^"]+ M [^"]+"/);
  assert.match(line, /2025-04 · 销售额（元）：30/);
  assert.match(line, /空值处断开折线/);
  assert.match(bar, /&lt;script&gt;alert\(1\)&lt;\/script&gt;/);
  assert.match(bar, /-5/);
  assert.match(bar, /无数据/);
  assert.match(donut, /广州：40%/);
  assert.match(donut, /深圳：60%/);
  for (const text of [line,bar,donut]) {
    assert.match(text, /^<svg xmlns="http:\/\/www\.w3\.org\/2000\/svg"/);
    assert.match(text, /DataLens/);
    assert.doesNotMatch(text, /Sales Studio/);
    assert.doesNotMatch(text, /<script|<foreignObject|<image|\b(?:href|onload)=|NaN|Infinity/);
  }
  const genericSvg = exportSVG(charts[0], true);
  assert.match(genericSvg, /<title>revenue_cny<\/title>/);
  assert.doesNotMatch(genericSvg, /销售额/);

  const ctrlChart = buildChartSpecs([
    result(['city', 'revenue_cny'], [['AB', 10], ['A\u0001B', 20]])
  ]).charts[0];
  const ctrlSvg = exportSVG(ctrlChart);
  assert.doesNotMatch(ctrlSvg, /[\u0000-\u0008\u000b\u000c\u000e-\u001f]/);
  assert.match(ctrlSvg, /<title>AB<\/title>/);
  assert.match(ctrlSvg, /<title>A\uFFFDB<\/title>/);
});
