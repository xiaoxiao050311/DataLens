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

function renderAnswer(target, answer, collapseTables = false) {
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
      if (collapseTables) {
        const details = document.createElement('details');
        details.className = 'ai-table-details';
        const summary = document.createElement('summary');
        summary.textContent = '查看 AI 整理的表格';
        details.append(summary, wrapper);
        target.append(details);
      } else target.append(wrapper);
    } else {
      const line = document.createElement('div');
      addInlineText(line, lines[i] || '\u00a0');
      target.append(line);
    }
  }
}

function queryMetadata(query, index) {
  const meta = document.createElement('div');
  meta.className = 'query-meta';
  const label = document.createElement('strong');
  label.textContent = `查询 ${index + 1}`;
  const status = document.createElement('span');
  status.className = `query-status ${query.status === 'success' ? 'success' : 'error'}`;
  status.textContent = query.status === 'success' ? '查询成功' : '查询失败';
  meta.append(label, status);
  const timing = document.createElement('span');
  timing.textContent = typeof query.duration_ms === 'number'
    ? `查询耗时 ${query.duration_ms.toLocaleString('zh-CN', {maximumFractionDigits: 3})} ms`
    : '查询耗时未获取';
  meta.append(timing);
  if (query.status === 'success') {
    const count = document.createElement('span');
    count.textContent = `返回 ${query.rows.length} 行${query.truncated ? '（已截断）' : ''}`;
    meta.append(count);
  }
  return meta;
}

function renderQueryResults(target, queries, collapse = true) {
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
  note.textContent = '以下数据直接来自数据库查询，不是 AI 生成的表格；每条查询最多返回 100 行。';
  details.append(summary, note);
  for (const {query, index} of successful) {
    const section = document.createElement('section');
    section.className = 'query-result';
    section.append(queryMetadata(query, index));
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
      warning.textContent = '结果超过 100 行，仅显示前 100 行。';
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
      message.textContent = query.error || '查询未成功。';
      item.append(message);
    }
    details.append(item);
  });
  target.append(details);
}

function renderDataCharts(target, queries) {
  if (!target) return 0;
  if (!window.SalesCharts) {
    target.replaceChildren();
    target.hidden = true;
    return 0;
  }
  try { return window.SalesCharts.renderCharts(target, queries); }
  catch (_) {
    target.replaceChildren();
    target.hidden = false;
    target.textContent = '图表暂时无法显示，请查看原始查询结果。';
    return 0;
  }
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
    button.addEventListener('click', () => {
      detail.hidden = !detail.hidden;
      button.setAttribute('aria-expanded', String(!detail.hidden));
      button.textContent = detail.hidden ? '查看' : '收起';
      if (detail.hidden) {
        detail.replaceChildren();
        return;
      }
      // Render chart DOM only for opened history entries, not all 50 records.
      const answer = document.createElement('div');
      const charts = document.createElement('div');
      charts.className = 'query-charts';
      const count = renderDataCharts(charts, entry.query_results);
      renderAnswer(answer, entry.answer, count > 0);
      const results = document.createElement('div');
      results.className = 'database-results';
      renderQueryResults(results, entry.query_results, count > 0);
      const sql = document.createElement('div');
      renderSql(sql, entry.query_results, entry.sql);
      detail.append(answer, charts, results, sql);
    });
    const remove = document.createElement('button');
    remove.type = 'button';
    remove.textContent = '删除';
    remove.className = 'delete-history';
    remove.setAttribute('aria-label', `删除查询：${entry.question}`);
    remove.addEventListener('click', async () => {
      if (sessionBusy) { showNotice("请等待当前会话操作完成后再删除。"); return; }
      remove.disabled = true;
      setSessionBusy(true);
      try {
        await request(`/api/history/${entry.id}`, {method: 'DELETE'});
        await refreshHistory();
        await refreshSessions(true);
      } catch (error) {
        showNotice(`删除失败：${error.message}`);
        remove.disabled = false;
      } finally { setSessionBusy(false); }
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

// The server owns the conversation history. Browser state only remembers the
// selected session, so reloading or restarting the server needs no LLM call.
let activeSession = null;
let sessionTurns = [];
let sessionTotal = 0;
let sessionBusy = false;
const sessionStorageKey = 'sales-studio-active-session';

function rememberSession() {
  try {
    if (activeSession) localStorage.setItem(sessionStorageKey, activeSession);
    else localStorage.removeItem(sessionStorageKey);
  } catch (_) { /* session selection also works without browser storage */ }
}

function setSessionBusy(busy) {
  sessionBusy = busy;
  for (const id of ['send', 'session-select', 'new-session', 'question']) byId(id).disabled = busy;
  document.querySelectorAll('[data-prompt]').forEach(button => { button.disabled = busy; });
}

function renderTurnContent(target, turn) {
  const answer = document.createElement('div');
  answer.className = 'answer-content';
  const charts = document.createElement('div');
  charts.className = 'query-charts';
  const count = renderDataCharts(charts, turn.query_results);
  renderAnswer(answer, turn.answer, count > 0);
  const results = document.createElement('div');
  results.className = 'database-results';
  renderQueryResults(results, turn.query_results, count > 0);
  const sql = document.createElement('div');
  renderSql(sql, turn.query_results, turn.sql);
  target.replaceChildren(answer, charts, results, sql);
}

function renderConversation(duration = '') {
  const previous = byId('session-turns');
  previous.replaceChildren();
  const prior = sessionTurns.slice(0, -1);
  previous.hidden = !prior.length;
  if (prior.length) {
    const heading = document.createElement('h3');
    heading.textContent = '本会话历史问答';
    previous.append(heading);
    if (sessionTotal > sessionTurns.length) {
      const note = document.createElement('p');
      note.className = 'session-note';
      note.textContent = '当前展示最近 50 轮问答。';
      previous.append(note);
    }
    prior.forEach((turn, index) => {
      const detail = document.createElement('details');
      detail.className = 'session-turn';
      const summary = document.createElement('summary');
      summary.textContent = '第 ' + (sessionTotal - sessionTurns.length + index + 1) + ' 轮 · ' + turn.question;
      const content = document.createElement('div');
      content.className = 'session-turn-content';
      detail.append(summary, content);
      detail.addEventListener('toggle', () => {
        if (detail.open) renderTurnContent(content, turn);
        else content.replaceChildren();
      });
      previous.append(detail);
    });
  }
  byId('session-note').textContent = (activeSession ? '已保存 ' + sessionTotal + ' 轮。' : '新会话将在首次回答成功后保存。') + '可连续追问，AI 将参考本会话最近 4 轮问答。';
  const latest = sessionTurns.at(-1);
  byId('answer').hidden = !latest;
  if (!latest) {
    for (const id of ['answer-question', 'answer-text', 'answer-charts', 'answer-results', 'answer-sql', 'answer-duration']) byId(id).replaceChildren();
    return;
  }
  byId('answer-question').textContent = '第 ' + sessionTotal + ' 轮 · ' + latest.question;
  byId('answer-duration').textContent = duration;
  const count = renderDataCharts(byId('answer-charts'), latest.query_results);
  renderAnswer(byId('answer-text'), latest.answer, count > 0);
  renderQueryResults(byId('answer-results'), latest.query_results, count > 0);
  renderSql(byId('answer-sql'), latest.query_results, latest.sql);
}

async function refreshSessions(reloadCurrent = false, duration = '') {
  const sessions = await request('/api/conversations');
  const select = byId('session-select');
  const blank = document.createElement('option');
  blank.value = '';
  blank.textContent = '新会话';
  select.replaceChildren(blank);
  for (const session of sessions) {
    const option = document.createElement('option');
    option.value = session.session_id;
    option.textContent = session.title + '（' + session.turn_count + ' 轮）';
    select.append(option);
  }
  if (activeSession && !sessions.some(s => s.session_id === activeSession)) {
    activeSession = null;
    sessionTurns = [];
    sessionTotal = 0;
    rememberSession();
    renderConversation();
  } else if (activeSession && reloadCurrent) {
    await loadConversation(activeSession, duration);
  }
  select.value = activeSession || '';
}

async function loadConversation(id, duration = '') {
  const session = id ? await request('/api/conversations/' + encodeURIComponent(id)) : null;
  activeSession = session ? session.session_id : null;
  sessionTurns = session ? session.turns : [];
  sessionTotal = session ? session.turn_count : 0;
  byId('session-select').value = activeSession || '';
  byId('question').value = '';
  byId('query-message').hidden = true;
  rememberSession();
  renderConversation(duration);
}

async function selectConversation(id) {
  if (sessionBusy) return;
  setSessionBusy(true);
  try { await loadConversation(id); }
  catch (error) {
    byId('session-select').value = activeSession || '';
    showNotice('会话加载失败：' + error.message);
  } finally { setSessionBusy(false); }
}

byId('session-select').addEventListener('change', () => selectConversation(byId('session-select').value));
byId('new-session').addEventListener('click', async () => {
  await selectConversation('');
  byId('question').focus();
});

async function initializeSessions() {
  setSessionBusy(true);
  try {
    try { activeSession = localStorage.getItem(sessionStorageKey); } catch (_) {}
    await refreshSessions(true);
    if (!activeSession) renderConversation();
  } catch (error) {
    activeSession = null;
    sessionTurns = [];
    sessionTotal = 0;
    byId('session-select').value = '';
    renderConversation();
    showNotice('会话加载失败：' + error.message);
  } finally { setSessionBusy(false); }
}

document.querySelectorAll('[data-prompt]').forEach((button) => {
  button.addEventListener('click', () => { byId('question').value = button.dataset.prompt; byId('question').focus(); });
});

byId('query-form').addEventListener('submit', async (event) => {
  event.preventDefault();
  if (sessionBusy) return;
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
  setSessionBusy(true);
  button.textContent = '分析中…';
  message.hidden = true;
  progress.hidden = false;
  try {
    const result = await request('/api/query', {method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify({question, session_id: activeSession})});
    clearInterval(timer);
    progress.hidden = true;
    activeSession = result.session_id;
    sessionTurns = [...sessionTurns, result].slice(-50);
    sessionTotal += 1;
    rememberSession();
    byId('question').value = '';
    renderConversation('用时 ' + elapsed());
    try { await refreshSessions(true, byId('answer-duration').textContent); }
    catch (error) { showNotice('回答已保存，会话列表刷新失败：' + error.message); }
    await refreshHistory();
  } catch (error) { message.textContent = error.message; message.hidden = false; }
  finally { clearInterval(timer); progress.hidden = true; setSessionBusy(false); button.textContent = '分析问题 ↗'; }
});

request('/api/dashboard').then(renderDashboard).catch((error) => showNotice(`销售数据加载失败：${error.message}`));
refreshHistory();
initializeSessions();
