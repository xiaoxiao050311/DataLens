import { renderMarkdownAnswer, stripModelGeneratedSvg } from '@core/markdown';
import { copyTextSafe, createIcon, createBrandMark, createInspectorTabIcon } from '@components/icons';

function el(tag, className, text) {
  const node = document.createElement(tag);
  if (className) node.className = className;
  if (text !== undefined) node.textContent = text;
  return node;
}

export function formatTime(date) {
  if (!date) return '';
  const parsed = new Date(String(date).replace(' ', 'T') + 'Z');
  return Number.isNaN(parsed.getTime()) ? String(date) : parsed.toLocaleString('zh-CN', { hour12: false });
}

export function describeTurnEvidence(queries) {
  if (!Array.isArray(queries) || !queries.length) {
    return { tone: 'neutral', text: '本轮未执行数据库查询', hasResults: false, hasSql: false };
  }
  const successes = queries.filter((q) => q && q.status === 'success');
  const latest = queries[queries.length - 1];
  const hasTruncated = successes.some((q) => q.truncated);

  if (!successes.length) {
    return {
      tone: 'danger',
      text: `执行 ${queries.length} 条 SQL 查询 · 均未成功，请核对错误`,
      hasResults: false,
      hasSql: true,
    };
  }
  if (latest?.status === 'error') {
    return {
      tone: 'warning',
      text: `执行 ${queries.length} 条 SQL 查询 · 最后一条未成功`,
      hasResults: true,
      hasSql: true,
    };
  }
  if (hasTruncated) {
    return {
      tone: 'warning',
      text: `已执行 ${queries.length} 条 SQL 查询 · 结果已截断（部分数据）`,
      hasResults: true,
      hasSql: true,
    };
  }
  return {
    tone: 'success',
    text: `已执行 ${queries.length} 条 SQL 查询 · 执行成功`,
    hasResults: true,
    hasSql: true,
  };
}

export function liveStageLabel(event) {
  const toolName = event?.tool === 'get_schema' ? '读取表结构' : event?.tool === 'run_sql' ? '执行 SQL 查询' : '工具';
  switch (event?.type) {
    case 'semantic_context_warning':
      return '改用真实 Schema 分析';
    case 'schema_start':
      return '正在连接数据库工具';
    case 'schema_end':
      return '数据库工具已就绪';
    case 'model_start':
      return '正在分析问题';
    case 'model_end':
      return event.has_tools ? `正在${toolName}` : '正在整理结论';
    case 'tool_start':
      return `正在${toolName}`;
    case 'tool_end':
      return event.status === 'success' ? `${toolName}成功` : `${toolName}遇到错误`;
    default:
      return '';
  }
}

export function renderUserBubble(question) {
  const row = el('div', 'user-message');
  row.append(el('p', 'user-bubble', question));
  return row;
}

export function renderCompletedTurn(turn, options = {}) {
  const {
    sessionId,
    evidenceRecord,
    busy = false,
    onOpenInspector,
    onDeleteTurn,
    onCopyError,
  } = options;

  const group = el('article', 'chat-turn');
  group.dataset.turnId = String(turn.id);
  group.setAttribute('aria-label', '问答：' + turn.question);

  const assistant = el('div', 'assistant-message');
  const heading = el('div', 'assistant-heading');
  const brand = el('div', 'assistant-brand');
  brand.append(createBrandMark(), el('span', '', 'DataLens'));
  heading.append(brand, el('time', 'turn-time', formatTime(turn.created_at)));

  const answerEl = el('div', 'answer-content');
  renderMarkdownAnswer(answerEl, turn.answer || '', {
    collapseTablesAsAnchors: true,
    onTableClick: (tableIndex) => {
      onOpenInspector?.(evidenceRecord?.key, 'results', { aiTableIndex: tableIndex });
    },
  });

  // Evidence Artifact Bar (Single Authoritative Evidence Container entry)
  const queries = Array.isArray(turn.query_results) ? turn.query_results : [];
  const summaryInfo = describeTurnEvidence(queries);
  const aiTablesCount = evidenceRecord?.aiTables?.length || 0;
  const hasSqlEntries = queries.length > 0 || (Array.isArray(turn.sql) && turn.sql.length > 0) || Boolean(turn.run_stats?.steps?.length);

  let evidenceBar = null;
  if (hasSqlEntries || aiTablesCount > 0) {
    evidenceBar = el('div', 'evidence-bar');
    const summaryWrap = el('div', 'evidence-summary');
    const statusIconName = summaryInfo.tone === 'danger' || summaryInfo.tone === 'warning' ? 'alert' : 'check-circle';
    const iconEl = createIcon(statusIconName, `ui-icon evidence-summary-icon is-${summaryInfo.tone}`);
    summaryWrap.append(iconEl, el('span', '', summaryInfo.text));

    const pills = el('div', 'evidence-pills');
    const btnResults = el('button', 'pill-btn');
    btnResults.type = 'button';
    btnResults.disabled = !(summaryInfo.hasResults || aiTablesCount > 0);
    btnResults.append(createInspectorTabIcon('results'), el('span', '', '数据结果'));
    btnResults.addEventListener('click', () => onOpenInspector?.(evidenceRecord?.key, 'results'));

    const btnCharts = el('button', 'pill-btn');
    btnCharts.type = 'button';
    btnCharts.disabled = !summaryInfo.hasResults;
    btnCharts.append(createInspectorTabIcon('charts'), el('span', '', '图表'));
    btnCharts.addEventListener('click', () => onOpenInspector?.(evidenceRecord?.key, 'charts'));

    const btnSql = el('button', 'pill-btn');
    btnSql.type = 'button';
    btnSql.disabled = !hasSqlEntries;
    btnSql.append(createInspectorTabIcon('sql'), el('span', '', 'SQL 与执行'));
    btnSql.addEventListener('click', () => onOpenInspector?.(evidenceRecord?.key, 'sql'));

    pills.append(btnResults, btnCharts, btnSql);
    evidenceBar.append(summaryWrap, pills);
  }

  const actions = el('div', 'turn-actions');
  let copyTimer = null;
  const copyBtn = el('button', 'turn-action');
  copyBtn.type = 'button';
  const copyLabel = el('span', 'turn-action-label', '复制回答');
  copyBtn.append(createIcon('copy'), copyLabel);
  copyBtn.addEventListener('click', async () => {
    try {
      await copyTextSafe(stripModelGeneratedSvg(turn.answer || ''));
      copyLabel.textContent = '已复制';
      copyBtn.classList.add('copied');
      if (copyTimer) clearTimeout(copyTimer);
      copyTimer = setTimeout(() => {
        copyLabel.textContent = '复制回答';
        copyBtn.classList.remove('copied');
        copyTimer = null;
      }, 1500);
    } catch (_) {
      onCopyError?.('复制失败，请手动选择回答文本。');
    }
  });

  const deleteBtn = el('button', 'turn-action');
  deleteBtn.type = 'button';
  deleteBtn.append(createIcon('trash'), el('span', 'turn-action-label', '删除问答'));
  deleteBtn.disabled = busy;
  deleteBtn.addEventListener('click', () => onDeleteTurn?.(turn.id, sessionId, deleteBtn));

  actions.append(copyBtn, deleteBtn);

  assistant.append(heading, answerEl);
  if (evidenceBar) assistant.append(evidenceBar);
  assistant.append(actions);
  group.append(renderUserBubble(turn.question || ''), assistant);
  return group;
}

export function createPendingTurn(question, onOpenLiveSql) {
  const group = el('article', 'chat-turn pending-turn');
  const assistant = el('div', 'assistant-message');

  const heading = el('div', 'assistant-heading');
  const brand = el('div', 'assistant-brand');
  brand.append(createBrandMark(), el('span', '', 'DataLens'));
  const elapsed = el('span', 'turn-time', '00:00');
  elapsed.setAttribute('aria-live','off');
  heading.append(brand, elapsed);

  const livePill = el('button', 'live-pill');
  livePill.type = 'button';
  livePill.title = '查看实时 SQL 与执行详情';
  const pulse = el('span', 'live-pulse');
  pulse.setAttribute('aria-hidden','true');
  const stageText = el('span', '', '正在连接分析服务');
  livePill.append(pulse, stageText, createIcon('chevron-right'));
  livePill.addEventListener('click', () => onOpenLiveSql?.());

  const preview = el('div', 'answer-content stream-preview');
  preview.hidden = true;
  preview.setAttribute('aria-live','off');

  assistant.append(heading, livePill, preview);
  group.append(renderUserBubble(question), assistant);

  return {
    group,
    elapsed,
    livePill,
    stageText,
    preview,
    text: '',
    renderScheduled: false,
    renderFrame: null,
    setStage(label) {
      if (stageText.textContent !== label) stageText.textContent = label;
    },
    updatePreview() {
      renderMarkdownAnswer(preview, this.text, { collapseTablesAsAnchors: true });
    },
  };
}
