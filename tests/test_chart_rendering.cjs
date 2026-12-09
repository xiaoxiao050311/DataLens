const {test} = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');
const charts = require('../src/sql_agent/static/charts.js');

// No dependency on a downloaded browser or DOM package. Simulate the DOM
// surface used by the chart component; geometry/data functions remain real.
class Element {
  constructor(tag) {
    this.tag = tag;
    this.children = [];
    this.attributes = {};
    this.style = {};
    this.handlers = {};
    this.value = ''; this.scrollHeight = 100; this.scrollTop = 0; this.disabled = false;
    this.className = '';
    this.hidden = false;
    this.open = false;
    this._text = '';
    this.classList = {add: name => { this.className += ' ' + name; }, toggle:()=>{}};
  }
  append(...children) { this.children.push(...children); }
  prepend(...children) { this.children.unshift(...children); }
  focus() {}
  replaceChildren(...children) { this.children = children; this._text = ''; }
  set textContent(text) { this._text = String(text); this.children = []; }
  get textContent() { return this._text + this.children.map(x => typeof x === 'string' ? x : x.textContent).join(''); }
  setAttribute(key, value) {
    this.attributes[key] = String(value);
    if (key === 'class') this.className = String(value);
  }
  addEventListener(name, fn) { this.handlers[name] = fn; }
}
const document = {
  createElement: name => new Element(name),
  createElementNS: (_, name) => new Element(name),
  createTextNode: text => String(text)
};
function descendants(element) {
  return [element, ...element.children.flatMap(x => typeof x === 'string' ? [] : descendants(x))];
}
function byClass(element, className) {
  return descendants(element).filter(x => x.className.split(/\s+/).includes(className));
}
function query(columns, rows, extras={}) {
  return {sql:'SELECT fixture',status:'success',columns,rows,truncated:false,duration_ms:1.5,error:null,...extras};
}
function withDOM(fn) {
  const previous = global.document;
  global.document = document;
  try { return fn(); } finally { global.document = previous; }
}
function frontendContext() {
  const code = fs.readFileSync(path.join(__dirname,'../src/sql_agent/static/app.js'),'utf8');
  const scope = {document, window:{SalesCharts:charts}, console, navigator:{clipboard:{writeText:async()=>{}}}, setTimeout:()=>{}};
  vm.createContext(scope);
  vm.runInContext(code.slice(code.indexOf('function addInlineText('),code.indexOf('// The conversation controller')),scope);
  return scope;
}

test('native SVG line skips null points, exposes exact values and keyboard readout', () => withDOM(() => {
  const target = new Element('div');
  const count = charts.renderCharts(target,[query(['month','revenue_cny'],[
    ['2025-01',68400],['2025-02',null],['2025-03',76465]
  ])]);
  assert.equal(count,1);
  assert.equal(byClass(target,'chart-point').length,2);
  const path = byClass(target,'chart-line')[0];
  assert.equal((path.attributes.d.match(/M /g) || []).length,2,'NULL separates segments');
  byClass(target,'chart-point')[0].handlers.focus();
  assert.match(byClass(target,'chart-readout')[0].textContent,/2025-01.*68,400/);
  assert.match(target.textContent,/无数据.*不按 0 处理/);
}));

test('chart grid exposes count-aware layouts and keeps generic field labels neutral', () => withDOM(() => {
  const target = new Element('div');
  const makeQuery = (metricCount, offset = 0) => query(
    ['group_key', ...Array.from({length:metricCount}, (_,i) => 'metric_' + (offset+i+1))],
    [['north', ...Array.from({length:metricCount}, (_,i) => i+1)],
     ['south', ...Array.from({length:metricCount}, (_,i) => (i+1)*2)]]
  );
  const cases = [
    {count:1, queries:[makeQuery(1)]},
    {count:2, queries:[makeQuery(2)]},
    {count:3, queries:[makeQuery(3)]},
    {count:4, queries:[makeQuery(2),makeQuery(2,2)]},
    {count:5, queries:[makeQuery(3),makeQuery(2,3)]},
    {count:6, queries:[makeQuery(3),makeQuery(3,3)]}
  ];
  for (const item of cases) {
    assert.equal(charts.renderCharts(target,item.queries,true),item.count);
    const grid = byClass(target,'query-chart-grid')[0];
    assert.ok(grid.className.split(/\s+/).includes('charts-count-' + item.count),grid.className);
    assert.equal(byClass(target,'query-chart-card').length,item.count);
  }
  charts.renderCharts(target,[makeQuery(1)],true);
  assert.equal(byClass(target,'chart-source')[0].textContent,
    '查询 1 · 分组字段：group_key · 2 个类别');
  assert.match(byClass(target,'query-chart-title')[0].textContent,/metric_1/);
  assert.doesNotMatch(target.textContent,/销售额|商品类别|订单量|城市/);
}));

test('generic charts preserve schema names and confirmed units in the UI and SVG export', () => withDOM(() => {
  const target = new Element('div');
  const fixture = query(['dteday','cnt'],[
    ['2011-01-01',100],['2011-01-02',200]
  ]);
  charts.renderCharts(target,[fixture],true,null,{cnt:'rentals'});
  const title = byClass(target,'query-chart-title')[0].textContent;
  assert.match(title,/cnt（rentals）/);
  assert.match(byClass(target,'chart-source')[0].textContent,/时间字段：dteday/);
  assert.doesNotMatch(target.textContent,/销售额|商品类别|城市/);
  const readout = byClass(target,'chart-readout')[0];
  assert.equal(readout.textContent,'选择数据点查看数值');
  byClass(target,'chart-point')[0].handlers.focus();
  assert.match(readout.textContent,/cnt（rentals）/);
  assert.match(readout.textContent,/rentals/);
  const spec = charts.buildChartSpecs([fixture],true).charts[0];
  const svg = charts.exportSVG(spec,true,{cnt:'rentals'});
  assert.match(svg,/cnt（rentals）/);
  assert.match(svg,/SQL Analyst Agent/);
  assert.doesNotMatch(svg,/Sales Studio/);
}));
 
test('category and composition charts render direct labels and never leak prior data', () => withDOM(() => {
  const target = new Element('div');
  charts.renderCharts(target,[query(['city','profit_cny'],[['A',-10],['B',30]])]);
  assert.equal(byClass(target,'result-bar-row').length,2);
  assert.match(byClass(target,'result-bar-row')[0].textContent,/B30/);
  const negative = byClass(target,'negative')[0];
  assert.equal(negative.style.width,'25%');
  assert.equal(negative.style.left,'0%');
  charts.renderCharts(target,[query(['category','share_pct'],[['电子',60],['日用',40]])]);
  assert.equal(byClass(target,'result-bar-row').length,0);
  assert.equal(byClass(target,'donut-chart').length,1);
  assert.match(byClass(target,'donut-legend')[0].textContent,/电子60%.*日用40%/);
  assert.match(byClass(target,'donut-total')[0].textContent,/100%/);
}));

test('failed and legacy results do not create charts; truncated and scalar use table fallback', () => withDOM(() => {
  const target = new Element('div');
  assert.equal(charts.renderCharts(target,[query(['city','revenue'],[['A',1],['B',2]],{truncated:true})]),0);
  assert.match(target.textContent,/不适合自动生成图表/);
  assert.equal(charts.renderCharts(target,[query(['total'],[[1713]])]),0);
  assert.equal(byClass(target,'query-chart-card').length,0);
  assert.equal(charts.renderCharts(target,[{status:'error'}]),0);
  assert.equal(target.hidden,true);
  assert.equal(charts.renderCharts(target,undefined),0);
  assert.equal(target.hidden,true);
}));

test('answer and raw table disclosures retain original data and open on fallback', () => withDOM(() => {
  const context = frontendContext();
  const answer = new Element('div');
  const raw = new Element('div');
  const sql = new Element('div');
  const q = query(['city','revenue'],[['广州',124281],['深圳',116495]]);
  context.renderAnswer(answer,'分析结果\n| 城市 | 销售额 |\n|---|---|\n| 广州 | 124281 |',true);
  assert.equal(byClass(answer,'ai-table-details')[0].open,false);
  assert.match(answer.textContent,/124281/);
  context.renderQueryResults(raw,[q],true);
  assert.equal(byClass(raw,'raw-result-details')[0].open,false);
  assert.match(raw.textContent,/广州124281/);
  context.renderQueryResults(raw,[q],false);
  assert.equal(byClass(raw,'raw-result-details')[0].open,true);
  context.renderSql(sql,[q],[]);
  assert.equal(byClass(sql,'sql-details')[0].open,false);
  assert.match(sql.textContent,/查询成功.*返回 2 行/);
}));


test('unified chat renders complete ordered turns, evidence, and session selection', async () => {
  const scope = frontendContext();
  const elements = new Map();
  scope.byId = id => {
    if (!elements.has(id)) elements.set(id, new Element('div'));
    return elements.get(id);
  };
  scope.window.SalesCharts = null;
  scope.window.location = {hash:'#analysis'};
  scope.showPage = () => {};
  scope.showNotice = text => { throw Error(text); };
  scope.requestAnimationFrame = fn => fn();
  scope.document = {...document,querySelectorAll:()=>[]};
  const storage = new Map();
  scope.localStorage = {setItem:(k,v)=>storage.set(k,v), removeItem:k=>storage.delete(k)};
  const fixtures = [
    {session_id:'a',title:'城市',turn_count:2,next_before_id:null,turns:[
      {id:1,question:'哪个城市销售额最高？',answer:'广州',query_results:[query(['city','revenue'],[['广州',124281]])],sql:['SELECT city']},
      {id:2,question:'这个城市的订单量呢？',answer:'263 单',query_results:[],sql:[]}
    ]},
    {session_id:'b',title:'商品',turn_count:1,next_before_id:null,turns:[
      {id:3,question:'哪个商品销量最高？',answer:'商品甲',query_results:[],sql:[]}
    ]}
  ];
  const calls = [];
  scope.request = async path => {
    calls.push(path);
    if (path === '/api/conversations') return fixtures;
    return fixtures.find(x => path.endsWith('/' + x.session_id));
  };
  const code = fs.readFileSync(path.join(__dirname,'../src/sql_agent/static/chat.js'),'utf8');
  vm.runInContext(code.slice(0,code.indexOf('function bindChat()')),scope);
  await scope.getSessions();
  await scope.selectSession('a');
  const transcript = scope.byId('messages');
  assert.equal(byClass(transcript,'chat-turn').length,2);
  assert.match(transcript.textContent,/哪个城市销售额最高.*广州.*这个城市的订单量呢.*263 单/);
  assert.equal(byClass(transcript,'raw-result-details').length,1);
  assert.equal(byClass(transcript,'sql-details').length,1);
  assert.equal(storage.get('sales-studio-active-session'),'a');
  assert.equal(byClass(scope.byId('session-list'),'selected').length,1);
  scope.byId('session-search').value = '商品';
  scope.renderSidebar();
  assert.equal(byClass(scope.byId('session-list'),'session-link').length,1);
  scope.byId('session-search').value = '';
  await scope.selectSession('b');
  assert.match(transcript.textContent,/商品甲/);
  assert.doesNotMatch(transcript.textContent,/广州/);
  await scope.selectSession(null);
  assert.equal(transcript.textContent,'');
  assert.equal(scope.byId('chat-empty').hidden,false);
  assert.equal(storage.has('sales-studio-active-session'),false);
  assert.deepEqual(calls,['/api/conversations','/api/conversations/a','/api/conversations/b']);
});

test('model Markdown renders headings, lists and code as safe DOM without raw ##', () => {
  const scope = frontendContext();
  const target = new Element('div');
  scope.renderAnswer(target, '## 月度分析\n\n### 趋势\n1. **高峰**\n\n2. `amount`\n\n```sql\nSELECT 1\n```\n<img src=x onerror=alert(1)>\n| 城市 | 金额 |\n|---|---|\n| 广州 | 100 |', true);
  assert.deepEqual(target.children.slice(0,4).map(n=>n.tag), ['h2','h3','ol','pre']);
  assert.equal(descendants(target).filter(n=>n.tag==='li').length,2);
  assert.equal(descendants(target).filter(n=>n.tag==='img').length,0);
  assert.match(target.textContent,/<img src=x/);
  assert.doesNotMatch(target.textContent,/##|\*\*高峰/);
  assert.equal(byClass(target,'ai-table-details').length,1);
});

test('explicit chart preferences flow from the user question into the multi-chart renderer', () => withDOM(() => {
  const scope = frontendContext();
  const target = new Element('div');
  const orders = query(['status','order_count'], [['cancelled',87],['completed',1378],['paid',180],['shipped',155]]);
  const products = query(['category','product_count'], [['家居生活',2],['数码电器',2],['服饰配件',2],['美妆个护',2],['食品饮品',2]]);
  const question = '请分别统计：\n1. 统计 orders 表中不同 status 对应的订单数量，使用柱状图展示。\n2. 统计 products 表中不同 category 对应的商品数量，使用环形图展示。\n要求：图表必须使用真实数据。';
  assert.equal(scope.renderDataCharts(target,[orders,products],false,null,{},question),2);
  assert.equal(byClass(target,'result-bar-row').length,4);
  assert.equal(byClass(target,'donut-chart').length,1);
  assert.match(byClass(target,'query-chart-title')[1].textContent,/商品分类数量/);
  assert.match(byClass(target,'donut-legend')[0].textContent,/家居生活2.*20%/);
  assert.match(byClass(target,'donut-total')[0].textContent,/10/);
}));

test('raw model SVG is removed from the answer while surrounding analysis remains readable', () => {
  const scope = frontendContext();
  const target = new Element('div');
  scope.renderAnswer(target, '环形图：\n<svg xmlns="http://www.w3.org/2000/svg"><path d="M0 0"/></svg>\n商品分类共 10 件。', false);
  assert.doesNotMatch(target.textContent, /<svg|<path|<\/svg>/);
  assert.match(target.textContent, /商品分类共 10 件/);
});

test('execution disclosure precedes the answer, starts collapsed, and restores real evidence', () => {
  const scope = frontendContext();
  const code = fs.readFileSync(path.join(__dirname,'../src/sql_agent/static/chat.js'),'utf8');
  scope.window.SalesCharts = null;
  vm.runInContext(code.slice(0,code.indexOf('function bindChat()')),scope);
  const record = {
    id:1,question:'统计订单',answer:'## 结论\n真实结果',sql:['SELECT 1'],
    query_results:[query(['value'],[[1]],{sql:'SELECT 1'})],
    run_stats:{duration_ms:22080,model_calls:2,tool_calls:1,usage:null,steps:[
      {type:'model_start'},{type:'model_end',has_tools:true,tools_requested:['run_sql'],public_note:'先查询实际数据。'},
      {type:'tool_start',tool:'run_sql'},{type:'tool_end',tool:'run_sql',status:'success'},
      {type:'model_end',has_tools:false}]}
  };
  const turn=scope.renderTurn(record);
  const body=byClass(turn,'assistant-body')[0];
  const trace=byClass(turn,'execution-trace')[0];
  assert.equal(trace.open,false);
  assert.equal(trace.children[0].textContent,'分析用时 22.08 秒');
  assert.ok(body.children.indexOf(trace) < body.children.indexOf(byClass(turn,'answer-content')[0]));
  assert.match(trace.textContent,/模型请求执行 SQL 查询/);
  assert.match(trace.textContent,/模型公开说明先查询实际数据/);
  assert.match(trace.textContent,/SELECT 1/);
  assert.match(trace.textContent,/返回 1 行/);
  assert.match(trace.textContent,/供应商未完整返回统计/);
  const pending=scope.pendingTurn('实时测试');
  assert.equal(pending.details.open,false);
  assert.match(pending.details.children[0].textContent,/分析中.*00:00/);
});

test('V1.7 evidence warning distinguishes failed, partial and complete SQL results', () => {
  const scope = frontendContext();
  const warning = new Element('div');
  const error = {sql:'DELETE FROM sales',status:'error',error_code:'POLICY_DENIED',retryable:false,
    error:'Denied',columns:[],rows:[],truncated:false,duration_ms:1};
  scope.renderEvidenceWarning(warning,[error]);
  assert.equal(warning.hidden,false);
  assert.match(warning.textContent,/没有成功的数据库查询/);
  const sql = new Element('div');
  scope.renderSql(sql,[error],[]);
  assert.match(sql.textContent,/安全策略拦截.*不可自动重试/);
  const partial=query(['value'],[[1]],{truncated:true,truncation_reason:'byte_limit'});
  scope.renderEvidenceWarning(warning,[partial]);
  assert.match(warning.textContent,/部分数据/);
  const raw=new Element('div');
  scope.renderQueryResults(raw,[partial]);
  assert.match(raw.textContent,/结果体积达到限制/);
  assert.doesNotMatch(raw.textContent,/超过 100 行/);
  scope.renderEvidenceWarning(warning,[query(['value'],[[1]])]);
  assert.equal(warning.hidden,true);
  scope.renderEvidenceWarning(warning,[query(['value'],[[1]]),error]);
  assert.match(warning.textContent,/最后一次查询未成功/);
});

test('each AI table exports only its own rendered cells, including formatted text', () => withDOM(() => {
  const context = frontendContext(), target = new Element('div'), calls = [];
  const input = '| 月份 | **客单价** | 环比变化 |\n|---|---|---|\n| 2025-02 | ¥500.61 | +20.8% |\n\n| 分类 | 数量 |\n|---|---|\n| 日用 | 10 |';
  context.renderAnswer(target,input,true,(index,rows)=>calls.push({index,rows}));
  const buttons=byClass(target,'ai-table-download');
  assert.equal(buttons.length,2);
  buttons[1].handlers.click();
  buttons[0].handlers.click();
  assert.deepEqual(JSON.parse(JSON.stringify(calls)),[
    {index:1,rows:[['分类','数量'],['日用','10']]},
    {index:0,rows:[['月份','客单价','环比变化'],['2025-02','¥500.61','+20.8%']]}
  ]);
  assert.equal(byClass(target,'ai-table-details')[0].open,false);
  context.renderAnswer(target,input,false,(index,rows)=>{});
  assert.equal(byClass(target,'ai-table-download').length,2);
  assert.equal(byClass(target,'ai-table-details').length,0);
}));

test('Notion theme palette and copy feedback preserve mock DOM compatibility', async () => {
  const spec = charts.buildChartSpecs([query(['month','revenue_cny'],[['2025-01',10],['2025-02',20]])]).charts[0];
  const lineSvg = charts.exportSVG(spec);
  assert.match(lineSvg, /stroke="#0075de"/);
  const donutSpec = charts.buildChartSpecs([query(['category','share_pct'],[['电子',60],['日用',40]])]).charts[0];
  const donutSvg = charts.exportSVG(donutSpec);
  assert.match(donutSvg, /stroke="#0075de"/);
  assert.match(donutSvg, /stroke="#2a9d99"/);

  const scope = frontendContext();
  const code = fs.readFileSync(path.join(__dirname,'../src/sql_agent/static/chat.js'),'utf8');
  scope.window.SalesCharts = null;
  vm.runInContext(code.slice(0,code.indexOf('function bindChat()')),scope);
  const turn = scope.renderTurn({id:9,question:'测试复制',answer:'真实答案',query_results:[],sql:[]});
  const copyBtn = byClass(turn,'turn-action').find(btn => btn.textContent.includes('复制回答'));
  assert.ok(copyBtn);
  await copyBtn.handlers.click();
  assert.equal(copyBtn.textContent, '已复制');

  const chatScroll = new Element('div');
  chatScroll.clientHeight = 400;
  chatScroll.scrollHeight = 1000;
  chatScroll.scrollTop = 580; // within 48px threshold
  scope.byId = id => (id === 'chat-scroll' ? chatScroll : new Element('div'));
  assert.equal(scope.isNearBottom(chatScroll), true);
  scope.scrollBottom(false);
  assert.equal(chatScroll.scrollTop, 1000);

  chatScroll.scrollTop = 200; // user scrolled up
  assert.equal(scope.isNearBottom(chatScroll), false);
  scope.scrollBottom(false);
  assert.equal(chatScroll.scrollTop, 200);

  // Verify applySession('if-near-bottom') samples scroll position AFTER async loadSourceUnits()
  scope.request = async () => ({columns:[], rows:[], tables:[]});
  const asyncChatScroll = new Element('div');
  asyncChatScroll.clientHeight = 400;
  asyncChatScroll.scrollHeight = 1000;
  asyncChatScroll.scrollTop = 580; // initially near bottom
  scope.byId = id => {
    if (id === 'chat-scroll') return asyncChatScroll;
    return new Element('div');
  };
  scope.document = {...document, querySelectorAll: () => []};
  scope.localStorage = {setItem:()=>{}, removeItem:()=>{}};
  scope.loadSourceUnits = async () => {
    // User scrolls up while awaiting source units
    asyncChatScroll.scrollTop = 120;
  };
  await scope.applySession({session_id:'s1',source_id:'src1',turn_count:1,turns:[{id:1,question:'q',answer:'a',query_results:[],sql:[]}]}, 'if-near-bottom');
  assert.equal(asyncChatScroll.scrollTop, 120);
});
