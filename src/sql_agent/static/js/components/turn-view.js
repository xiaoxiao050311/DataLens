import { formatEvidenceReferences, renderMarkdownAnswer, stripModelGeneratedSvg } from '@core/markdown';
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

export function tokenUsageLabel(usage, { total = false } = {}) {
  const n = (value) => Number.isInteger(value) && value >= 0 ? value.toLocaleString('zh-CN') : null;
  const [input, output, all] = [n(usage?.input_tokens), n(usage?.output_tokens), n(usage?.total_tokens)];
  const fields = [
    input !== null ? '输入 ' + input : null,
    output !== null ? '输出 ' + output : null,
    (total || (input === null && output === null)) && all !== null ? '合计 ' + all : null,
  ].filter(Boolean);
  return fields.length ? fields.join(' · ') + ' Token' : '';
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
      return '正在理解消息';
    case 'model_end':
      return event.has_tools ? `正在${toolName}` : '正在准备回复';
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

const PLAN_STATUSES = Object.freeze({
  pending: '未开始', running: '进行中', completed: '已完成', paused: '已暂停',
});
const PLAN_STEP_IDS = new Set(['scope', 'evidence', 'summary']);

function analysisPlanView(plan, { partial = false } = {}) {
  if (!plan || !['running', 'completed', 'paused'].includes(plan.status) ||
      !Array.isArray(plan.steps) || plan.steps.length !== PLAN_STEP_IDS.size) return null;
  const seen = new Set();
  const steps = [];
  for (const step of plan.steps) {
    if (!PLAN_STEP_IDS.has(step?.id) || seen.has(step.id) || !Object.hasOwn(PLAN_STATUSES, step.status) ||
        typeof step.title !== 'string' || !step.title.trim()) return null;
    seen.add(step.id);
    steps.push({
      id: step.id,
      title: step.title.trim().slice(0, 48),
      status: (partial || plan.status === 'paused') && step.status === 'running' ? 'paused' : step.status,
    });
  }
  return {status: partial ? 'paused' : plan.status, steps};
}

function renderAnalysisPlan(plan, { live = false } = {}) {
  const panel = el('section', 'analysis-plan');
  panel.setAttribute('aria-label', '分析计划');
  panel.dataset.status = plan.status;
  const title = el('p', 'analysis-plan-title', plan.status === 'paused' ? '分析计划 · 已暂停' : '分析计划');
  const list = el('ol', 'analysis-plan-steps');
  for (const { id, title, status } of plan.steps) {
    const row = el('li', 'analysis-plan-step');
    row.dataset.step = id;
    row.dataset.status = status;
    row.append(el('span', 'analysis-plan-label', title), el('span', 'analysis-plan-status', PLAN_STATUSES[status]));
    list.append(row);
  }
  panel.append(title, list);
  if (live && plan.status === 'running') {
    panel.append(el('p', 'analysis-plan-hint', '要调整方向，可停止生成后修改问题。'));
  }
  return panel;
}


function renderAppliedBasis(basis) {
  if (!basis) return null;
  const filters = Array.isArray(basis.filters) ? basis.filters : [];
  const rules = Array.isArray(basis.rules) && !basis.temporary ? basis.rules : [];
  if (!filters.length && !rules.length && !basis.temporary) return null;
  const block = el(rules.length ? 'details' : 'div', 'applied-basis');
  const line = el(rules.length ? 'summary' : 'div', 'applied-basis-line');
  line.append(el('span', 'applied-basis-label', filters.length ? '查询口径' : '分析口径'));
  if (filters.length) line.append(el('span', 'applied-basis-filters', filters.join(' · ')));
  if (basis.temporary) line.append(el('span', 'applied-basis-temporary', '仅本轮'));
  block.append(line);
  if (rules.length) {
    block.append(el('p', 'applied-basis-caption', '已提供给模型的会话口径'));
    const list = el('ul', 'applied-basis-rules');
    for (const rule of rules) list.append(el('li', '', rule));
    block.append(list);
  }
  return block;
}

export function renderCompletedTurn(turn, options = {}) {
  const {
    sessionId,
    evidenceRecord,
    busy = false,
    onOpenInspector,
    onOpenHistoricalEvidence,
    onDeleteTurn,
    onResumeSummary,
    onCopyError,
  } = options;

  const group = el('article', 'chat-turn');
  group.dataset.turnId = String(turn.id);
  group.setAttribute('aria-label', '问答：' + turn.question);

  const assistant = el('div', 'assistant-message');
  const heading = el('div', 'assistant-heading');
  const brand = el('div', 'assistant-brand');
  brand.append(createBrandMark(), el('span', '', 'DataLens'));
  const metadata = el('div', 'turn-metadata');
  const stats = turn.run_stats;
  const usage = tokenUsageLabel(stats?.usage);
  metadata.append(el('span', 'turn-time', usage || (
    stats?.partial_usage ? 'Token 部分统计' : stats?.model_calls ? 'Token 未返回' : 'Token 未记录'
  )));
  if (onOpenInspector && evidenceRecord?.key) {
    const contextButton = el('button', 'turn-context-btn', '上下文');
    contextButton.type = 'button';
    contextButton.setAttribute('aria-label', '查看本轮模型上下文');
    contextButton.addEventListener('click', () => {
      onOpenInspector(evidenceRecord.key, 'sql', { trigger: contextButton, focusContext: true });
    });
    metadata.append(contextButton);
  }
  metadata.append(el('time', 'turn-time', formatTime(turn.created_at)));
  heading.append(brand, metadata);

  const previous = stats?.historical_evidence;
  const historicalQueries = Number.isSafeInteger(previous?.turn_id) &&
    previous.turn_id > 0 && Array.isArray(previous.queries)
      ? new Set(previous.queries.filter(n => Number.isSafeInteger(n) && n > 0))
      : new Set();
  const citedHistorical = new Set();
  const makeHistoricalLink = (number) => {
    const button = el('button', 'answer-query-citation', '原查询 ' + number);
    button.type = 'button';
    button.setAttribute('aria-label', `查看历史查询 ${number} 的原始结果`);
    button.addEventListener('click', () => onOpenHistoricalEvidence(previous.turn_id, number, button));
    return button;
  };

  const answerEl = el('div', 'answer-content');
  renderMarkdownAnswer(answerEl, turn.answer || '', {
    collapseTablesAsAnchors: true,
    queryCitation: (number, kind) => {
      if (kind === 'history-query') {
        if (!onOpenHistoricalEvidence || !historicalQueries.has(number)) return null;
        citedHistorical.add(number);
        return makeHistoricalLink(number);
      }
      if (previous || !onOpenInspector || !evidenceRecord?.key) return null;
      const queryRawIndex = number - 1;
      const entry = evidenceRecord.successfulQueries?.find(({ rawIndex }) => rawIndex === queryRawIndex);
      if (!entry) return null;
      const partial = entry.query.truncated;
      const button = el('button', 'answer-query-citation', `查询 ${number}` + (partial ? '（部分）' : ''));
      button.type = 'button';
      button.setAttribute('aria-label', `查看查询 ${number} 的原始结果` + (partial ? '（仅部分数据）' : ''));
      button.addEventListener('click', () => {
        onOpenInspector(evidenceRecord.key, 'results', { queryRawIndex, trigger: button });
      });
      return button;
    },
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
      const current = new Set(previous ? [] : (evidenceRecord?.successfulQueries ?? [])
        .map(({ rawIndex }) => rawIndex + 1));
      await copyTextSafe(formatEvidenceReferences(stripModelGeneratedSvg(turn.answer || ''), {
        current, historical: historicalQueries,
      }));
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

  if (turn.run_stats?.partial_analysis?.status === 'incomplete' && onResumeSummary) {
    const resumeBtn = el('button', 'turn-action');
    resumeBtn.type = 'button';
    resumeBtn.disabled = busy;
    resumeBtn.append(el('span', 'turn-action-label', '继续总结'));
    resumeBtn.addEventListener('click', () => onResumeSummary(turn.id, sessionId, resumeBtn));
    actions.append(resumeBtn);
  }
  actions.append(copyBtn, deleteBtn);

  const plan = analysisPlanView(stats?.analysis_plan, { partial: stats?.partial_analysis?.status === 'incomplete' });
  assistant.append(heading);
  const basis = renderAppliedBasis(stats?.applied_basis);
  if (basis) assistant.append(basis);
  if (plan) assistant.append(renderAnalysisPlan(plan));
  assistant.append(answerEl);
  const uncited = [...historicalQueries].filter(number => !citedHistorical.has(number));
  if (onOpenHistoricalEvidence && uncited.length) {
    const links = el('div', 'evidence-pills');
    links.append(...uncited.map(makeHistoricalLink));
    assistant.append(links);
  }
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
  const stageText = el('span', '', '正在连接模型');
  livePill.append(pulse, stageText, createIcon('chevron-right'));
  livePill.addEventListener('click', () => onOpenLiveSql?.());

  const preview = el('div', 'answer-content stream-preview');
  preview.hidden = true;
  preview.setAttribute('aria-live','off');

  let planPanel = null;
  let planKey = '';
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
    setPlan(payload) {
      const plan = analysisPlanView(payload);
      if (!plan) return false;
      const key = JSON.stringify(plan);
      if (planKey === key) return true;
      planKey = key;
      const rendered = renderAnalysisPlan(plan, { live: true });
      if (planPanel) {
        planPanel.dataset.status = rendered.dataset.status;
        planPanel.replaceChildren(...rendered.children);
      } else {
        planPanel = rendered;
        planPanel.setAttribute('aria-live', 'polite');
        assistant.insertBefore(planPanel, preview);
      }
      return true;
    },
    updatePreview() {
      renderMarkdownAnswer(preview, this.text, { collapseTablesAsAnchors: true });
    },
  };
}
