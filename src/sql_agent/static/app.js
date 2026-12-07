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
window.addEventListener('hashchange', showPage);
showPage();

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
let dashboardDimension = 'monthly';
let dashboardAbort = null;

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

function renderDashboard(data) {
  dashboardData = data;
  byId('revenue').textContent = formatMoney(data.revenue_cents);
  byId('orders').textContent = formatNumber(data.orders);
  byId('units').textContent = formatNumber(data.units);
  byId('average').textContent = formatMoney(data.average_order_cents);

  const filters = data.filters || {};
  byId('overview-start-date').value = filters.start_date || '2025-01-01';
  byId('overview-end-date').value = filters.end_date || '2025-12-31';
  setDashboardOptions(byId('overview-city'), filters.cities || [], filters.city || '', '全部城市');
  setDashboardOptions(byId('overview-category'), filters.categories || [], filters.category || '', '全部类目');
  const period = byId('overview-period');
  if (period) period.textContent = '统计周期：' + (filters.start_date || '2025-01-01') + ' — ' + (filters.end_date || '2025-12-31');

  const applied = [];
  if (filters.city) applied.push(filters.city);
  if (filters.category) applied.push(filters.category);
  byId('overview-filter-status').textContent = applied.length
    ? '已应用筛选 · ' + applied.join(' / ')
    : '全部城市与类目 · 已排除取消订单';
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
  for (const row of rows) {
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

function renderDashboardDimension() {
  if (!dashboardData) return;
  const data = dashboardData;
  const chart = byId('chart');
  const title = byId('overview-chart-title');
  const subtitle = byId('overview-chart-subtitle');
  const legend = byId('chart-legend-label');
  const dimensionTabs = document.querySelectorAll('.dimension-tab');
  const config = {
    monthly: {
      rows: data.monthly, key: 'month', title: '月度销售收入趋势',
      subtitle: '按月份汇总 · 单位：元', legend: '销售收入',
      label: value => Number(value.slice(-2)) + '月', aria: '月度销售收入柱状图'
    },
    city: {
      rows: data.cities, key: 'city', title: '城市销售收入排行',
      subtitle: '按收货城市汇总 · 单位：元', legend: '城市销售收入',
      label: value => value, aria: '城市销售收入排行柱状图'
    },
    category: {
      rows: data.categories, key: 'category', title: '商品类目销售排行',
      subtitle: '按商品类目汇总 · 单位：元', legend: '类目销售收入',
      label: value => value, aria: '商品类目销售收入排行柱状图'
    }
  }[dashboardDimension];
  dimensionTabs.forEach(tab => {
    const active = tab.dataset.dimension === dashboardDimension;
    tab.classList.toggle('active', active);
    tab.setAttribute('aria-selected', String(active));
  });
  title.textContent = config.title;
  subtitle.textContent = config.subtitle;
  legend.textContent = config.legend;
  chart.setAttribute('aria-label', config.aria);
  chart.replaceChildren();
  const rows = config.rows || [];
  const maximum = Math.max(1, ...rows.map(row => row.revenue_cents));
  for (const row of rows) {
    const item = document.createElement('div');
    item.className = 'bar-wrap';
    const bar = document.createElement('div');
    bar.className = 'bar';
    const ratio = row.revenue_cents / maximum;
    bar.style.height = Math.max(2, ratio * 100) + '%';
    bar.title = config.label(row[config.key]) + '：' + formatMoney(row.revenue_cents);
    const label = document.createElement('small');
    label.textContent = config.label(row[config.key]);
    item.append(bar, label);
    chart.append(item);
  }
  if (!rows.length) {
    const empty = document.createElement('p');
    empty.className = 'dashboard-empty';
    empty.textContent = '当前筛选条件下暂无数据。';
    chart.append(empty);
  }

  const secondary = dashboardDimension === 'category' ? data.cities : data.categories;
  const secondaryKey = dashboardDimension === 'category' ? 'city' : 'category';
  byId('secondary-ranking-title').textContent = dashboardDimension === 'category' ? '城市排行' : '商品类目排行';
  byId('secondary-ranking-label').textContent = dashboardDimension === 'category' ? '城市' : '商品类目';
  byId('secondary-ranking-unit').textContent = '收入 / 占比';
  renderRankingList(byId('category-list'), secondary || [], secondaryKey, data.revenue_cents);
}

async function loadDashboard() {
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
  const params = new URLSearchParams({start_date:startDate,end_date:endDate});
  const city = byId('overview-city').value;
  const category = byId('overview-category').value;
  if (city) params.set('city',city);
  if (category) params.set('category',category);
  status.textContent = '正在更新统计…';
  try {
    const data = await request('/api/dashboard?' + params.toString(), {cache:'no-store',signal:dashboardAbort.signal});
    renderDashboard(data);
    status.classList.remove('error');
  } catch (error) {
    if (error.name === 'AbortError') return;
    status.textContent = '数据加载失败';
    status.classList.add('error');
    showNotice('销售数据加载失败：' + error.message);
  }
}

function bindDashboardControls() {
  for (const id of ['overview-start-date','overview-end-date','overview-city','overview-category']) {
    byId(id).addEventListener('change',loadDashboard);
  }
  byId('overview-reset').addEventListener('click',() => {
    byId('overview-start-date').value = '2025-01-01';
    byId('overview-end-date').value = '2025-12-31';
    byId('overview-city').value = '';
    byId('overview-category').value = '';
    loadDashboard();
  });
  document.querySelectorAll('.dimension-tab').forEach(tab => {
    tab.addEventListener('click',() => {
      dashboardDimension = tab.dataset.dimension;
      renderDashboardDimension();
    });
  });
}
bindDashboardControls();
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
