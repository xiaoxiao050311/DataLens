import { tokenUsageLabel } from '@components/turn-view';
import { copyTextSafe, createIcon, createInspectorTabIcon } from '@components/icons';
import {
  exportAiTableXlsxFile,
  exportChartFile,
  exportQueryCsvFile,
  exportTurnReportFile,
  renderChartsInto,
} from '@core/charts-adapter';

function el(tag, className, text) {
  const node = document.createElement(tag);
  if (className) node.className = className;
  if (text !== undefined) node.textContent = text;
  return node;
}

const queryErrorLabels = {
  POLICY_DENIED: '安全策略拦截', QUERY_INVALID: 'SQL 语句错误', RESOURCE_LIMIT: '资源限制',
  TIMEOUT: '执行超时', DB_UNAVAILABLE: '数据库不可用', DB_BUSY: '数据库繁忙',
  TOOL_UNAVAILABLE: '查询工具不可用', INVALID_TOOL_RESPONSE: '工具响应无效',
  NON_RETRYABLE: '不可重试，已跳过', RETRY_BUDGET: '重试次数已达上限',
  TOOL_BUDGET: '工具调用次数已达上限', UNKNOWN_TOOL: '未知工具', INVALID_ARGUMENTS: '工具参数不正确',
  SCHEMA_REQUIRED: '需先读取数据结构', SCHEMA_UNAVAILABLE: '数据结构不可用',
};

function queryErrorLabel(code) {
  return Object.hasOwn(queryErrorLabels, code) ? queryErrorLabels[code] : '查询失败';
}

function truncationLabel(reason) {
  return reason === 'byte_limit' ? '结果体积达到限制' : reason === 'row_limit' ? '返回行数达到限制' : '结果已截断';
}

function durationLabel(ms) {
  if (!Number.isFinite(ms)) return '—';
  return (ms / 1000).toFixed(2) + ' 秒';
}

function stepLabel(event) {
  const tool = event.tool === 'get_schema' ? '读取数据库结构' : event.tool === 'run_sql' ? '执行 SQL 查询' : '工具';
  const duration = Number.isFinite(event.duration_ms) ? ' · ' + durationLabel(event.duration_ms) : '';
  switch (event.type) {
    case 'semantic_context_warning': return '字段语义暂不可用，改用真实 Schema 分析';
    case 'schema_start': return '连接数据库工具';
    case 'schema_end': return '数据库工具已就绪' + duration;
    case 'model_start': return '模型开始处理本轮输入';
    case 'model_end': {
      const req = Array.isArray(event.tools_requested)
        ? event.tools_requested.map((t) => (t === 'get_schema' ? '读取结构' : '执行 SQL')).join('、')
        : '';
      return (event.has_tools ? '模型请求' + (req || '调用工具') : '模型返回回答') + duration;
    }
    case 'tool_start': return '调用工具：' + tool;
    case 'tool_skipped': return tool + ' · ' + queryErrorLabel(event.error_code);
    case 'tool_end':
      return tool + (event.status === 'success' ? '成功' : ' · ' + queryErrorLabel(event.error_code))
        + (Number.isInteger(event.row_count) ? ' · 返回 ' + event.row_count + ' 行' : '')
        + (event.rows_truncated ? '（已截断）' : '') + duration;
    default: return '';
  }
}

export class InspectorPanel {
  constructor(panelEl, resizerEl, backdropEl, options = {}) {
    this.panel = panelEl;
    this.resizer = resizerEl;
    this.backdrop = backdropEl;
    this.store = options.store;
    this.callbacks = options;
    this.fieldUnits = {};
    this.scrollTargetAiTable = null;
    this.openExportMenu = null;
    this.chartResizeObserver = null;
    this.lastObservedWidth = 0;

    this._buildDom();
    this._bindEvents();
  }

  _buildDom() {
    this.panel.replaceChildren();

    // Header
    const header = el('div', 'inspector-header');
    const nav = el('div', 'inspector-turn-nav');

    this.prevBtn = el('button', 'icon-btn');
    this.prevBtn.id = 'inspector-prev-turn';
    this.prevBtn.type = 'button';
    this.prevBtn.title = '上一轮';
    this.prevBtn.setAttribute('aria-label', '上一轮');
    this.prevBtn.append(createIcon('chevron-left'));
    this.prevBtn.addEventListener('click', () => {
      if (this.store.stepTurn(-1)) this.render();
    });

    this.turnLabel = el('span', 'inspector-turn-label', '第 1 / 1 轮');
    this.turnLabel.id = 'inspector-turn-label';

    this.nextBtn = el('button', 'icon-btn');
    this.nextBtn.id = 'inspector-next-turn';
    this.nextBtn.type = 'button';
    this.nextBtn.title = '下一轮';
    this.nextBtn.setAttribute('aria-label', '下一轮');
    this.nextBtn.append(createIcon('chevron-right'));
    this.nextBtn.addEventListener('click', () => {
      if (this.store.stepTurn(1)) this.render();
    });

    nav.append(this.prevBtn, this.turnLabel, this.nextBtn);

    const headerRight = el('div', 'inspector-header-right');

    this.exportBtn = el('button', 'pill-btn');
    this.exportBtn.id = 'inspector-export-btn';
    this.exportBtn.type = 'button';
    this.exportBtn.append(createIcon('download'), el('span', '', '导出报告'));
    this.exportBtn.addEventListener('click', (event) => {
      event.stopPropagation();
      this._toggleExportMenu();
    });

    this.closeBtn = el('button', 'icon-btn');
    this.closeBtn.id = 'inspector-close';
    this.closeBtn.type = 'button';
    this.closeBtn.title = '关闭分析面板';
    this.closeBtn.setAttribute('aria-label', '关闭分析面板');
    this.closeBtn.append(createIcon('close'));
    this.closeBtn.addEventListener('click', () => this.callbacks.onClose?.());

    headerRight.append(this.exportBtn, this.closeBtn);
    header.append(nav, headerRight);

    // Passive Banner (Anti-Focus-Stealing)
    this.banner = el('div', 'inspector-banner');
    this.banner.hidden = true;
    const bannerMsg = el('span', '', '新分析已完成，点击查看最新结果');
    const bannerBtn = el('button', 'pill-btn');
    bannerBtn.type = 'button';
    bannerBtn.textContent = '查看最新';
    bannerBtn.addEventListener('click', () => {
      if (this.store.completedBannerKey) {
        this.store.selectKey(this.store.completedBannerKey);
        this.render();
      }
    });
    this.banner.append(bannerMsg, bannerBtn);

    // 3 Tabs
    const tabs = el('div', 'inspector-tabs');
    tabs.setAttribute('role', 'tablist');
    this.tabButtons = {};
    for (const [key, label] of [
      ['results', '数据结果'],
      ['charts', '图表视图'],
      ['sql', 'SQL 与执行'],
    ]) {
      const btn = el('button', 'inspector-tab');
      btn.type = 'button';
      btn.dataset.tab = key;
      btn.setAttribute('role', 'tab');
      btn.append(createInspectorTabIcon(key), el('span', '', label));
      btn.addEventListener('click', () => {
        this.store.activeTab = key;
        this.render();
      });
      this.tabButtons[key] = btn;
      tabs.append(btn);
    }

    // Body
    this.body = el('div', 'inspector-body');
    this.panel.append(header, this.banner, tabs, this.body);
  }

  _bindEvents() {
    this.backdrop?.addEventListener('click', () => this.callbacks.onClose?.());
    document.addEventListener('pointerdown', (event) => {
      if (this.openExportMenu && !this.openExportMenu.contains(event.target) && event.target !== this.exportBtn) {
        this._closeExportMenu();
      }
    });

    // A captured pointer owns the resize. At most one layout update per frame.
    const splitter = this.resizer;
    let pointerId = null;
    let frame = null;
    let pendingWidth = null;
    const flush = () => {
      frame = null;
      if (pendingWidth === null) return;
      const width = pendingWidth;
      pendingWidth = null;
      this.callbacks.onResize?.(width);
    };
    const finish = (commit = true) => {
      if (pointerId === null) return;
      const id = pointerId;
      pointerId = null;
      if (frame !== null) cancelAnimationFrame(frame);
      frame = null;
      if (commit) flush();
      pendingWidth = null;
      splitter.classList.remove('is-dragging');
      if (splitter.hasPointerCapture?.(id)) splitter.releasePointerCapture(id);
      this.callbacks.onResizeEnd?.();
    };
    this.stopResize = () => finish(false);
    splitter?.addEventListener('pointerdown', (event) => {
      if (pointerId !== null || event.button !== 0 || splitter.hidden) return;
      pointerId = event.pointerId;
      splitter.classList.add('is-dragging');
      splitter.setPointerCapture?.(pointerId);
      splitter.focus({preventScroll:true});
      event.preventDefault();
    });
    window.addEventListener('pointermove', (event) => {
      if (pointerId !== event.pointerId) return;
      pendingWidth = window.innerWidth - event.clientX;
      if (frame === null) frame = requestAnimationFrame(flush);
    });
    window.addEventListener('pointerup', (event) => {
      if (pointerId !== event.pointerId) return;
      pendingWidth = window.innerWidth - event.clientX;
      finish();
    });
    window.addEventListener('pointercancel', (event) => {
      if (pointerId === event.pointerId) finish(false);
    });
    splitter?.addEventListener('lostpointercapture', (event) => {
      if (pointerId === event.pointerId) finish(false);
    });
    window.addEventListener('blur', () => finish(false));
    splitter?.addEventListener('keydown', (event) => {
      if (splitter.hidden || pointerId !== null) return;
      const current = Number(splitter.getAttribute('aria-valuenow'));
      const min = Number(splitter.getAttribute('aria-valuemin'));
      const max = Number(splitter.getAttribute('aria-valuemax'));
      const step = event.shiftKey ? 48 : 16;
      const target = {ArrowLeft:current+step,ArrowRight:current-step,Home:min,End:max}[event.key];
      if (target === undefined) return;
      event.preventDefault();
      this.callbacks.onResize?.(Math.max(min,Math.min(max,target)));
      this.callbacks.onResizeEnd?.();
    });

    if (typeof ResizeObserver === 'function') {
      this.chartResizeObserver = new ResizeObserver((entries) => {
        if (this.panel.hidden || this.store.activeTab !== 'charts' || this.resizer?.classList.contains('is-dragging')) return;
        const w = Math.round(entries[0]?.contentRect?.width || 0);
        if (w <= 0) return;
        if (this.lastObservedWidth === 0) {
          this.lastObservedWidth = w;
          return;
        }
        if (Math.abs(w - this.lastObservedWidth) >= 24) {
          this.lastObservedWidth = w;
          this.render();
        }
      });
      this.chartResizeObserver.observe(this.panel);
    }
  }

  _closeExportMenu() {
    if (this.openExportMenu) {
      this.openExportMenu.remove();
      this.openExportMenu = null;
    }
  }

  _toggleExportMenu() {
    if (this.openExportMenu) {
      this._closeExportMenu();
      return;
    }
    const rec = this.store.getCurrent();
    if (!rec || rec.isLive || !rec.sessionId) return;

    const menu = el('div', 'floating-menu');
    for (const [fmt, label] of [['html', 'HTML 报告（可另存 PDF）'], ['md', 'Markdown 报告']]) {
      const btn = el('button', 'floating-menu-item', label);
      btn.type = 'button';
      btn.addEventListener('click', async () => {
        this._closeExportMenu();
        try {
          await exportTurnReportFile(rec.sessionId, rec.turn, fmt, this.fieldUnits);
        } catch (error) {
          this.callbacks.onError?.('导出失败：' + error.message);
        }
      });
      menu.append(btn);
    }
    document.body.append(menu);
    const rect = this.exportBtn.getBoundingClientRect();
    const menuRect = menu.getBoundingClientRect();
    menu.style.left = `${Math.max(8, rect.right - menuRect.width)}px`;
    menu.style.top = `${rect.bottom + 4}px`;
    this.openExportMenu = menu;
  }

  setFieldUnits(units) {
    this.fieldUnits = units || {};
  }

  setVisible(open, { mode = 'docked', width = 520, maxWidth = width } = {}) {
    this.panel.hidden = !open;
    if (!open || mode === 'sheet') this.stopResize?.();
    if (this.resizer) {
      this.resizer.hidden = !open || mode === 'sheet';
      this.resizer.tabIndex = this.resizer.hidden ? -1 : 0;
      this.resizer.setAttribute('aria-controls', this.panel.id);
      this.resizer.setAttribute('aria-valuemin', '420');
      this.resizer.setAttribute('aria-valuemax', String(Math.round(maxWidth)));
      this.resizer.setAttribute('aria-valuenow', String(Math.round(width)));
    }
    if (open && mode === 'docked') {
      this.panel.style.width = `${width}px`;
    } else if (mode === 'sheet') {
      this.panel.style.width = '';
    }
  }

  focusCloseButton() {
    this.closeBtn.focus();
  }

  scrollToAiTable(tableIndex) {
    this.scrollTargetAiTable = tableIndex;
  }

  refreshChrome() {
    const rec = this.store.getCurrent();
    const pos = this.store.getPosition();
    this.prevBtn.disabled = !pos.hasPrev;
    this.nextBtn.disabled = !pos.hasNext;
    this.turnLabel.textContent = pos.total > 0 ? `第 ${pos.index + 1} / ${pos.total} 轮` : '暂无轮次';
    this.exportBtn.disabled = !rec || rec.isLive || !rec.sessionId;
    this.banner.hidden = !this.store.completedBannerKey;
  }

  render() {
    this._closeExportMenu();
    this.refreshChrome();
    const rec = this.store.getCurrent();

    for (const [key, btn] of Object.entries(this.tabButtons)) {
      btn.setAttribute('aria-selected', String(this.store.activeTab === key));
    }

    this.body.replaceChildren();
    if (!rec) {
      this.body.append(el('p', 'inspector-note', '选择一轮对话，或发起提问以查看数据库只读结果、图表与 SQL 执行过程。'));
      return;
    }

    if (this.store.activeTab === 'results') {
      this._renderResultsTab(rec);
    } else if (this.store.activeTab === 'charts') {
      this._renderChartsTab(rec);
    } else {
      this._renderSqlTab(rec);
    }
  }

  _renderResultsTab(rec) {
    if (rec.isLive) {
      const box = el('div', 'inspector-section');
      box.append(
        el('p', 'inspector-note', '查询正在执行中，完成后将在此展示数据库真实只读结果。'),
        (() => {
          const btn = el('button', 'pill-btn', '查看实时 SQL 与执行');
          btn.type = 'button';
          btn.addEventListener('click', () => {
            this.store.activeTab = 'sql';
            this.render();
          });
          return btn;
        })()
      );
      this.body.append(box);
      return;
    }

    // 1. Database Raw Results
    const dbSection = el('section', 'inspector-section');
    const dbHead = el('div', 'inspector-section-head');
    dbHead.append(el('h3', 'inspector-section-title', '数据库原始结果'));

    if (rec.successfulQueries.length) {
      const selectedRawIndex = this.store.getSelectedQueryRawIndex(rec.key);
      const selectedEntry = rec.successfulQueries.find((q) => q.rawIndex === selectedRawIndex) || rec.successfulQueries[0];
      const { query, rawIndex } = selectedEntry;

      if (rec.sessionId) {
        const csvBtn = el('button', 'pill-btn');
        csvBtn.type = 'button';
        csvBtn.append(createIcon('download'), el('span', '', query.truncated ? '下载部分 CSV' : '下载 CSV'));
        csvBtn.addEventListener('click', async () => {
          try {
            await exportQueryCsvFile(rec.sessionId, rec.turn, rawIndex, query);
          } catch (error) {
            this.callbacks.onError?.('导出失败：' + error.message);
          }
        });
        dbHead.append(csvBtn);
      }
      dbSection.append(dbHead);

      if (rec.successfulQueries.length > 1) {
        const subtabs = el('div', 'inspector-subtabs');
        for (const item of rec.successfulQueries) {
          const tab = el('button', 'pill-btn' + (item.rawIndex === rawIndex ? ' is-active' : ''));
          tab.type = 'button';
          tab.textContent = `查询 ${item.rawIndex + 1}` + (item.query.truncated ? '（部分）' : '');
          tab.addEventListener('click', () => {
            this.store.setSelectedQueryRawIndex(rec.key, item.rawIndex);
            this.render();
          });
          subtabs.append(tab);
        }
        dbSection.append(subtabs);
      }

      const meta = el('p', 'inspector-note tabular-nums');
      meta.textContent = `查询 ${rawIndex + 1} · 返回 ${query.rows.length} 行`
        + (typeof query.duration_ms === 'number' ? ` · 耗时 ${query.duration_ms.toLocaleString('zh-CN', { maximumFractionDigits: 3 })} ms` : '')
        + (query.truncated ? ` · ${truncationLabel(query.truncation_reason)}（仅显示部分数据）` : '');
      dbSection.append(meta);

      const wrap = el('div', 'data-table-wrap');
      const table = el('table', 'data-table');
      const thead = el('thead');
      const htr = el('tr');
      for (const col of query.columns || []) {
        const th = el('th');
        th.scope = 'col';
        th.textContent = col;
        htr.append(th);
      }
      thead.append(htr);

      const tbody = el('tbody');
      for (const rowValues of query.rows || []) {
        const tr = el('tr');
        for (const val of rowValues) {
          const td = el('td');
          if (val === null) {
            td.className = 'cell-null';
            td.textContent = 'NULL';
          } else {
            td.textContent = String(val);
          }
          tr.append(td);
        }
        tbody.append(tr);
      }
      if (!(query.rows || []).length) {
        const tr = el('tr');
        const td = el('td');
        td.colSpan = Math.max(1, (query.columns || []).length);
        td.textContent = '查询成功，未返回数据。';
        tr.append(td);
        tbody.append(tr);
      }
      table.append(thead, tbody);
      wrap.append(table);
      dbSection.append(wrap);
    } else if (rec.rawQueries.length) {
      dbSection.append(dbHead, el('p', 'sql-error-text', '本轮没有成功的数据库查询结果，请切换「SQL 与执行」查看实际错误。'));
    } else {
      dbSection.append(dbHead, el('p', 'inspector-note', '本轮未执行数据库查询。'));
    }
    this.body.append(dbSection);

    // 2. AI Arranged Tables (separate section, 1-based XLSX export)
    if (rec.aiTables.length) {
      const aiSection = el('section', 'inspector-section');
      aiSection.append(
        el('h3', 'inspector-section-title', 'AI 整理表格（非数据库原始结果）'),
        el('p', 'inspector-note', '以下表格由 AI 从分析文本整理生成；如需核对原始库表数据，请以上方「数据库原始结果」为准。')
      );

      for (const aiTbl of rec.aiTables) {
        const card = el('div', 'sql-card');
        card.dataset.aiTableIndex = String(aiTbl.tableIndex);
        const cardHead = el('div', 'sql-card-head');
        cardHead.append(el('strong', '', `AI 整理表格 ${aiTbl.tableIndex}（${aiTbl.dataRowCount} 行）`));

        if (rec.sessionId) {
          const xlsxBtn = el('button', 'pill-btn');
          xlsxBtn.type = 'button';
          xlsxBtn.setAttribute('aria-label', `下载 AI 整理的表格 ${aiTbl.tableIndex} Excel`);
          xlsxBtn.append(createIcon('download'), el('span', '', '下载 Excel'));
          xlsxBtn.addEventListener('click', async () => {
            try {
              await exportAiTableXlsxFile(rec.sessionId, rec.turn, aiTbl.tableIndex, aiTbl.rows);
            } catch (error) {
              this.callbacks.onError?.('导出失败：' + error.message);
            }
          });
          cardHead.append(xlsxBtn);
        }

        const wrap = el('div', 'data-table-wrap');
        wrap.style.maxHeight = '260px';
        const tbl = el('table', 'data-table');
        const thead = el('thead');
        const htr = el('tr');
        for (const h of aiTbl.headers) {
          const th = el('th');
          th.scope = 'col';
          th.textContent = h;
          htr.append(th);
        }
        thead.append(htr);
        const tbody = el('tbody');
        for (const r of aiTbl.rows.slice(1)) {
          const tr = el('tr');
          for (const v of r) {
            const td = el('td');
            td.textContent = v;
            tr.append(td);
          }
          tbody.append(tr);
        }
        tbl.append(thead, tbody);
        wrap.append(tbl);
        card.append(cardHead, wrap);
        aiSection.append(card);
      }

      this.body.append(aiSection);
      if (this.scrollTargetAiTable !== null) {
        const targetCard = aiSection.querySelector(`[data-ai-table-index="${this.scrollTargetAiTable}"]`);
        this.scrollTargetAiTable = null;
        if (targetCard && typeof targetCard.scrollIntoView === 'function') {
          requestAnimationFrame(() => targetCard.scrollIntoView({ block: 'nearest' }));
        }
      }
    }
  }

  _renderChartsTab(rec) {
    if (rec.isLive) {
      this.body.append(el('p', 'inspector-note', '等待 SQL 查询完成后自动生成确定性图表…'));
      return;
    }
    const host = el('div', 'query-charts');
    this.body.append(host);
    const width = Math.max(300, Math.round(this.body.clientWidth - 36));

    const count = renderChartsInto(host, rec.rawQueries, {
      generic: true,
      fieldUnits: this.fieldUnits,
      question: rec.question,
      containerWidth: width,
      onDownload: rec.sessionId
        ? async (spec, format, chartIndex) => {
            try {
              await exportChartFile(rec.turn, spec, format, chartIndex, this.fieldUnits);
            } catch (error) {
              this.callbacks.onError?.('导出失败：' + error.message);
            }
          }
        : null,
    });

    if (count === 0) {
      const btn = el('button', 'pill-btn', '查看数据结果');
      btn.type = 'button';
      btn.addEventListener('click', () => {
        this.store.activeTab = 'results';
        this.render();
      });
      this.body.append(btn);
    }
  }

  _renderModelContext(rec, container) {
    const calls = [];
    for (const step of rec.runStats?.steps || []) {
      if (step.type === 'model_start') calls.push({ context: step.context, ended: false });
      if (step.type === 'model_end') {
        const current = calls.at(-1);
        if (current && !current.ended) Object.assign(current, { usage: step.usage, ended: true });
      }
    }
    const detail = el('details', 'model-context');
    detail.append(el('summary', '', '模型上下文'));
    const working = rec.runStats?.working_context;
    if (working?.goal?.text) {
      detail.append(el('p', 'inspector-note', '本轮后的分析任务：' + working.goal.text));
      const records = el('ul', 'model-context-list');
      for (const record of [...(working.decisions || []), ...(working.directives || []),
                            ...Object.values(working.facets || {})]) {
        if (record?.text) {
          records.append(el('li', '', record.text + (record.turn_id ? '（来自问答 ' + record.turn_id + '）' : '')));
        }
      }
      if (records.children.length) detail.append(records);
    }
    if (rec.runStats?.working_temporary) {
      detail.append(el('p', 'inspector-note', '本轮临时条件未写入任务记忆。'));
    }
    const scope = rec.runStats?.analysis_scope;
    if (scope?.rules?.length) {
      detail.append(el('p', 'inspector-note', '本轮携带的口径：' + scope.topic));
      const rules = el('ul', 'model-context-list');
      for (const rule of scope.rules) rules.append(el('li', '', rule));
      detail.append(rules);
    }
    if (!calls.length) {
      detail.append(el('p', 'inspector-note', rec.isLive ? '等待首次模型请求。' : '该轮未记录模型上下文。'));
    }
    const toolNames = { get_schema: '读表结构', run_sql: '查询 SQL', ask_clarification: '澄清口径' };
    calls.forEach(({ context, usage, ended }, index) => {
      const card = el('div', 'model-context-call');
      card.append(el('strong', '', '第 ' + (index + 1) + ' 次模型调用'));
      card.append(el('p', 'inspector-note tabular-nums', tokenUsageLabel(usage, { total: true }) ||
        (!ended && rec.isLive ? '进行中' : ended ? '供应商未返回 Token' : 'Token 未记录')));
      if (context) {
        const labels = [
          '当前消息：' + context.question_chars + ' 字符',
          '系统提示：' + context.system_chars + ' 字符',
          '历史问答：' + context.history_turns + ' 轮',
          '历史查询样本：' + context.history_sample_turns + ' 轮',
          '旧问答召回：' + (context.recalled_turns ?? 0) + ' 条',
          '当前任务状态：' + (context.working_context?.carried ? '已携带' : '未携带'),
          '工具定义：' + (context.tools.map((name) => toolNames[name]).filter(Boolean).join('、') || '无'),
          '表结构：' + context.schema_results + ' 份',
          '字段语义：' + (context.field_context ? '已附带' : '未附带'),
          '本轮查询结果：' + context.sql_results + ' 份，' + context.sql_rows + ' 行' +
            (context.sql_preview_limited ? '（含截断预览）' : ''),
        ];
        const budget = context.budget;
        if (budget?.estimated === true) {
          const { input_tokens_before: before, input_tokens_after: after, input_budget: limit,
            compacted_turns: compacted, dropped_turns: dropped, mode } = budget;
          const isCount = (value) => Number.isSafeInteger(value) && value >= 0;
          if (isCount(after)) {
            const estimate = isCount(before) && before !== after ? before + ' → ' + after : after;
            labels.push('估算输入：' + estimate + ' Token');
            if (isCount(limit)) {
              const remaining = limit - after;
              labels.push('输入上限：' + limit + ' Token，' +
                (remaining >= 0 ? '余量 ' + remaining : '超出 ' + -remaining) + ' Token');
            }
          }
          if (isCount(compacted) && compacted > 0) labels.push('压缩历史：' + compacted + ' 轮');
          if (isCount(dropped) && dropped > 0) labels.push('省略历史：' + dropped + ' 轮');
          if (mode === 'degraded') labels.push('上下文已降级');
        }
        const list = el('ul', 'model-context-list');
        for (const label of labels) list.append(el('li', '', label));
        card.append(list);
      } else {
        card.append(el('p', 'inspector-note', '该次调用未记录上下文。'));
      }
      detail.append(card);
    });
    container.append(detail);
  }

  _renderSqlTab(rec) {
    const stats = rec.runStats;
    if (stats) {
      const summarySection = el('section', 'inspector-section');
      summarySection.append(el('h3', 'inspector-section-title', '执行摘要'));

      const grid = el('div', 'trace-summary-grid');
      const items = [
        ['执行用时', rec.isLive ? '进行中' : durationLabel(stats.duration_ms)],
        ['模型调用', `${stats.model_calls ?? 0} 次`],
        ['工具调用', `${stats.tool_calls ?? 0} 次`],
      ];
      for (const [k, v] of items) {
        const box = el('div', 'trace-metric-box');
        box.append(el('span', '', k), el('strong', '', v));
        grid.append(box);
      }
      summarySection.append(grid);

      if (!rec.isLive) {
        const usageText = tokenUsageLabel(stats.usage, { total: true });
        const incomplete = Boolean(stats.partial_usage && Object.keys(stats.partial_usage).length);
        const text = usageText
          ? '供应商返回：' + usageText
          : incomplete ? 'Token 用量：仅部分调用返回统计。'
            : stats.model_calls ? 'Token 用量：供应商未返回，不估算。' : 'Token 用量：未记录。';
        summarySection.append(el('p', 'inspector-note tabular-nums',
          text + (usageText && incomplete ? ' · 其余见分次统计' : '')));
      }

      this._renderModelContext(rec, summarySection);

      if (Array.isArray(stats.steps) && stats.steps.length) {
        const list = el('ol', 'trace-timeline');
        for (const step of stats.steps) {
          const label = stepLabel(step);
          if (!label) continue;
          const li = el('li', '', label);
          list.append(li);
        }
        summarySection.append(list);
      }
      this.body.append(summarySection);
    } else {
      this._renderModelContext(rec, this.body);
    }

    // SQL Cards
    const sqlSection = el('section', 'inspector-section');
    const entries = rec.isLive
      ? rec.liveSqls
      : rec.rawQueries.length
        ? rec.rawQueries
        : (rec.legacySql || []).map((sql) => ({ sql, legacy: true }));

    sqlSection.append(el('h3', 'inspector-section-title', `SQL 查询记录（${entries.length}）`));
    if (!entries.length) {
      sqlSection.append(el('p', 'inspector-note', rec.isLive ? '尚未触发 SQL 查询…' : '本轮未记录 SQL 查询。'));
      this.body.append(sqlSection);
      return;
    }

    entries.forEach((entry, index) => {
      const card = el('div', 'sql-card');
      const head = el('div', 'sql-card-head');
      const meta = el('div', 'sql-card-meta');

      meta.append(el('strong', '', `查询 ${index + 1}`));
      if (entry.legacy) {
        meta.append(el('span', 'status-badge is-neutral', '历史记录'));
      } else if (entry.status === 'running') {
        meta.append(el('span', 'status-badge is-info', '执行中'));
      } else if (entry.status === 'success') {
        meta.append(el('span', 'status-badge is-success', '查询成功'));
      } else {
        meta.append(el('span', 'status-badge is-danger', queryErrorLabel(entry.error_code)));
      }

      if (typeof entry.duration_ms === 'number') {
        meta.append(el('span', 'tabular-nums', `${entry.duration_ms.toLocaleString('zh-CN', { maximumFractionDigits: 3 })} ms`));
      }
      const rowCount = Array.isArray(entry.rows) ? entry.rows.length : entry.row_count;
      if (Number.isInteger(rowCount) && entry.status === 'success') {
        meta.append(el('span', 'tabular-nums', `${rowCount} 行`));
      }

      const copyBtn = el('button', 'pill-btn', '复制 SQL');
      copyBtn.type = 'button';
      let timer = null;
      copyBtn.addEventListener('click', async () => {
        if (timer) clearTimeout(timer);
        try {
          await copyTextSafe(entry.sql || '');
          copyBtn.textContent = '已复制';
        } catch (_) {
          copyBtn.textContent = '复制失败';
        }
        timer = setTimeout(() => {
          copyBtn.textContent = '复制 SQL';
          timer = null;
        }, 1500);
      });

      head.append(meta, copyBtn);
      const pre = el('pre');
      pre.append(el('code', '', entry.sql || ''));
      card.append(head, pre);

      if (entry.status === 'error' && entry.error) {
        card.append(el('p', 'sql-error-text', entry.error));
      }
      sqlSection.append(card);
    });

    this.body.append(sqlSection);
  }
}
