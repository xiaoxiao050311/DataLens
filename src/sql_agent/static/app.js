const byId = (id) => document.getElementById(id);
const formatNumber = (value) => new Intl.NumberFormat('zh-CN').format(value);
const formatMoney = (cents) => '¥ ' + (cents / 100).toLocaleString('zh-CN', {minimumFractionDigits: 2, maximumFractionDigits: 2});

const pageNames = {overview: '销售数据总览', analysis: 'SQL 分析', history: '查询历史'};

function showPage() {
  const requested = window.location.hash.slice(1);
  const page = Object.hasOwn(pageNames, requested) ? requested : 'overview';
  for (const id of Object.keys(pageNames)) byId(id).hidden = id !== page;
  document.querySelectorAll('.nav-link').forEach((link) => {
    const active = link.getAttribute('href') === `#${page}`;
    link.classList.toggle('active', active);
    if (active) link.setAttribute('aria-current', 'page');
    else link.removeAttribute('aria-current');
  });
  byId('page-title').textContent = pageNames[page];
  byId('page-path').textContent = pageNames[page];
  byId('period-context').hidden = page !== 'overview';
  document.title = `${pageNames[page]} · Sales Studio`;
}

window.addEventListener('hashchange', () => { showPage(); window.scrollTo(0, 0); });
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

function renderDashboard(data) {
  byId('revenue').textContent = formatMoney(data.revenue_cents);
  byId('orders').textContent = formatNumber(data.orders);
  byId('units').textContent = formatNumber(data.units);
  byId('average').textContent = formatMoney(data.average_order_cents);
  const chart = byId('chart');
  chart.replaceChildren();
  const maximum = Math.max(1, ...data.monthly.map((row) => row.revenue_cents));
  for (const row of data.monthly) {
    const item = document.createElement('div');
    item.className = 'bar-wrap';
    const bar = document.createElement('div');
    bar.className = 'bar';
    bar.style.height = `${(row.revenue_cents / maximum) * 100}%`;
    bar.title = `${row.month}：${formatMoney(row.revenue_cents)}`;
    const label = document.createElement('small');
    label.textContent = `${Number(row.month.slice(-2))}月`;
    item.append(bar, label);
    chart.append(item);
  }
  const categories = byId('categories');
  categories.replaceChildren();
  for (const row of data.categories) {
    const percent = data.revenue_cents ? row.revenue_cents / data.revenue_cents * 100 : 0;
    const item = document.createElement('div');
    item.className = 'category-row';
    const top = document.createElement('div');
    top.className = 'category-top';
    const name = document.createElement('span');
    name.className = 'category-name';
    name.textContent = row.category;
    const value = document.createElement('span');
    value.className = 'category-num';
    value.textContent = `${formatMoney(row.revenue_cents)}  ·  ${percent.toFixed(1)}%`;
    const track = document.createElement('div');
    track.className = 'category-track';
    const fill = document.createElement('div');
    fill.className = 'category-fill';
    fill.style.width = `${percent}%`;
    track.append(fill);
    top.append(name, value);
    item.append(top, track);
    categories.append(item);
  }
}

function addInlineText(element, text) {
  let position = 0;
  for (const match of text.matchAll(/\*\*(.+?)\*\*/g)) {
    element.append(document.createTextNode(text.slice(position, match.index)));
    const strong = document.createElement('strong');
    strong.textContent = match[1];
    element.append(strong);
    position = match.index + match[0].length;
  }
  element.append(document.createTextNode(text.slice(position)));
}

function renderAnswer(target, answer) {
  target.replaceChildren();
  const lines = answer.split('\n');
  for (let i = 0; i < lines.length; i++) {
    if (lines[i].trim().startsWith('|') && i + 1 < lines.length && /^\s*\|[\s:|\-]+\|\s*$/.test(lines[i + 1])) {
      const table = document.createElement('table');
      const addRow = (line, tag) => {
        const row = document.createElement('tr');
        for (const value of line.trim().slice(1, -1).split('|')) {
          const cell = document.createElement(tag);
          addInlineText(cell, value.trim());
          row.append(cell);
        }
        table.append(row);
      };
      addRow(lines[i], 'th');
      i += 2;
      while (i < lines.length && lines[i].trim().startsWith('|')) addRow(lines[i++], 'td');
      i--;
      const wrapper = document.createElement('div');
      wrapper.className = 'answer-table';
      wrapper.append(table);
      target.append(wrapper);
    } else {
      const line = document.createElement('div');
      addInlineText(line, lines[i] || '\u00a0');
      target.append(line);
    }
  }
}

function renderSql(target, queries) {
  target.replaceChildren();
  if (!queries || !queries.length) return;
  const details = document.createElement('details');
  details.className = 'sql-details';
  const summary = document.createElement('summary');
  summary.textContent = '查看 SQL 查询';
  details.append(summary);
  for (const query of queries) {
    const block = document.createElement('pre');
    block.textContent = query;
    details.append(block);
  }
  target.append(details);
}

function renderHistory(entries) {
  const list = byId('history-list');
  list.replaceChildren();
  byId('history-empty').hidden = entries.length > 0;
  for (const entry of entries) {
    const row = document.createElement('div');
    row.className = 'history-row';
    const date = document.createElement('span');
    const time = new Date(entry.created_at.replace(' ', 'T') + 'Z');
    date.textContent = Number.isNaN(time.getTime()) ? entry.created_at : time.toLocaleString('zh-CN', {hour12: false});
    const question = document.createElement('span');
    question.textContent = entry.question;
    const button = document.createElement('button');
    button.type = 'button';
    button.textContent = '查看';
    button.setAttribute('aria-expanded', 'false');
    const detail = document.createElement('div');
    detail.className = 'history-detail';
    detail.hidden = true;
    const answer = document.createElement('div');
    renderAnswer(answer, entry.answer);
    const sql = document.createElement('div');
    renderSql(sql, entry.sql);
    detail.append(answer, sql);
    button.addEventListener('click', () => {
      detail.hidden = !detail.hidden;
      button.setAttribute('aria-expanded', String(!detail.hidden));
      button.textContent = detail.hidden ? '查看' : '收起';
    });
    const remove = document.createElement('button');
    remove.type = 'button';
    remove.textContent = '删除';
    remove.className = 'delete-history';
    remove.setAttribute('aria-label', `删除查询：${entry.question}`);
    remove.addEventListener('click', async () => {
      remove.disabled = true;
      try {
        await request(`/api/history/${entry.id}`, {method: 'DELETE'});
        await refreshHistory();
      } catch (error) {
        showNotice(`删除失败：${error.message}`);
        remove.disabled = false;
      }
    });
    const actions = document.createElement('div');
    actions.className = 'history-actions';
    actions.append(button, remove);
    row.append(date, question, actions, detail);
    list.append(row);
  }
}

async function refreshHistory() {
  try { renderHistory(await request('/api/history')); }
  catch (error) { showNotice(`查询历史加载失败：${error.message}`); }
}

document.querySelectorAll('[data-prompt]').forEach((button) => {
  button.addEventListener('click', () => { byId('question').value = button.dataset.prompt; byId('question').focus(); });
});

byId('query-form').addEventListener('submit', async (event) => {
  event.preventDefault();
  const question = byId('question').value.trim();
  if (!question) { byId('question').focus(); return; }
  const button = byId('send');
  const message = byId('query-message');
  const progress = byId('query-progress');
  const startedAt = performance.now();
  const elapsed = () => {
    const seconds = Math.floor((performance.now() - startedAt) / 1000);
    return `${String(Math.floor(seconds / 60)).padStart(2, '0')}:${String(seconds % 60).padStart(2, '0')}`;
  };
  const updateElapsed = () => { byId('elapsed-time').textContent = `已用时 ${elapsed()}`; };
  updateElapsed();
  const timer = setInterval(updateElapsed, 250);
  button.disabled = true;
  button.textContent = '分析中…';
  message.hidden = true;
  progress.hidden = false;
  byId('answer').hidden = true;
  try {
    const result = await request('/api/query', {method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify({question})});
    clearInterval(timer);
    progress.hidden = true;
    byId('answer-duration').textContent = `用时 ${elapsed()}`;
    renderAnswer(byId('answer-text'), result.answer);
    renderSql(byId('answer-sql'), result.sql);
    byId('answer').hidden = false;
    await refreshHistory();
  } catch (error) { message.textContent = error.message; message.hidden = false; }
  finally { clearInterval(timer); progress.hidden = true; button.disabled = false; button.textContent = '分析问题 ↗'; }
});

request('/api/dashboard').then(renderDashboard).catch((error) => showNotice(`销售数据加载失败：${error.message}`));
refreshHistory();
