/* Session navigation and chronological messages. Data and context live on the server. */
const storageKey = 'sales-studio-active-session';
const chatState = {sessions: [], active: null, turns: [], nextBefore: null, total: 0, busy: false, listReady: false, sourceId: "demo", sources: [{id:"demo",name:"电商演示数据",archived:false}]};
const node = (tag, className, text) => {
  const el = document.createElement(tag);
  if (className) el.className = className;
  if (text !== undefined) el.textContent = text;
  return el;
};
function icon(name) {
  const svg = document.createElementNS('http://www.w3.org/2000/svg', 'svg');
  svg.setAttribute('class', 'ui-icon');
  svg.setAttribute('aria-hidden', 'true');
  const use = document.createElementNS('http://www.w3.org/2000/svg', 'use');
  use.setAttribute('href', '#icon-' + name);
  svg.append(use);
  return svg;
}
function brandAvatar() {
  const avatar = node('div', 'assistant-avatar');
  avatar.setAttribute('aria-hidden', 'true');
  const mark = node('span', 'brand-mark');
  mark.append(node('i'), node('i'), node('i'));
  avatar.append(mark);
  return avatar;
}
function actionButton(label, iconName, handler) {
  const button = node('button', 'turn-action', label);
  button.type = 'button';
  button.prepend(icon(iconName));
  button.addEventListener('click', handler);
  return button;
}
function remember() {
  try {
    if (chatState.active) localStorage.setItem(storageKey, chatState.active.session_id);
    else localStorage.removeItem(storageKey);
  } catch (_) { /* sidebar remains usable without localStorage */ }
}
function scrollBottom() {
  requestAnimationFrame(() => {
    const panel = byId('chat-scroll');
    panel.scrollTop = panel.scrollHeight;
  });
}
function setDrawer(open) {
  byId('sidebar').classList.toggle('drawer-open', open);
  byId('sidebar-overlay').hidden = !open;
  byId('open-sidebar').setAttribute('aria-expanded', String(open));
  byId('overview-menu').setAttribute('aria-expanded', String(open));
}
function openAnalysis() {
  if (window.location.hash !== '#analysis') window.location.hash = '#analysis';
  showPage();
  setDrawer(false);
}
function messageError(text) {
  byId('query-message').textContent = text;
  byId('query-message').hidden = !text;
}
function setBusy(busy) {
  chatState.busy = busy;
  if (typeof window.refreshModelControls === "function") window.refreshModelControls();
  for (const id of ['new-session','session-search','retry-sessions','load-earlier','delete-session','question','send']) byId(id).disabled = busy;
  byId('chat-source').disabled = busy || Boolean(chatState.active);
  document.querySelectorAll('.session-link, .turn-action, [data-prompt]').forEach(el => {el.disabled = busy;});
}
function formatTime(date) {
  if (!date) return '';
  const parsed = new Date(date.replace(' ', 'T') + 'Z');
  return Number.isNaN(parsed.getTime()) ? date : parsed.toLocaleString('zh-CN', {hour12:false});
}
function renderSidebar() {
  const list = byId('session-list');
  const filter = byId('session-search').value.trim().toLocaleLowerCase();
  const sessions = chatState.sessions.filter(s => (s.title + ' ' + (chatState.sources.find(x => x.id === s.source_id)?.name || s.source_name || '')).toLocaleLowerCase().includes(filter));
  list.replaceChildren();
  for (const session of sessions) {
    const current = session.session_id === chatState.active?.session_id;
    const button = node('button', 'session-link' + (current ? ' selected' : ''));
    button.type = 'button';
    button.disabled = chatState.busy;
    button.title = session.title + ' · ' + (chatState.sources.find(s => s.id === session.source_id)?.name || session.source_name || '电商演示数据') + ' · ' + session.turn_count + ' 轮 · ' + formatTime(session.updated_at);
    if (current) button.setAttribute('aria-current', 'true');
    button.append(icon('chat'), node('span', 'session-title', session.title));
    button.addEventListener('click', () => selectSession(session.session_id));
    list.append(button);
  }
  const empty = byId('session-empty');
  empty.hidden = sessions.length > 0;
  empty.textContent = !chatState.listReady ? '会话加载失败或尚未完成。' : filter ? '没有匹配的会话。' : '暂无会话，开始一次分析吧。';
  byId('retry-sessions').hidden = chatState.listReady;
}
function renderSourceControls() {
  const select = byId('chat-source');
  const current = chatState.sources.find(s => s.id === chatState.sourceId);
  const available = chatState.sources.filter(s => !s.archived || s.id === chatState.sourceId);
  if (!current && chatState.active) available.push({id:chatState.sourceId,name:chatState.active.source_name || '原数据源',archived:true});
  select.replaceChildren(...available.map(s => {
    const option = node('option','',s.name + (s.archived ? '（已归档）' : ''));
    option.value = s.id;
    return option;
  }));
  select.value = chatState.sourceId;
  select.disabled = chatState.busy || Boolean(chatState.active);
  select.title = chatState.active ? '此会话已绑定数据源，切换请新建分析' : '选择新会话使用的数据源';
  const imported = chatState.sourceId !== 'demo';
  byId('demo-suggestions').hidden = imported;
  byId('import-suggestions').hidden = !imported;
  byId('chat-empty-description').textContent = imported ? '用自然语言探索当前导入的数据；AI 会根据实际表结构查询。' : '用自然语言探索销售数据，继续追问也能获得基于数据库的分析。';
  byId('question').placeholder = imported ? '向当前数据源提问…' : '继续追问销售数据…';
  byId('source-disclosure').textContent = imported ? '发送问题后，表结构和查询结果可能发往当前模型服务；请勿分析敏感数据。' : '结果来自模拟销售数据，请核对原始查询。';
}
function renderHeader() {
  renderSourceControls();
  byId('chat-title').textContent = chatState.active?.title || '新建分析';
  byId('chat-context').textContent = (chatState.sourceId === 'demo' ? '销售分析' : '导入数据分析') + ' · 最近 4 轮上下文' + (chatState.active ? ' · ' + chatState.total + ' 轮已保存' : '');
  byId('chat-actions').hidden = !chatState.active;
  byId('chat-actions').open = false;
  byId('earlier-wrap').hidden = chatState.nextBefore === null;
}
function renderUser(question) {
  const row = node('div', 'user-message');
  const avatar = node('div', 'user-avatar');
  avatar.append(icon('user'));
  row.append(avatar, node('p', 'user-bubble', question));
  return row;
}
function renderTurn(turn) {
  const group = node('article', 'chat-turn');
  group.setAttribute('aria-label', '问答：' + turn.question);
  const assistant = node('div', 'assistant-message');
  const body = node('div', 'assistant-body');
  const heading = node('div', 'assistant-heading');
  heading.append(node('strong', '', 'Sales Studio'), node('time', 'turn-time', formatTime(turn.created_at)));
  const answer = node('div', 'answer-content');
  const charts = node('div', 'query-charts');
  const count = renderDataCharts(charts, turn.query_results, chatState.sourceId !== "demo");
  renderAnswer(answer, turn.answer, count > 0);
  const results = node('div', 'database-results');
  renderQueryResults(results, turn.query_results, count > 0);
  const sql = node('div', 'turn-sql');
  renderSql(sql, turn.query_results, turn.sql);
  const actions = node('div', 'turn-actions');
  const copy = actionButton('复制回答', 'copy', async () => {
    try { await navigator.clipboard.writeText(turn.answer); }
    catch (_) { messageError('复制失败，请手动选择回答文本。'); }
  });
  const remove = actionButton('删除问答', 'trash', () => deleteTurn(turn.id));
  copy.disabled = remove.disabled = chatState.busy;
  actions.append(copy, remove);
  body.append(heading, answer, charts, results, sql, actions);
  assistant.append(brandAvatar(), body);
  group.append(renderUser(turn.question), assistant);
  return group;
}
function renderTranscript() {
  byId('chat-empty').hidden = chatState.turns.length > 0;
  byId('messages').replaceChildren(...chatState.turns.map(renderTurn));
  renderHeader();
}
function applySession(session) {
  chatState.active = session;
  if (session) chatState.sourceId = session.source_id || 'demo';
  else if (!chatState.sources.some(s => s.id === chatState.sourceId && !s.archived)) chatState.sourceId = 'demo';
  chatState.turns = session?.turns || [];
  chatState.total = session?.turn_count || 0;
  chatState.nextBefore = session?.next_before_id ?? null;
  byId('question').value = '';
  resizeComposer();
  messageError('');
  remember();
  renderSidebar();
  renderTranscript();
  scrollBottom();
}
async function getSessions() {
  try {
    chatState.sessions = await request('/api/conversations');
    chatState.listReady = true;
    renderSidebar();
    return true;
  } catch (error) {
    chatState.listReady = false;
    renderSidebar();
    showNotice('会话列表加载失败：' + error.message);
    return false;
  }
}
async function selectSession(id) {
  if (chatState.busy) return;
  if (id === chatState.active?.session_id) { openAnalysis(); scrollBottom(); return; }
  setBusy(true);
  try {
    const data = id ? await request('/api/conversations/' + encodeURIComponent(id)) : null;
    applySession(data);
    openAnalysis();
    scrollBottom();
  } catch (error) { showNotice('会话加载失败：' + error.message); }
  finally { setBusy(false); }
}
async function initialize() {
  setBusy(true);
  try {
    try { chatState.sources = await request('/api/sources'); }
    catch (error) { showNotice('数据源列表加载失败：' + error.message); }
    if (!await getSessions()) return;
    const requested = new URLSearchParams(location.search).get('source');
    if (requested) {
      if (chatState.sources.some(s => s.id === requested && !s.archived)) {
        chatState.sourceId = requested;
        applySession(null);
        openAnalysis();
        history.replaceState(null,'',location.pathname + location.hash);
        return;
      }
      showNotice('所选数据源不可用，请在数据源管理中重新选择。');
    }
    let saved = null;
    try { saved = localStorage.getItem(storageKey); } catch (_) {}
    const matched = chatState.sessions.find(s => s.session_id === saved);
    if (matched) applySession(await request('/api/conversations/' + encodeURIComponent(saved)));
    else applySession(null);
  } catch (error) { showNotice('恢复会话失败：' + error.message); }
  finally { setBusy(false); }
}
async function loadEarlier() {
  if (chatState.busy || !chatState.active || chatState.nextBefore === null) return;
  setBusy(true);
  try {
    const data = await request('/api/conversations/' + encodeURIComponent(chatState.active.session_id) + '?before_id=' + chatState.nextBefore);
    const existing = new Set(chatState.turns.map(t => t.id));
    const older = data.turns.filter(t => !existing.has(t.id));
    const panel = byId('chat-scroll');
    const originalHeight = panel.scrollHeight;
    const originalTop = panel.scrollTop;
    byId('messages').prepend(...older.map(renderTurn));
    chatState.turns = [...older, ...chatState.turns];
    chatState.nextBefore = data.next_before_id ?? null;
    chatState.total = data.turn_count;
    renderHeader();
    panel.scrollTop = originalTop + panel.scrollHeight - originalHeight;
  } catch (error) { messageError('加载历史失败：' + error.message); }
  finally { setBusy(false); }
}
async function refreshAfterDeletion(sessionId) {
  const ok = await getSessions();
  if (!ok) { applySession(null); return; }
  const exists = chatState.sessions.some(s => s.session_id === sessionId);
  applySession(exists ? await request('/api/conversations/' + encodeURIComponent(sessionId)) : null);
}
async function deleteTurn(id) {
  if (chatState.busy || !window.confirm('确定删除这轮问答？它也将从后续上下文中移除。')) return;
  setBusy(true);
  const sessionId = chatState.active.session_id;
  try {
    await request('/api/history/' + id, {method:'DELETE'});
    await refreshAfterDeletion(sessionId);
  } catch (error) { messageError('删除问答失败：' + error.message); }
  finally { setBusy(false); }
}
async function deleteSession() {
  if (chatState.busy || !chatState.active || !window.confirm('确定删除整个会话及其中所有查询记录？删除后无法恢复。')) return;
  setBusy(true);
  try {
    await request('/api/conversations/' + encodeURIComponent(chatState.active.session_id), {method:'DELETE'});
    applySession(null);
    await getSessions();
  } catch (error) { messageError('删除会话失败：' + error.message); }
  finally { setBusy(false); }
}
function resizeComposer() {
  const input = byId('question');
  input.style.height = 'auto';
  input.style.height = Math.min(input.scrollHeight, 150) + 'px';
}
function pendingTurn(question) {
  const group = node('article', 'chat-turn pending-turn');
  const assistant = node('div', 'assistant-message');
  const body = node('div', 'assistant-body');
  body.append(node('strong', 'assistant-heading', 'Sales Studio'));
  const status = node('div', 'pending-status');
  status.setAttribute('role', 'status');
  const elapsed = node('span', 'pending-time', '00:00');
  status.append(node('span', 'pending-dots'), node('span', '', '正在分析问题并查询数据库'), elapsed);
  body.append(status);
  assistant.append(brandAvatar(), body);
  group.append(renderUser(question), assistant);
  return {group, elapsed};
}
async function submitQuestion(event) {
  event.preventDefault();
  if (chatState.busy || window.modelSwitchInProgress) return;
  const input = byId('question');
  const question = input.value.trim();
  if (!question) { input.focus(); return; }
  const sessionId = chatState.active?.session_id || null;
  messageError('');
  byId('chat-empty').hidden = true;
  setBusy(true);
  input.value = '';
  resizeComposer();
  byId('send').textContent = '分析中…';
  const pending = pendingTurn(question);
  byId('messages').append(pending.group);
  scrollBottom();
  const start = performance.now();
  const duration = () => {
    const seconds = Math.floor((performance.now() - start) / 1000);
    return String(Math.floor(seconds / 60)).padStart(2, '0') + ':' + String(seconds % 60).padStart(2, '0');
  };
  const timer = setInterval(() => {pending.elapsed.textContent = duration();}, 250);
  try {
    const result = await request('/api/query', {method:'POST', headers:{'Content-Type':'application/json'}, body:JSON.stringify({question,session_id:sessionId,source_id:chatState.sourceId,...(window.getSelectedModel?.() || {})})});
    chatState.active = {...chatState.active, session_id:result.session_id, source_id:chatState.sourceId, source_name:chatState.sources.find(s => s.id === chatState.sourceId)?.name, title:chatState.active?.title || question.replace(/\s+/g,' ').slice(0,48)};
    chatState.turns.push(result);
    chatState.total++;
    remember();
    pending.group.replaceWith(renderTurn(result));
    renderHeader();
    renderSidebar();
    scrollBottom();
    // Reconcile server metadata; don't lose the answer if the list refresh fails.
    if (await getSessions()) {
      const current = chatState.sessions.find(s => s.session_id === result.session_id);
      if (current) {
        chatState.active.title = current.title;
        if (current.turn_count !== chatState.total) {
          try { applySession(await request('/api/conversations/' + encodeURIComponent(result.session_id))); }
          catch (error) { showNotice('回答已保存，但会话同步失败：' + error.message); }
        } else renderHeader();
      }
    }
  } catch (error) {
    pending.group.remove();
    byId('chat-empty').hidden = chatState.turns.length > 0;
    input.value = question;
    resizeComposer();
    messageError('分析失败：' + error.message + '。输入已保留，可重试。');
    scrollBottom();
  } finally {
    clearInterval(timer);
    setBusy(false);
    byId('send').textContent = '发送';
    input.focus();
  }
}
function bindChat() {
  byId('chat-source').addEventListener('change', event => {
    if (chatState.active || chatState.busy) return;
    chatState.sourceId = event.target.value;
    renderHeader();
  });
  byId('new-session').addEventListener('click', () => selectSession(null));
  byId('session-search').addEventListener('input', renderSidebar);
  byId('retry-sessions').addEventListener('click', initialize);
  byId('load-earlier').addEventListener('click', loadEarlier);
  byId('delete-session').addEventListener('click', deleteSession);
  byId('open-sidebar').addEventListener('click', () => setDrawer(true));
  byId('overview-menu').addEventListener('click', () => setDrawer(true));
  byId('sidebar-overlay').addEventListener('click', () => setDrawer(false));
  byId('close-sidebar').addEventListener('click', () => setDrawer(false));
  byId('overview-link').addEventListener('click', () => setDrawer(false));
  document.addEventListener('keydown', event => {if (event.key === 'Escape') setDrawer(false);});
  byId('query-form').addEventListener('submit', submitQuestion);
  const input = byId('question');
  input.addEventListener('input', resizeComposer);
  input.addEventListener('keydown', event => {
    if (event.key === 'Enter' && !event.shiftKey && !event.isComposing && event.keyCode !== 229) {
      event.preventDefault();
      if (!chatState.busy && input.value.trim()) byId('query-form').requestSubmit();
    }
  });
  document.querySelectorAll('[data-prompt]').forEach(button => {
    button.addEventListener('click', () => {
      input.value = button.dataset.prompt;
      resizeComposer();
      input.focus();
    });
  });
  initialize();
}
bindChat();
