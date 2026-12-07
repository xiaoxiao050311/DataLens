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
    this.className = '';
    this.hidden = false;
    this.open = false;
    this._text = '';
    this.classList = {add: name => { this.className += ' ' + name; }};
  }
  append(...children) { this.children.push(...children); }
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
  vm.runInContext(code.slice(code.indexOf('function addInlineText('),code.indexOf('async function refreshHistory(')),scope);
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

test('history charts are created only after opening and released when closed', () => withDOM(() => {
  const context = frontendContext();
  const list = new Element('div');
  const empty = new Element('p');
  context.byId = id => id === 'history-list' ? list : empty;
  const q = query(['city','revenue'],[['A',1],['B',2]]);
  context.renderHistory([{id:1,created_at:'2026-12-07 09:00:00',question:'城市统计',answer:'分析',query_results:[q],sql:[q.sql]}]);
  assert.equal(byClass(list,'query-chart-card').length,0);
  const toggle = descendants(list).find(x => x.tag === 'button' && x.textContent === '查看');
  toggle.handlers.click();
  assert.equal(byClass(list,'query-chart-card').length,1);
  assert.equal(byClass(list,'raw-result-details')[0].open,false);
  toggle.handlers.click();
  assert.equal(byClass(list,'query-chart-card').length,0);
}));


test('switching and restoring saved sessions renders only selected turns, without a model call', async () => {
  const scope = frontendContext();
  const elements = new Map();
  scope.byId = id => {
    if (!elements.has(id)) elements.set(id, new Element('div'));
    return elements.get(id);
  };
  scope.window.SalesCharts = null;
  const storage = new Map();
  scope.localStorage = {setItem:(k,v)=>storage.set(k,v), removeItem:k=>storage.delete(k)};
  const fixtures = [
    {session_id:'a',title:'城市',turn_count:2,turns:[
      {question:'哪个城市销售额最高？',answer:'广州',query_results:[],sql:[]},
      {question:'这个城市的订单量呢？',answer:'263 单',query_results:[],sql:[]}
    ]},
    {session_id:'b',title:'商品',turn_count:1,turns:[
      {question:'哪个商品销量最高？',answer:'商品甲',query_results:[],sql:[]}
    ]}
  ];
  const calls = [];
  scope.request = async path => {
    calls.push(path);
    if (path === '/api/conversations') return fixtures;
    return fixtures.find(x => path.endsWith('/' + x.session_id));
  };
  const code = fs.readFileSync(path.join(__dirname,'../src/sql_agent/static/app.js'),'utf8');
  vm.runInContext(code.slice(code.indexOf('let activeSession = null;'),code.indexOf("byId('session-select').addEventListener")),scope);
  await scope.refreshSessions();
  await scope.loadConversation('a');
  assert.equal(scope.byId('answer-text').textContent,'263 单');
  assert.match(scope.byId('answer-question').textContent,/第 2 轮/);
  assert.match(scope.byId('session-turns').textContent,/哪个城市销售额最高/);
  assert.equal(storage.get('sales-studio-active-session'),'a');
  const prior = byClass(scope.byId('session-turns'),'session-turn')[0];
  prior.open = true;
  prior.handlers.toggle();
  assert.match(prior.textContent,/广州/);
  await scope.loadConversation('b');
  assert.equal(scope.byId('answer-text').textContent,'商品甲');
  assert.equal(scope.byId('session-turns').hidden,true);
  await scope.loadConversation('');
  assert.equal(scope.byId('answer').hidden,true);
  assert.equal(scope.byId('answer-text').textContent,'');
  assert.equal(storage.has('sales-studio-active-session'),false);
  assert.deepEqual(calls,['/api/conversations','/api/conversations/a','/api/conversations/b']);
});
