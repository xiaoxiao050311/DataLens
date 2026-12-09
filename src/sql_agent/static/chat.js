/* Session navigation and chronological messages. Data and context live on the server. */
const storageKey = 'sales-studio-active-session';
const chatState = {sessions: [], active: null, turns: [], nextBefore: null, total: 0, busy: false, listReady: false, sourceId: "", fieldUnits: {}, sources: []};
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
  const button = node('button', 'turn-action');
  button.type = 'button';
  const labelNode = node('span', 'turn-action-label', label);
  button.append(icon(iconName), labelNode);
  button.addEventListener('click', handler);
  return button;
}
function remember() {
  try {
    if (chatState.active) localStorage.setItem(storageKey, chatState.active.session_id);
    else localStorage.removeItem(storageKey);
  } catch (_) { /* sidebar remains usable without localStorage */ }
}
function isNearBottom(panel, threshold = 48) {
  if (!panel || typeof panel.clientHeight !== 'number' || typeof panel.scrollHeight !== 'number') return true;
  return panel.scrollHeight - panel.clientHeight - (panel.scrollTop || 0) <= threshold;
}
function scrollBottom(force = false) {
  const panel = byId('chat-scroll');
  if (!panel) return;
  if (!force && !isNearBottom(panel)) return;
  panel.scrollTop = panel.scrollHeight;
}
function setDrawer(open) {
  byId('sidebar').classList.toggle('drawer-open', open);
  byId('sidebar-overlay').hidden = !open;
  byId('open-sidebar').setAttribute('aria-expanded', String(open));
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
  for (const id of ['new-session','session-search','retry-sessions','load-earlier','delete-session']) byId(id).disabled = busy;
  const selected = chatState.sources.find(s => s.id === chatState.sourceId);
  const sourceUsable = chatState.active ? Boolean(selected) : Boolean(selected && !selected.archived);
  byId('question').disabled = busy || !sourceUsable;
  byId('send').disabled = busy || !sourceUsable;
  byId('chat-source').disabled = busy || Boolean(chatState.active) || !chatState.sources.some(s => !s.archived);
  document.querySelectorAll('.session-link, .turn-action, [data-prompt]').forEach(el => {el.disabled = busy;});
}
function formatTime(date) {
  if (!date) return '';
  const parsed = new Date(date.replace(' ', 'T') + 'Z');
  return Number.isNaN(parsed.getTime()) ? date : parsed.toLocaleString('zh-CN', {hour12:false});
}
async function loadSourceUnits(sourceId = chatState.sourceId) {
  chatState.fieldUnits = {};
  if (!sourceId) return;
  try {
    const profile = await request('/api/sources/' + encodeURIComponent(sourceId) + '/profile');
    const fields = new Map();
    for (const table of profile.tables || []) {
      for (const column of table.columns || []) {
        if (!column || typeof column.name !== 'string' || !column.name) continue;
        const entry = fields.get(column.name) || {count:0, confirmed:0, units:new Set()};
        entry.count += 1;
        const semantic = column.semantic || {};
        if (semantic.status === 'confirmed' && semantic.role === 'measure'
            && typeof semantic.unit === 'string' && semantic.unit.trim()) {
          entry.confirmed += 1;
          entry.units.add(semantic.unit.trim());
        }
        fields.set(column.name, entry);
      }
    }
    const units = {};
    for (const [name, entry] of fields) {
      if (entry.count === entry.confirmed && entry.units.size === 1) {
        units[name] = entry.units.values().next().value;
      }
    }
    chatState.fieldUnits = units;
  } catch (_) {
    chatState.fieldUnits = {};
  }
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
    button.title = session.title + ' · ' + (chatState.sources.find(s => s.id === session.source_id)?.name || session.source_name || '数据源不可用') + ' · ' + session.turn_count + ' 轮 · ' + formatTime(session.updated_at);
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
  let current = chatState.sources.find(s => s.id === chatState.sourceId);
  if (!chatState.active && (!current || current.archived)) {
    current = chatState.sources.find(s => !s.archived) || null;
    chatState.sourceId = current?.id || '';
  }
  const available = chatState.sources.filter(s => !s.archived || s.id === chatState.sourceId);
  if (!current && chatState.active) {
    available.push({id:chatState.sourceId,name:chatState.active.source_name || '原数据源',
      archived:!chatState.active.source_deleted,deleted:Boolean(chatState.active.source_deleted)});
  }
  const options = available.map(s => {
    const option = node('option','',s.name + (s.deleted ? '（已永久删除）' : s.archived ? '（已归档）' : ''));
    option.value = s.id;
    return option;
  });
  if (!options.length) {
    const option = node('option','','请先导入数据');
    option.value = '';
    options.push(option);
  }
  select.replaceChildren(...options);
  select.value = chatState.sourceId;
  const sourceUsable = chatState.active ? Boolean(current) : Boolean(current && !current.archived);
  select.disabled = chatState.busy || Boolean(chatState.active) || !chatState.sources.some(s => !s.archived);
  select.title = chatState.active ? '此会话已绑定数据源，切换请新建分析' : '选择新会话使用的数据源';
  byId('analysis-suggestions').hidden = !sourceUsable;
  byId('chat-import-cta').hidden = sourceUsable;
  if (sourceUsable) {
    byId('chat-empty-description').textContent = '直接提出问题，Agent 会依据当前数据源的真实结构执行 SQL，并返回可核查的分析结果。';
    byId('question').placeholder = '向当前数据源提问…';
  } else if (chatState.active) {
    byId('chat-empty-description').textContent = chatState.active.source_deleted
      ? '此会话绑定的数据源已永久删除。历史内容仍可查看和导出，但无法继续查询；请导入新数据并新建分析。'
      : '此会话绑定的数据源当前不可用。历史内容仍可查看；导入自己的数据后，请新建分析继续工作。';
    byId('question').placeholder = chatState.active.source_deleted ? '原数据源已永久删除' : '当前会话的数据源不可用';
  } else {
    byId('chat-empty-description').textContent = '尚未导入数据。请先导入 CSV、XLSX 或 SQLite 文件，之后即可开始分析。';
    byId('question').placeholder = '请先导入并选择数据源';
  }
  byId('source-disclosure').textContent = '问题、结构与查询结果可能发送至当前模型服务；敏感数据请先脱敏。';
}
function renderHeader() {
  renderSourceControls();
  byId('chat-title').textContent = chatState.active?.title || '新建分析';
  byId('chat-context').textContent = '数据分析 · 最近 4 轮上下文' + (chatState.active ? ' · ' + chatState.total + ' 轮已保存' : '');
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
const toolLabels = {get_schema:'读取数据库结构',run_sql:'执行 SQL 查询',unknown:'未知工具'};
function toolLabel(name) { return toolLabels[name] || '工具'; }
function durationLabel(ms) {
  if (!Number.isFinite(ms)) return '';
  return (ms / 1000).toFixed(2) + ' 秒';
}
function stepLabel(event) {
  const tool = toolLabel(event.tool);
  const duration = Number.isFinite(event.duration_ms) ? ' · ' + durationLabel(event.duration_ms) : '';
  switch (event.type) {
    case 'semantic_context_warning': return '字段语义暂不可用，改用真实 Schema 分析';
    case 'schema_start': return '连接数据库工具';
    case 'schema_end': return '数据库工具已就绪' + duration;
    case 'model_start': return '模型开始处理本轮输入';
    case 'model_end': {
      const requested = Array.isArray(event.tools_requested) ? event.tools_requested.map(toolLabel).join('、') : '';
      return (event.has_tools ? '模型请求' + (requested || '调用工具') : '模型返回回答') + (event.mode === 'buffered' ? '（非流式返回）' : '') + duration;
    }
    case 'tool_start': return '调用工具：' + tool;
    case 'tool_skipped': return tool + ' · ' + queryErrorLabel(event.error_code);
    case 'tool_end': return tool + (event.status === 'success' ? '成功' : ' · ' + queryErrorLabel(event.error_code)) +
      (Number.isInteger(event.row_count) ? ' · 返回 ' + event.row_count + ' 行' + (event.rows_truncated ? '（' + truncationLabel(event.truncation_reason) + '，已截断）' : '') : '') + duration;
    default: return '';
  }
}
function appendTraceStep(list, step) {
  const label = stepLabel(step);
  if (!label) return;
  const entry = node('li', 'execution-step');
  entry.append(node('div', 'execution-step-label', label));
  if (step.type === 'model_end' && step.public_note) {
    const note = node('div', 'execution-note');
    note.append(node('span', 'execution-note-caption', '模型公开说明'));
    const content = node('div', 'execution-note-content');
    renderAnswer(content, step.public_note);
    note.append(content);
    if (step.note_truncated) note.append(node('span', 'execution-note-caption', '说明已截断'));
    entry.append(note);
  }
  if (step.type === 'tool_start' && step.sql) {
    const code = node('pre', 'execution-sql');
    code.append(node('code', '', step.sql + (step.sql_truncated ? '\n…（完整 SQL 见下方查询记录）' : '')));
    entry.append(code);
  }
  list.append(entry);
}
function traceDetails(stats, queryResults = []) {
  if (!stats || !Array.isArray(stats.steps) || !stats.steps.length) return null;
  const details = node('details', 'execution-trace');
  const usage = stats.usage;
  details.append(node('summary', '', '分析用时 ' + durationLabel(stats.duration_ms)));
  const panel = node('div', 'execution-panel');
  panel.append(node('p', 'execution-intro', 'Agent 实际执行记录 · ' + stats.model_calls + ' 次模型调用 · ' + stats.tool_calls + ' 次工具调用'));
  const list = node('ol', 'execution-steps');
  // Saved history may already contain actual SQL evidence. Recover its display
  // only when tool attempts and saved results can be matched unambiguously.
  const sqlStarts = stats.steps.filter(s => s.type === 'tool_start' && s.tool === 'run_sql').length;
  const canMatch = sqlStarts === queryResults.length;
  let queryIndex = -1;
  stats.steps.forEach(event => {
    let step = event;
    if (event.type === 'tool_start' && event.tool === 'run_sql') {
      queryIndex++;
      if (canMatch && !event.sql && queryResults[queryIndex]?.sql) step = {...event, sql:queryResults[queryIndex].sql};
    }
    if (event.type === 'tool_end' && event.tool === 'run_sql' && canMatch && event.status === 'success' &&
      !Number.isInteger(event.row_count) && queryResults[queryIndex]?.status === 'success' && Array.isArray(queryResults[queryIndex].rows)) {
      step = {...event,row_count:queryResults[queryIndex].rows.length,rows_truncated:queryResults[queryIndex].truncated};
    }
    appendTraceStep(list, step);
  });
  panel.append(list, node('p', 'execution-usage', usage ? 'Token 用量（供应商返回）：输入 ' + usage.input_tokens + ' · 输出 ' + usage.output_tokens + ' · 合计 ' + usage.total_tokens : 'Token 用量：供应商未完整返回统计，不估算。'));
  details.append(panel);
  return details;
}
function renderTurn(turn) {
  const group = node('article', 'chat-turn');
  group.setAttribute('aria-label', '问答：' + turn.question);
  const assistant = node('div', 'assistant-message');
  const body = node('div', 'assistant-body');
  const heading = node('div', 'assistant-heading');
  heading.append(node('strong', '', 'SQL Analyst Agent'), node('time', 'turn-time', formatTime(turn.created_at)));
  const answer = node('div', 'answer-content');
  const charts = node('div', 'query-charts');
  const generic = true;
  const session = turn.session_id || chatState.active?.session_id;
  const exporter = window.SalesExports;
  const download = async task => {
    try { await task(); }
    catch(error) { messageError('导出失败：'+error.message); }
  };
  const count = renderDataCharts(charts, turn.query_results, generic, exporter
    ? (spec,format,index) => download(() => exporter.chartExport(turn,spec,format,index,generic,chatState.fieldUnits)) : null, chatState.fieldUnits, turn.question);
  renderAnswer(answer, turn.answer, count > 0, exporter && session
    ? (index,rows) => download(() => exporter.aiTableExport(session,turn,index,rows)) : null);
  const results = node('div', 'database-results');
  renderQueryResults(results, turn.query_results, true, exporter && session
    ? (index,query) => download(() => exporter.csvExport(session,turn,index,query)) : null);
  const sql = node('div', 'turn-sql');
  renderSql(sql, turn.query_results, turn.sql);
  const actions = node('div', 'turn-actions');
  let copyTimer = null;
  const copy = actionButton('复制回答', 'copy', async () => {
    try {
      await (typeof copyTextSafe === 'function'
        ? copyTextSafe(stripModelGeneratedSvg(turn.answer))
        : navigator.clipboard.writeText(stripModelGeneratedSvg(turn.answer)));
      const labelNode = Array.from(copy.children || []).find(child => child && child.className === 'turn-action-label');
      if (labelNode) labelNode.textContent = '已复制';
      if (typeof copy.classList?.add === 'function') copy.classList.add('copied');
      if (copyTimer) clearTimeout(copyTimer);
      copyTimer = setTimeout(() => {
        if (labelNode) labelNode.textContent = '复制回答';
        if (typeof copy.classList?.remove === 'function') copy.classList.remove('copied');
        copyTimer = null;
      }, 1500);
    }
    catch (_) { messageError('复制失败，请手动选择回答文本。'); }
  });
  const remove = actionButton('删除问答', 'trash', () => deleteTurn(turn.id, remove));
  copy.disabled = remove.disabled = chatState.busy;
  actions.append(copy, remove);
  if (exporter && session) {
    const menu = node('details','turn-export-menu');
    const summary = node('summary','turn-export-trigger','导出');
    const options = node('div','turn-export-options');
    for (const [format,label] of [['html','HTML 报告（可另存 PDF）'],['md','Markdown 报告']]) {
      const button = node('button','turn-export-option',label);
      button.type = 'button';
      button.addEventListener('click', () => {
        menu.open = false;
        download(() => exporter.reportExport(session,turn,format,generic,chatState.fieldUnits));
      });
      options.append(button);
    }
    menu.append(summary,options);
    actions.append(menu);
  }
  body.append(heading);
  const trace = traceDetails(turn.run_stats, turn.query_results || []);
  if (trace) body.append(trace);
  const warning = node('div', 'evidence-warning');
  renderEvidenceWarning(warning, turn.query_results);
  body.append(warning, answer, charts, results, sql, actions);
  assistant.append(brandAvatar(), body);
  group.append(renderUser(turn.question), assistant);
  return group;
}
function renderTranscript() {
  byId('chat-empty').hidden = chatState.turns.length > 0;
  byId('messages').replaceChildren(...chatState.turns.map(renderTurn));
  renderHeader();
}
async function applySession(session, scrollBehavior = 'bottom') {
  chatState.active = session;
  if (session) chatState.sourceId = session.source_id || '';
  else if (!chatState.sources.some(s => s.id === chatState.sourceId && !s.archived)) {
    chatState.sourceId = chatState.sources.find(s => !s.archived)?.id || '';
  }
  await loadSourceUnits(chatState.sourceId);
  chatState.turns = session?.turns || [];
  chatState.total = session?.turn_count || 0;
  chatState.nextBefore = session?.next_before_id ?? null;
  byId('question').value = '';
  resizeComposer();
  messageError(session && session.source_deleted
    ? '原数据源已永久删除。历史会话仍可查看和导出，但不能继续分析。'
    : session && !chatState.sources.some(s => s.id === session.source_id)
      ? '此会话绑定的数据源已停用或不可用。历史内容仍可查看；请导入自己的数据并新建分析。'
      : '');
  remember();
  renderSidebar();
  const pinnedBeforeRender = scrollBehavior === 'if-near-bottom'
    ? isNearBottom(byId('chat-scroll'))
    : false;
  renderTranscript();
  if (scrollBehavior === 'bottom' || (scrollBehavior === 'if-near-bottom' && pinnedBeforeRender)) {
    scrollBottom(true);
  }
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
    await applySession(data);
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
    const params = new URLSearchParams(location.search);
    const requested = params.get('source');
    const prompt = params.get('prompt');
    if (requested) {
      if (chatState.sources.some(s => s.id === requested && !s.archived)) {
        chatState.sourceId = requested;
        await applySession(null);
        openAnalysis();
        if (prompt) {
          byId('question').value = prompt;
          resizeComposer();
          byId('question').focus();
        }
        history.replaceState(null,'',location.pathname + location.hash);
        return;
      }
      showNotice('所选数据源不可用，请在数据源管理中重新选择。');
    } else if (prompt) {
      await applySession(null);
      openAnalysis();
      byId('question').value = prompt;
      resizeComposer();
      byId('question').focus();
      history.replaceState(null,'',location.pathname + location.hash);
      return;
    }
    let saved = null;
    try { saved = localStorage.getItem(storageKey); } catch (_) {}
    const matched = chatState.sessions.find(s => s.session_id === saved);
    if (matched) await applySession(await request('/api/conversations/' + encodeURIComponent(saved)));
    else await applySession(null);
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
  if (!ok) { await applySession(null); return; }
  const exists = chatState.sessions.some(s => s.session_id === sessionId);
  await applySession(exists ? await request('/api/conversations/' + encodeURIComponent(sessionId)) : null);
}
async function deleteTurn(id, trigger = null) {
  if (chatState.busy || !chatState.active) return;
  const sessionId = chatState.active.session_id;
  const ok = window.showConfirmDialog
    ? await window.showConfirmDialog({
        title: '删除问答',
        message: '确定删除这轮问答？它也将从后续上下文中移除。',
        confirmText: '确认删除',
        trigger
      })
    : window.confirm('确定删除这轮问答？它也将从后续上下文中移除。');
  if (!ok || chatState.busy || chatState.active?.session_id !== sessionId) return;
  setBusy(true);
  try {
    await request('/api/history/' + id, {method:'DELETE'});
    await refreshAfterDeletion(sessionId);
  } catch (error) { messageError('删除问答失败：' + error.message); }
  finally { setBusy(false); }
}
async function deleteSession() {
  if (chatState.busy || !chatState.active) return;
  const sessionId = chatState.active.session_id;
  const actionsMenu = byId('chat-actions');
  if (actionsMenu) actionsMenu.open = false;
  const trigger = actionsMenu?.querySelector?.('summary') || null;
  const ok = window.showConfirmDialog
    ? await window.showConfirmDialog({
        title: '删除整个会话',
        message: '确定删除整个会话及其中所有查询记录？删除后无法恢复。',
        confirmText: '确认删除',
        trigger
      })
    : window.confirm('确定删除整个会话及其中所有查询记录？删除后无法恢复。');
  if (!ok || chatState.busy || chatState.active?.session_id !== sessionId) return;
  setBusy(true);
  try {
    await request('/api/conversations/' + encodeURIComponent(sessionId), {method:'DELETE'});
    await applySession(null);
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
  body.append(node('strong', 'assistant-heading', 'SQL Analyst Agent'));
  const elapsed = node('span', 'pending-time', '00:00');
  const details = node('details', 'execution-trace live-trace');
  const summary = node('summary');
  summary.append(node('span', 'pending-dots'), node('span', '', '分析中 · '), elapsed);
  const panel = node('div', 'execution-panel');
  const label = node('p', 'execution-intro', '正在连接分析服务');
  label.setAttribute('role', 'status');
  const steps = node('ol', 'execution-steps');
  panel.append(label, steps);
  details.append(summary, panel);
  const preview = node('div', 'stream-preview answer-content');
  preview.hidden = true;
  const caption = node('div', 'stream-caption', '模型输出中');
  caption.hidden = true;
  body.append(details, caption, preview);
  assistant.append(brandAvatar(), body);
  group.append(renderUser(question), assistant);
  return {group, elapsed, label, steps, preview, caption, details, text:'', renderScheduled:false};
}
let activeRun = null;
async function stopGeneration() {
  if (!activeRun || activeRun.stopping) return;
  const run = activeRun;
  run.stopping = true;
  byId('stop-answer').disabled = true;
  byId('stop-answer').textContent = '正在停止…';
  if (run.id) await requestStop(run);
}
async function requestStop(run) {
  try {
    await request('/api/query/stream/' + encodeURIComponent(run.id) + '/cancel',
      {method:'POST', headers:{'Content-Type':'application/json'}, body:'{}'});
  } catch (error) {
    if (activeRun === run) {
      run.stopping = false;
      byId('stop-answer').disabled = false;
      byId('stop-answer').textContent = '■ 停止生成';
      messageError('停止请求失败：' + error.message);
    }
  }
}
async function streamQuestion(payload, pending, run) {
  const response = await fetch('/api/query/stream', {method:'POST', headers:{'Content-Type':'application/json'}, body:JSON.stringify(payload)});
  if (!response.ok) {
    const error = await response.json().catch(() => ({}));
    throw new Error(typeof error.detail === 'string' ? error.detail : '请求失败 (' + response.status + ')');
  }
  if (!response.body) throw new Error('浏览器不支持流式响应');
  const reader = response.body.getReader();
  const decoder = new TextDecoder();
  let buffer = '';
  try {
    while (true) {
      const {value, done} = await reader.read();
      if (done) break;
      buffer += decoder.decode(value, {stream:true});
      let end;
      while ((end = buffer.indexOf('\n\n')) !== -1) {
        const frame = buffer.slice(0,end);
        buffer = buffer.slice(end+2);
        if (!frame.startsWith('data:')) continue;
        const event = JSON.parse(frame.slice(5));
        if (event.type === 'started') {
          run.id = event.run_id;
          if (run.stopping) await requestStop(run);
        } else if (event.type === 'finished') {
          return event.result;
        } else if (event.type === 'cancelled') {
          const error = new Error('已停止生成');
          error.stopped = true;
          throw error;
        } else if (event.type === 'error') {
          throw new Error(event.detail || '分析失败');
        } else if (event.type === 'delta') {
          const panel = byId('chat-scroll');
          const wasHidden = pending.preview.hidden;
          const pinnedBeforeReveal = wasHidden ? isNearBottom(panel) : false;
          pending.preview.hidden = pending.caption.hidden = false;
          if (wasHidden && pinnedBeforeReveal) scrollBottom(true);
          pending.label.textContent = '正在接收模型输出';
          pending.text += event.text;
          if (!pending.renderScheduled) {
            pending.renderScheduled = true;
            requestAnimationFrame(() => {
              pending.renderScheduled = false;
              const pinned = isNearBottom(byId('chat-scroll'));
              if (!pending.preview.hidden) renderAnswer(pending.preview, pending.text);
              if (pinned) scrollBottom(true);
            });
          }
        } else {
          const pinned = isNearBottom(byId('chat-scroll'));
          const label = stepLabel(event);
          if (label) {
            appendTraceStep(pending.steps, event);
            pending.label.textContent = label;
          }
          if (event.type === 'model_start' || event.type === 'tool_start' || (event.type === 'model_end' && event.has_tools)) {
            pending.text = '';
            pending.preview.textContent = '';
            pending.preview.hidden = pending.caption.hidden = true;
          }
          if (pinned) scrollBottom(true);
        }
      }
    }
    throw new Error('执行连接提前结束，请检查历史记录后重试');
  } finally {
    await reader.cancel().catch(() => {});
  }
}
async function submitQuestion(event) {
  event.preventDefault();
  if (chatState.busy || window.modelSwitchInProgress) return;
  const input = byId('question');
  const question = input.value.trim();
  if (!question) { input.focus(); return; }
  const selectedSource = chatState.sources.find(s => s.id === chatState.sourceId);
  const sourceUsable = chatState.active ? Boolean(selectedSource) : Boolean(selectedSource && !selectedSource.archived);
  if (!sourceUsable) {
    messageError('请先导入并选择一个可用的数据源，再开始分析。');
    return;
  }
  const sessionId = chatState.active?.session_id || null;
  messageError('');
  byId('chat-empty').hidden = true;
  setBusy(true);
  input.value = '';
  resizeComposer();
  byId('send').hidden = true;
  byId('stop-answer').hidden = false;
  byId('stop-answer').disabled = false;
  byId('stop-answer').textContent = '■ 停止生成';
  const run = {id:null, stopping:false};
  activeRun = run;
  const pending = pendingTurn(question);
  byId('messages').append(pending.group);
  scrollBottom(true);
  const start = performance.now();
  const duration = () => {
    const seconds = Math.floor((performance.now() - start) / 1000);
    return String(Math.floor(seconds / 60)).padStart(2, '0') + ':' + String(seconds % 60).padStart(2, '0');
  };
  const timer = setInterval(() => {pending.elapsed.textContent = duration();}, 250);
  try {
    const result = await streamQuestion({question,session_id:sessionId,source_id:chatState.sourceId,...(window.getSelectedModel?.() || {})}, pending, run);
    byId('stop-answer').disabled = true;
    chatState.active = {...chatState.active, session_id:result.session_id, source_id:chatState.sourceId, source_name:chatState.sources.find(s => s.id === chatState.sourceId)?.name, title:chatState.active?.title || question.replace(/\s+/g,' ').slice(0,48)};
    chatState.turns.push(result);
    chatState.total++;
    remember();
    const pinnedOnFinish = isNearBottom(byId('chat-scroll'));
    const completed = renderTurn(result);
    const completedTrace = completed.querySelector('.execution-trace');
    if (completedTrace) completedTrace.open = pending.details.open;
    pending.group.replaceWith(completed);
    renderHeader();
    renderSidebar();
    if (pinnedOnFinish) scrollBottom(true);
    // Reconcile server metadata; don't lose the answer if the list refresh fails.
    if (await getSessions()) {
      const current = chatState.sessions.find(s => s.session_id === result.session_id);
      if (current) {
        chatState.active.title = current.title;
        if (current.turn_count !== chatState.total) {
          try {
            const refreshed = await request('/api/conversations/' + encodeURIComponent(result.session_id));
            await applySession(refreshed, 'if-near-bottom');
          }
          catch (error) { showNotice('回答已保存，但会话同步失败：' + error.message); }
        } else renderHeader();
      }
    }
  } catch (error) {
    const pinnedOnError = isNearBottom(byId('chat-scroll'));
    pending.group.remove();
    byId('chat-empty').hidden = chatState.turns.length > 0;
    input.value = question;
    resizeComposer();
    const detail = error.stopped ? '已停止生成，未保存不完整的问答' : '分析失败：' + String(error.message || '').replace(/[。.]\s*$/, '');
    messageError(detail + '。输入已保留，可重试。');
    if (pinnedOnError) scrollBottom(true);
  } finally {
    clearInterval(timer);
    setBusy(false);
    activeRun = null;
    byId('stop-answer').hidden = true;
    byId('send').hidden = false;
    byId('send').textContent = '发送';
    input.focus();
  }
}
function bindChat() {
  byId('chat-source').addEventListener('change', async event => {
    if (chatState.active || chatState.busy) return;
    chatState.sourceId = event.target.value;
    setBusy(true);
    try { await loadSourceUnits(chatState.sourceId); }
    finally { setBusy(false); renderHeader(); }
  });
  byId('new-session').addEventListener('click', () => selectSession(null));
  byId('session-search').addEventListener('input', renderSidebar);
  byId('retry-sessions').addEventListener('click', initialize);
  byId('load-earlier').addEventListener('click', loadEarlier);
  byId('delete-session').addEventListener('click', deleteSession);
  byId('open-sidebar').addEventListener('click', () => setDrawer(true));
  byId('sidebar-overlay').addEventListener('click', () => setDrawer(false));
  byId('close-sidebar').addEventListener('click', () => setDrawer(false));
  byId('analysis-link').addEventListener('click', () => setDrawer(false));
  document.addEventListener('keydown', event => {if (event.key === 'Escape') setDrawer(false);});
  byId('query-form').addEventListener('submit', submitQuestion);
  byId('stop-answer').addEventListener('click', stopGeneration);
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
