const byId = (id) => document.getElementById(id);
const formatNumber = (value) => new Intl.NumberFormat('zh-CN').format(value);
const formatMoney = (cents) => '¥ ' + (cents / 100).toLocaleString('zh-CN', {minimumFractionDigits: 2, maximumFractionDigits: 2});

function showPage() {
  const overview = ['#overview', '#metrics-title', '#overview-filters', '#chart', '#categories'].includes(window.location.hash);
  const settings = window.location.hash === '#settings';
  byId('overview').hidden = !overview;
  byId('analysis').hidden = overview;
  const overviewLink = byId('overview-link');
  const analysisLink = byId('analysis-link');
  overviewLink.classList.toggle('active', overview);
  analysisLink.classList.toggle('active', !overview);
  if (overview) overviewLink.setAttribute('aria-current', 'page');
  else overviewLink.removeAttribute('aria-current');
  if (!overview) analysisLink.setAttribute('aria-current', 'page');
  else analysisLink.removeAttribute('aria-current');
  byId('overview-context').hidden = !overview;
  byId('chat-context-panel').hidden = overview;
  byId('new-session').hidden = overview;
  byId('context-title').textContent = overview ? '总览' : '会话';
  document.title = overview ? '销售数据总览 · Sales Studio' : settings ? '模型设置 · Sales Studio' : 'SQL 分析 · Sales Studio';
}
window.addEventListener('hashchange', () => { const wasOverview = !byId('overview').hidden; console.log('APP_HASHCHANGE',location.href,wasOverview); showPage(); if (!wasOverview && !byId('overview').hidden) loadDashboard(); });
showPage();
console.log('APP_INIT', location.href, location.hash, byId('overview').hidden);

async function request(path, options) {
  const response = await fetch(path, options);
  if (!response.ok) {
    let message = '服务暂时不可用，请稍后重试。';
    try { message = (await response.json()).detail || message; } catch (_) { /* retain message */ }
    throw new Error(typeof message === 'string' ? message : '请求无效，请检查输入。');
  }
  return response.json();
}

function showNotice(text) {
  const notice = byId('notice');
  notice.textContent = text;
  notice.hidden = false;
}

let dashboardData = null;
let dashboardDimension = 'time';
let dashboardAbort = null;
let dashboardPage = 1;
let dashboardRows = [];
let dashboardUrlInitialized = false;
let dashboardUrlFilters = null;
const dashboardPageSize = 10;
const dashboardFormatDate = value => value || '';
const dashboardDate = value => new Date(value + 'T00:00:00Z');
const dashboardISO = value => value.toISOString().slice(0,10);

function validDashboardDate(value) {
  if (!/^\d{4}-\d{2}-\d{2}$/.test(value || '')) return false;
  const parsed = new Date(value + 'T00:00:00Z');
  return Number.isFinite(parsed.getTime()) && parsed.toISOString().slice(0,10) === value;
}

function restoreDashboardUrlState() {
  if (dashboardUrlInitialized) return;
  dashboardUrlInitialized = true;
  const params = new URLSearchParams(window.location.search);
  const keys = ['start_date','end_date','city','category','compare','dimension','grain','range'];
  if (!keys.some(key => params.has(key))) return;

  const start = params.get('start_date'), end = params.get('end_date');
  if (validDashboardDate(start) && validDashboardDate(end) && start <= end) {
    byId('overview-start-date').value = start;
    byId('overview-end-date').value = end;
  }
  const compare = params.get('compare');
  if (['none','previous','year'].includes(compare)) byId('overview-compare').value = compare;
  const dimension = params.get('dimension');
  if (['time','city','product','customer'].includes(dimension)) dashboardDimension = dimension;
  const grain = params.get('grain');
  if (['day','week','month'].includes(grain)) byId('overview-time-grain').value = grain;
  const range = params.get('range');
  if (['all','last7','last30','month','quarter','year','custom'].includes(range)) {
    byId('overview-range').value = range;
  } else if (params.has('start_date') || params.has('end_date')) {
    byId('overview-range').value = 'custom';
  }
  dashboardUrlFilters = {
    city: params.get('city') || '',
    category: params.get('category') || ''
  };
}

function persistDashboardUrl(startDate, endDate, city, category, compare) {
  const params = new URLSearchParams({
    start_date: startDate,
    end_date: endDate,
    compare,
    dimension: dashboardDimension,
    grain: byId('overview-time-grain').value,
    range: byId('overview-range').value
  });
  if (city) params.set('city', city);
  if (category) params.set('category', category);
  const nextUrl = window.location.pathname + '?' + params.toString() + window.location.hash;
  window.history.replaceState(window.history.state, '', nextUrl);
}

function setDashboardOptions(select, values, selected, placeholder) {
  const current = selected ?? select.value;
  select.replaceChildren();
  const all = document.createElement('option');
  all.value = '';
  all.textContent = placeholder;
  select.append(all);
  for (const value of values) {
    const option = document.createElement('option');
    option.value = value;
    option.textContent = value;
    select.append(option);
  }
  select.value = values.includes(current) ? current : '';
}

function comparisonNote(metric, fallback) {
  const comparison = dashboardData?.comparison;
  if (!comparison) return fallback;
  const rate = comparison[metric];
  if (rate === null || rate === undefined) return comparison.label + '暂无可比数据';
  const value = Math.abs(rate * 100).toFixed(1) + '%';
  return comparison.label + ' ' + (rate > 0 ? '↑ ' : rate < 0 ? '↓ ' : '') + value;
}

function renderDashboard(data) {
  dashboardData = data;
  byId('revenue').textContent = formatMoney(data.revenue_cents);
  byId('orders').textContent = formatNumber(data.orders);
  byId('units').textContent = formatNumber(data.units);
  byId('average').textContent = formatMoney(data.average_order_cents);
  byId('revenue-note').textContent = comparisonNote('revenue_change_rate','筛选周期内销售收入');
  byId('orders-note').textContent = comparisonNote('orders_change_rate','按订单编号去重');
  byId('units-note').textContent = '有效订单商品数量';
  byId('average-note').textContent = data.orders ? '销售收入 / 有效订单' : '当前筛选范围内暂无订单';

  const filters = data.filters || {};
  byId('overview-start-date').value = filters.start_date || '2025-01-01';
  byId('overview-end-date').value = filters.end_date || '2025-12-31';
  const restoredFilters = dashboardUrlFilters;
  setDashboardOptions(byId('overview-city'), filters.cities || [], restoredFilters?.city ?? filters.city ?? '', '全部城市');
  setDashboardOptions(byId('overview-category'), filters.categories || [], restoredFilters?.category ?? filters.category ?? '', '全部类目');
  dashboardUrlFilters = null;
  byId('overview-compare').value = filters.compare || 'none';
  const period = byId('overview-period');
  if (period) period.textContent = '统计周期：' + dashboardFormatDate(filters.start_date) + ' — ' + dashboardFormatDate(filters.end_date);

  const applied = [];
  if (filters.city) applied.push(filters.city);
  if (filters.category) applied.push(filters.category);
  if (filters.compare && filters.compare !== 'none') applied.push(data.comparison?.label || '对比');
  byId('overview-filter-status').textContent = applied.length
    ? '已应用筛选 · ' + applied.join(' / ')
    : '全部城市与类目 · 已排除取消订单';
  byId('overview-filter-status').classList.remove('error');
  updateDashboardExport();
  renderDashboardDimension();
}

function renderRankingList(target, rows, key, total) {
  target.replaceChildren();
  if (!rows.length) {
    const empty = document.createElement('p');
    empty.className = 'dashboard-empty';
    empty.textContent = '当前筛选条件下暂无数据。';
    target.append(empty);
    return;
  }
  const maximum = Math.max(1, ...rows.map(row => row.revenue_cents));
  for (const row of rows.slice(0,10)) {
    const percent = total ? row.revenue_cents / total * 100 : 0;
    const item = document.createElement('div');
    item.className = 'category-row';
    const top = document.createElement('div');
    top.className = 'category-top';
    const name = document.createElement('span');
    name.className = 'category-name';
    name.textContent = row[key];
    const value = document.createElement('span');
    value.className = 'category-num';
    value.textContent = formatMoney(row.revenue_cents) + ' · ' + percent.toFixed(1) + '%';
    const track = document.createElement('div');
    track.className = 'category-track';
    const fill = document.createElement('div');
    fill.className = 'category-fill';
    fill.style.width = Math.max(0, Math.min(100, row.revenue_cents / maximum * 100)) + '%';
    track.append(fill);
    top.append(name, value);
    item.append(top, track);
    target.append(item);
  }
}

function dimensionRows() {
  if (!dashboardData) return [];
  if (dashboardDimension === 'time') {
    const grain = byId('overview-time-grain').value;
    const key = {day:'daily',week:'weekly',month:'monthly'}[grain];
    return (dashboardData[key] || []).map(row => ({
      name:row.period, orders:row.orders, units:row.units, revenue_cents:row.revenue_cents,
      label:row.period, extra:''
    }));
  }
  if (dashboardDimension === 'city') return (dashboardData.cities || []).map(row => ({
    name:row.city, orders:row.orders, units:row.units, revenue_cents:row.revenue_cents,
    label:row.city, extra:''
  }));
  if (dashboardDimension === 'product') return (dashboardData.products || []).map(row => ({
    name:row.product, orders:row.orders, units:row.units, revenue_cents:row.revenue_cents,
    label:row.product, extra:row.category
  }));
  return (dashboardData.customers || []).map(row => ({
    name:row.customer, orders:row.orders, units:row.units, revenue_cents:row.revenue_cents,
    label:row.customer, extra:row.city
  }));
}

function renderDashboardBlock(target, render, fallback) {
  try {
    render();
    target.removeAttribute('data-render-error');
  } catch (error) {
    console.error('Dashboard component render failed:', fallback, error);
    target.replaceChildren();
    if (target.tagName === 'TBODY') {
      const tr = document.createElement('tr');
      const td = document.createElement('td');
      td.colSpan = Math.max(1, target.closest('table')?.querySelectorAll('thead th').length || 1);
      td.className = 'dashboard-empty-cell dashboard-error-cell';
      td.textContent = fallback;
      tr.append(td);
      target.append(tr);
    } else {
      const message = document.createElement('p');
      message.className = 'dashboard-empty dashboard-error';
      message.textContent = fallback;
      target.append(message);
    }
    target.dataset.renderError = 'true';
  }
}

function renderDashboardDimension() {
  if (!dashboardData) return;
  const data = dashboardData;
  const chart = byId('chart');
  const title = byId('overview-chart-title');
  const subtitle = byId('overview-chart-subtitle');
  const legend = byId('chart-legend-label');
  const dimensionTabs = document.querySelectorAll('.dimension-tab');
  const grain = byId('overview-time-grain').value;
  const config = {
    time: {
      rows: grain==='day'?data.daily:grain==='week'?data.weekly:data.monthly,
      key:'period', title:grain==='day'?'每日销售收入':grain==='week'?'每周销售收入':'月度销售收入趋势',
      subtitle:grain==='day'?'按日汇总 · 单位：元':grain==='week'?'按周汇总 · 单位：元':'按月汇总 · 单位：元',
      label:value=>grain==='day'?value.slice(8,10)+'日':grain==='week'?'W'+value.slice(-2):value.slice(5,7)+'月', aria:'销售收入时间趋势图'
    },
    city: {rows:data.cities,key:'city',title:'城市销售收入排行',subtitle:'按收货城市汇总 · 单位：元',label:value=>value,aria:'城市销售收入排行图'},
    product: {rows:data.products,key:'product',title:'商品销售收入排行',subtitle:'按商品汇总 · 单位：元',label:value=>value,aria:'商品销售收入排行图'},
    customer: {rows:data.customers,key:'customer',title:'客户销售贡献排行',subtitle:'按客户汇总 · 单位：元',label:value=>value,aria:'客户销售贡献排行图'}
  }[dashboardDimension];
  dimensionTabs.forEach(tab => {
    const active = tab.dataset.dimension === dashboardDimension;
    tab.classList.toggle('active', active);
    tab.setAttribute('aria-selected', String(active));
  });
  byId('overview-time-grain').hidden = dashboardDimension !== 'time';
  title.textContent = config.title;
  subtitle.textContent = config.subtitle;
  legend.textContent = '销售收入';
  renderDashboardBlock(chart, () => {
    chart.setAttribute('aria-label', config.aria);
    chart.replaceChildren();
    const allRows = config.rows || [];
    const rows = dashboardDimension==='time'
      ? (grain==='day'&&allRows.length>31?allRows.slice(-31):allRows)
      : allRows.slice(0,10);
    chart.classList.toggle('dense-chart',dashboardDimension==='time'&&grain!=='month');
    if(dashboardDimension==='time'&&grain==='day'&&allRows.length>31)
      subtitle.textContent='按日汇总 · 最近 31 个有数据日期 · 单位：元';
    const maximum = Math.max(1, ...rows.map(row => row.revenue_cents));
    rows.forEach((row,index) => {
      const item = document.createElement('div');
      item.className = 'bar-wrap';
      const bar = document.createElement('div');
      bar.className = 'bar';
      bar.style.height = Math.max(2, row.revenue_cents / maximum * 100) + '%';
      bar.title = row[config.key] + '：' + formatMoney(row.revenue_cents);
      const label = document.createElement('small');
      const showLabel=dashboardDimension!=='time'||grain==='month'||
        (grain==='day'&&index%3===0)||(grain==='week'&&index%4===0)||index===rows.length-1;
      label.textContent = showLabel ? config.label(row[config.key]) : '';
      label.title = row[config.key];
      item.append(bar, label);
      chart.append(item);
    });
    if (!rows.length) {
      const empty = document.createElement('p');
      empty.className = 'dashboard-empty';
      empty.textContent = '当前筛选条件下暂无数据。';
      chart.append(empty);
    }
  }, '趋势图暂时无法展示。');

  let secondary, secondaryKey, secondaryTitle, secondaryLabel;
  if (dashboardDimension === 'city') {
    secondary=data.categories;secondaryKey='category';secondaryTitle='商品类目排行';secondaryLabel='商品类目';
  } else if (dashboardDimension === 'product') {
    secondary=data.categories;secondaryKey='category';secondaryTitle='商品类目排行';secondaryLabel='商品类目';
  } else if (dashboardDimension === 'customer') {
    secondary=data.cities;secondaryKey='city';secondaryTitle='客户所在城市';secondaryLabel='城市';
  } else {
    secondary=data.cities;secondaryKey='city';secondaryTitle='城市销售排行';secondaryLabel='城市';
  }
  byId('secondary-ranking-title').textContent = secondaryTitle;
  byId('secondary-ranking-subtitle').textContent = '按销售收入排序';
  byId('secondary-ranking-label').textContent = secondaryLabel;
  byId('secondary-ranking-unit').textContent = '收入 / 占比';
  renderDashboardBlock(byId('category-list'), () => {
    renderRankingList(byId('category-list'), secondary || [], secondaryKey, data.revenue_cents);
  }, '辅助排行暂时无法展示。');
  renderDashboardBlock(byId('overview-table-body'), renderDashboardTable, '明细表暂时无法展示。');
}

function updateDashboardExport() {
  const params = new URLSearchParams({
    start_date:byId('overview-start-date').value,
    end_date:byId('overview-end-date').value,
    dimension:dashboardDimension,
    grain:byId('overview-time-grain').value,
    compare:byId('overview-compare').value
  });
  const city=byId('overview-city').value, category=byId('overview-category').value;
  if(city)params.set('city',city);
  if(category)params.set('category',category);
  byId('overview-export').href='/api/dashboard/export?'+params.toString();
}

function renderDashboardTable() {
  const table=byId('overview-table');
  const head=table.querySelector('thead tr');
  const body=byId('overview-table-body');
  const columns = dashboardDimension==='product'
    ? [['商品','name'],['商品类目','extra'],['有效订单','orders'],['售出件数','units'],['销售收入','revenue_cents']]
    : dashboardDimension==='customer'
      ? [['客户','name'],['城市','extra'],['有效订单','orders'],['售出件数','units'],['销售收入','revenue_cents']]
      : dashboardDimension==='city'
        ? [['城市','name'],['有效订单','orders'],['售出件数','units'],['销售收入','revenue_cents']]
        : [['时间','name'],['有效订单','orders'],['售出件数','units'],['销售收入','revenue_cents']];
  head.replaceChildren(...columns.map(([label])=>{const th=document.createElement('th');th.textContent=label;return th;}));
  const query=byId('overview-table-search').value.trim().toLowerCase();
  const sort=byId('overview-table-sort').value;
  const rows=dimensionRows().filter(row=>(row.name+' '+row.extra).toLowerCase().includes(query));
  rows.sort((a,b)=>{
    if(sort==='name')return a.name.localeCompare(b.name,'zh-CN');
    return (b[sort]||0)-(a[sort]||0) || a.name.localeCompare(b.name,'zh-CN');
  });
  dashboardRows=rows;
  const pageCount=Math.max(1,Math.ceil(rows.length/dashboardPageSize));
  dashboardPage=Math.min(dashboardPage,pageCount);
  const pageRows=rows.slice((dashboardPage-1)*dashboardPageSize,dashboardPage*dashboardPageSize);
  body.replaceChildren();
  if(!pageRows.length){
    const tr=document.createElement('tr'),td=document.createElement('td');
    td.colSpan=columns.length;td.className='dashboard-empty-cell';td.textContent='当前筛选条件下暂无数据';
    tr.append(td);body.append(tr);
  } else {
    for(const row of pageRows){
      const tr=document.createElement('tr');
      for(const [,key] of columns){
        const td=document.createElement('td');
        td.textContent=key==='revenue_cents'?formatMoney(row[key]):key==='orders'||key==='units'?formatNumber(row[key]):row[key];
        tr.append(td);
      }
      body.append(tr);
    }
  }
  byId('overview-table-count').textContent=rows.length+' 条记录';
  byId('overview-page-label').textContent='第 '+dashboardPage+' / '+pageCount+' 页';
  byId('overview-prev').disabled=dashboardPage<=1;
  byId('overview-next').disabled=dashboardPage>=pageCount;
}

function asyncDateRange(preset) {
  if (!dashboardData) return;
  const filters=dashboardData.filters;
  const max=dashboardDate(filters.max_date || filters.end_date);
  const min=dashboardDate(filters.min_date || filters.start_date);
  let start=new Date(min), end=new Date(max);
  if(preset==='last7'){start=new Date(end);start.setUTCDate(start.getUTCDate()-6);}
  else if(preset==='last30'){start=new Date(end);start.setUTCDate(start.getUTCDate()-29);}
  else if(preset==='month'){start=new Date(Date.UTC(end.getUTCFullYear(),end.getUTCMonth(),1));}
  else if(preset==='quarter'){const month=Math.floor(end.getUTCMonth()/3)*3;start=new Date(Date.UTC(end.getUTCFullYear(),month,1));}
  else if(preset==='year'){start=new Date(Date.UTC(end.getUTCFullYear(),0,1));}
  byId('overview-start-date').value=dashboardISO(start);
  byId('overview-end-date').value=dashboardISO(end);
  loadDashboard();
}

async function loadDashboard() {
  console.log('DASHBOARD_LOAD',location.href,location.hash);
  restoreDashboardUrlState();
  const startDate = byId('overview-start-date').value;
  const endDate = byId('overview-end-date').value;
  const status = byId('overview-filter-status');
  if (!startDate || !endDate || startDate > endDate) {
    status.textContent = '结束日期不能早于开始日期。';
    status.classList.add('error');
    return;
  }
  status.classList.remove('error');
  if (dashboardAbort) dashboardAbort.abort();
  dashboardAbort = new AbortController();
  const params = new URLSearchParams({start_date:startDate,end_date:endDate,compare:byId('overview-compare').value});
  const restored = dashboardUrlFilters;
  const city = restored ? restored.city : byId('overview-city').value;
  const category = restored ? restored.category : byId('overview-category').value;
  if (city) params.set('city',city);
  if (category) params.set('category',category);
  persistDashboardUrl(startDate,endDate,city,category,byId('overview-compare').value);
  status.textContent = '正在更新统计…';
  try {
    const data = await request('/api/dashboard?' + params.toString(), {cache:'no-store',signal:dashboardAbort.signal});
    renderDashboard(data);
  } catch (error) {
    if (error.name === 'AbortError') return;
    status.textContent = '数据加载失败';
    status.classList.add('error');
    showNotice('销售数据加载失败：' + error.message);
  }
}

function bindDashboardControls() {
  byId('overview-range').addEventListener('change',event=>{
    if(event.target.value==='custom')return;
    asyncDateRange(event.target.value);
  });
  for (const id of ['overview-start-date','overview-end-date']) {
    byId(id).addEventListener('change',()=>{byId('overview-range').value='custom';loadDashboard();});
  }
  for (const id of ['overview-city','overview-category','overview-compare']) {
    byId(id).addEventListener('change',()=>{
      dashboardUrlFilters = null;
      loadDashboard();
    });
  }
  byId('overview-reset').addEventListener('click',()=>{
    const filters=dashboardData?.filters;
    byId('overview-range').value='all';
    byId('overview-start-date').value=filters?.min_date||'2025-01-01';
    byId('overview-end-date').value=filters?.max_date||'2025-12-31';
    byId('overview-city').value='';
    byId('overview-category').value='';
    byId('overview-compare').value='none';
    dashboardUrlFilters = null;
    loadDashboard();
  });
  document.querySelectorAll('.dimension-tab').forEach(tab=>tab.addEventListener('click',()=>{
    dashboardDimension=tab.dataset.dimension;
    dashboardPage=1;
    renderDashboardDimension();
    persistDashboardUrl(byId('overview-start-date').value,byId('overview-end-date').value,
      byId('overview-city').value,byId('overview-category').value,byId('overview-compare').value);
    updateDashboardExport();
  }));
  byId('overview-time-grain').addEventListener('change',()=>{
    dashboardPage=1;renderDashboardDimension();
    persistDashboardUrl(byId('overview-start-date').value,byId('overview-end-date').value,
      byId('overview-city').value,byId('overview-category').value,byId('overview-compare').value);
    updateDashboardExport();
  });
  byId('overview-table-search').addEventListener('input',()=>{dashboardPage=1;renderDashboardTable();});
  byId('overview-table-sort').addEventListener('change',()=>{dashboardPage=1;renderDashboardTable();});
  byId('overview-prev').addEventListener('click',()=>{dashboardPage=Math.max(1,dashboardPage-1);renderDashboardTable();});
  byId('overview-next').addEventListener('click',()=>{dashboardPage++;renderDashboardTable();});
  byId('overview-ai').addEventListener('click',()=>{
    const filters=dashboardData?.filters||{};
    const dimension={time:'时间趋势',city:'城市',product:'商品',customer:'客户'}[dashboardDimension];
    const compareText=dashboardData?.comparison?.label?'；对比周期 '+dashboardData.comparison.label:'';
    const prompt='请基于电商演示数据库，对以下销售总览进行深入分析：统计周期 '+(filters.start_date||'2025-01-01')+' 至 '+(filters.end_date||'2025-12-31')+'；城市 '+(filters.city||'全部')+'；商品类目 '+(filters.category||'全部')+'；当前重点维度 '+dimension+compareText+'。请先给出关键结论，再结合 SQL 查询证据解释趋势、异常和可执行建议。不要编造数据库中不存在的指标。';
    const params=new URLSearchParams({source:'demo',prompt});
    console.log('OVERVIEW_AI_NAV',location.href,'/?'+params.toString()+'#analysis');
    window.location.href='/?'+params.toString()+'#analysis';
  });
}
bindDashboardControls();
if (!byId('overview').hidden) loadDashboard();

function addInlineText(element, text) {
  let position = 0;
  // Only construct DOM nodes; model output is never inserted as HTML.
  for (const match of text.matchAll(/`([^`]+)`|\*\*(.+?)\*\*/g)) {
    element.append(document.createTextNode(text.slice(position, match.index)));
    const formatted = document.createElement(match[1] !== undefined ? 'code' : 'strong');
    formatted.textContent = match[1] ?? match[2];
    element.append(formatted);
    position = match.index + match[0].length;
  }
  element.append(document.createTextNode(text.slice(position)));
}

function renderAnswer(target, answer, collapseTables = false, onTableDownload = null) {
  target.replaceChildren();
  const lines = answer.replace(/\r\n/g, '\n').split('\n');
  let tableIndex = 0;
  const listItem = /^\s*(?:(\d+)[.)]|([-+*]))\s+(.+)$/;
  for (let i = 0; i < lines.length; i++) {
    const heading = lines[i].match(/^ {0,3}(#{1,6})\s+(.+?)\s*#*\s*$/);
    if (heading) {
      const title = document.createElement('h' + Math.max(2, heading[1].length));
      addInlineText(title, heading[2]);
      target.append(title);
      continue;
    }
    if (/^ {0,3}```/.test(lines[i])) {
      const pre = document.createElement('pre');
      const code = document.createElement('code');
      const content = [];
      i++;
      while (i < lines.length && !/^ {0,3}```\s*$/.test(lines[i])) content.push(lines[i++]);
      code.textContent = content.join('\n');
      pre.append(code);
      target.append(pre);
      continue;
    }
    if (/^\s*(?:-{3,}|\*{3,}|_{3,})\s*$/.test(lines[i])) {
      target.append(document.createElement('hr'));
      continue;
    }
    const item = lines[i].match(listItem);
    if (item) {
      const ordered = Boolean(item[1]);
      const list = document.createElement(ordered ? 'ol' : 'ul');
      if (ordered) list.setAttribute('start', item[1]);
      while (i < lines.length) {
        const next = lines[i].match(listItem);
        if (!next || Boolean(next[1]) !== ordered) break;
        const li = document.createElement('li');
        addInlineText(li, next[3]);
        list.append(li);
        i++;
        // Preserve blank-separated Markdown lists without creating oversized gaps.
        if (i + 1 < lines.length && !lines[i].trim()) {
          const following = lines[i + 1].match(listItem);
          if (following && Boolean(following[1]) === ordered) i++;
        }
      }
      target.append(list);
      i--;
      continue;
    }
    if (lines[i].trim().startsWith('|') && i + 1 < lines.length && /^\s*\|[\s:|\-]+\|\s*$/.test(lines[i + 1])) {
      const table = document.createElement('table');
      const displayedRows = [];
      const addRow = (line, tag) => {
        const cells = [];
        const row = document.createElement('tr');
        for (const value of line.trim().slice(1, -1).split('|')) {
          const cell = document.createElement(tag);
          addInlineText(cell, value.trim());
          cells.push(cell.textContent);
          row.append(cell);
        }
        table.append(row);
        displayedRows.push(cells);
      };
      addRow(lines[i], 'th');
      i += 2;
      while (i < lines.length && lines[i].trim().startsWith('|')) addRow(lines[i++], 'td');
      i--;
      const wrapper = document.createElement('div');
      wrapper.className = 'answer-table';
      wrapper.append(table);
      const index = tableIndex++;
      let content = wrapper;
      if (collapseTables) {
        const details = document.createElement('details');
        details.className = 'ai-table-details';
        const summary = document.createElement('summary');
        summary.textContent = '查看 AI 整理的表格';
        details.append(summary, wrapper);
        content = details;
      }
      if (onTableDownload) {
        const panel = document.createElement('div');
        panel.className = 'ai-table-export-panel' + (collapseTables ? ' collapsible' : '');
        const button = document.createElement('button');
        button.type = 'button';
        button.className = 'export-small-button ai-table-download';
        button.textContent = '下载 Excel';
        button.setAttribute('aria-label', '下载 AI 整理的表格 '+(index+1)+' Excel');
        button.setAttribute('title', '导出当前 AI 表格（非数据库原始结果）');
        button.addEventListener('click', () => onTableDownload(index, displayedRows));
        panel.append(button, content);
        target.append(panel);
      } else target.append(content);
    } else {
      if (!lines[i].trim()) continue;
      const line = document.createElement('p');
      addInlineText(line, lines[i]);
      target.append(line);
    }
  }
}

const queryErrorLabels = {
  POLICY_DENIED:'安全策略拦截', QUERY_INVALID:'SQL 语句错误', RESOURCE_LIMIT:'资源限制',
  TIMEOUT:'执行超时', DB_UNAVAILABLE:'数据库不可用', DB_BUSY:'数据库繁忙',
  TOOL_UNAVAILABLE:'查询工具不可用', INVALID_TOOL_RESPONSE:'工具响应无效',
  NON_RETRYABLE:'不可重试，已跳过', RETRY_BUDGET:'重试次数已达上限',
  TOOL_BUDGET:'工具调用次数已达上限', UNKNOWN_TOOL:'未知工具', INVALID_ARGUMENTS:'工具参数不正确'
};
function queryErrorLabel(code) {
  return Object.hasOwn(queryErrorLabels,code) ? queryErrorLabels[code] : '查询失败';
}
function truncationLabel(reason) {
  return reason === 'byte_limit' ? '结果体积达到限制' : reason === 'row_limit' ? '返回行数达到限制' : '结果已截断';
}
function renderEvidenceWarning(target, queries) {
  target.replaceChildren();
  target.hidden = true;
  if (!Array.isArray(queries) || !queries.length) return;
  const successes = queries.filter(q => q.status === 'success');
  const latest = queries[queries.length-1];
  const truncated = successes.some(q => q.truncated);
  let message = '';
  if (!successes.length) message = '本轮没有成功的数据库查询结果，请查看实际错误；不能将 AI 文字视为已验证结论。';
  else if (latest.status === 'error') message = '本轮最后一次查询未成功，前面的结果不能证明完整结论，请核对 SQL 与数据库证据。';
  if (truncated) message += (message ? ' ' : '') + '存在截断的查询结果，仅为部分数据，不能将其作为完整汇总。';
  if (!message) return;
  target.textContent = message;
  target.hidden = false;
}
function queryMetadata(query, index) {
  const meta = document.createElement('div');
  meta.className = 'query-meta';
  const label = document.createElement('strong');
  label.textContent = `查询 ${index + 1}`;
  const status = document.createElement('span');
  status.className = `query-status ${query.status === 'success' ? 'success' : 'error'}`;
  status.textContent = query.status === 'success' ? '查询成功' : queryErrorLabel(query.error_code);
  meta.append(label, status);
  const timing = document.createElement('span');
  timing.textContent = typeof query.duration_ms === 'number'
    ? `查询耗时 ${query.duration_ms.toLocaleString('zh-CN', {maximumFractionDigits: 3})} ms`
    : '查询耗时未获取';
  meta.append(timing);
  if (query.status === 'success') {
    const count = document.createElement('span');
    count.textContent = `返回 ${query.rows.length} 行${query.truncated ? '（' + truncationLabel(query.truncation_reason) + '，已截断）' : ''}`;
    meta.append(count);
  }
  return meta;
}

function renderQueryResults(target, queries, collapse = true, onDownload = null) {
  target.replaceChildren();
  const successful = (queries || []).map((query, index) => ({query, index}))
    .filter(({query}) => query.status === 'success');
  target.hidden = !successful.length;
  if (!successful.length) return;
  const details = document.createElement('details');
  details.className = 'raw-result-details';
  details.open = !collapse;
  const summary = document.createElement('summary');
  summary.textContent = `查看数据库原始结果（${successful.length} 条查询）`;
  const note = document.createElement('p');
  note.className = 'result-note';
  note.textContent = '以下数据直接来自数据库查询，不是 AI 生成的表格；每条查询最多返回 100 行，并受结果体积限制。';
  details.append(summary, note);
  for (const {query, index} of successful) {
    const section = document.createElement('section');
    section.className = 'query-result';
    const metadata = queryMetadata(query, index);
    if (onDownload) {
      const button = document.createElement('button');
      button.type = 'button';
      button.className = 'export-small-button query-export-action';
      button.textContent = query.truncated ? '下载部分 CSV' : '下载 CSV';
      button.addEventListener('click', () => onDownload(index, query));
      metadata.append(button);
    }
    section.append(metadata);
    const table = document.createElement('table');
    const head = document.createElement('thead');
    const header = document.createElement('tr');
    for (const column of query.columns) {
      const cell = document.createElement('th');
      cell.scope = 'col';
      cell.textContent = column;
      header.append(cell);
    }
    head.append(header);
    const body = document.createElement('tbody');
    for (const values of query.rows) {
      const row = document.createElement('tr');
      for (const value of values) {
        const cell = document.createElement('td');
        cell.textContent = value === null ? 'NULL' : String(value);
        row.append(cell);
      }
      body.append(row);
    }
    if (!query.rows.length) {
      const row = document.createElement('tr');
      const cell = document.createElement('td');
      cell.colSpan = Math.max(1, query.columns.length);
      cell.textContent = '查询成功，未返回数据。';
      row.append(cell);
      body.append(row);
    }
    table.append(head, body);
    const wrapper = document.createElement('div');
    wrapper.className = 'answer-table';
    wrapper.append(table);
    section.append(wrapper);
    if (query.truncated) {
      const warning = document.createElement('p');
      warning.className = 'result-note';
      warning.textContent = truncationLabel(query.truncation_reason) + '，只显示已返回的部分数据（' + query.rows.length + ' 行）；不能视为完整结果。';
      section.append(warning);
    }
    details.append(section);
  }
  target.append(details);
}

function sqlCopyButton(query) {
  const button = document.createElement('button');
  button.type = 'button';
  button.className = 'copy-sql';
  button.textContent = '复制 SQL';
  button.addEventListener('click', async () => {
    try {
      await navigator.clipboard.writeText(query);
      button.textContent = '已复制';
    } catch (_) {
      button.textContent = '复制失败，请手动选择';
    }
    setTimeout(() => { button.textContent = '复制 SQL'; }, 1500);
  });
  return button;
}

function renderSql(target, queries, legacySql = []) {
  target.replaceChildren();
  const structured = Array.isArray(queries) && queries.length > 0;
  const entries = structured ? queries : (legacySql || []).map(sql => ({sql}));
  if (!entries.length) return;
  const details = document.createElement('details');
  details.className = 'sql-details';
  const summary = document.createElement('summary');
  summary.textContent = `查看 SQL 查询（${entries.length}）`;
  details.append(summary);
  entries.forEach((query, index) => {
    const item = document.createElement('section');
    item.className = 'sql-attempt';
    const heading = structured ? queryMetadata(query, index) : document.createElement('div');
    if (!structured) {
      heading.className = 'query-meta';
      heading.textContent = `历史查询 ${index + 1} · 未记录执行状态`;
    }
    heading.append(sqlCopyButton(query.sql));
    const block = document.createElement('pre');
    block.textContent = query.sql;
    item.append(heading, block);
    if (structured && query.status === 'error') {
      const message = document.createElement('p');
      message.className = 'sql-error';
      message.textContent = (query.error || '查询未成功。') + (query.retryable === false ? '（不可自动重试）' : query.retryable === true ? '（允许在重试预算内修正）' : '');
      item.append(message);
    }
    details.append(item);
  });
  target.append(details);
}

function renderDataCharts(target, queries, generic = false, onDownload = null) {
  if (!target) return 0;
  if (!window.SalesCharts) {
    target.replaceChildren();
    target.hidden = true;
    return 0;
  }
  try { return window.SalesCharts.renderCharts(target, queries, generic, onDownload); }
  catch (_) {
    target.replaceChildren();
    target.hidden = false;
    target.textContent = '图表暂时无法显示，请查看原始查询结果。';
    return 0;
  }
}

// The conversation controller lives in chat.js; the chart and result renderers
// above are shared by every individual analysis turn.
loadDashboard();
