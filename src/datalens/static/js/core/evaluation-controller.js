import { parseJsonPreserveIntegers, snapshotStringify } from './api.js';

export function createEvaluationController(env = {}) {
  const doc = env.document ?? globalThis.document;
  const win = env.window ?? globalThis.window;
  const fetchFn = env.fetch ?? globalThis.fetch;
  const runRequest = env.runRequest ?? ((fn, _method, options) => fn(options));
  let destroyed = false;
  const setIntervalFn = env.setInterval ?? globalThis.setInterval;
  const clearIntervalFn = env.clearInterval ?? globalThis.clearInterval;
  const confirmDialogFn = env.showConfirmDialog ?? win?.showConfirmDialog ?? null;
  const workbench = env.workbench === true;

  const $ = (id) => doc.getElementById(id);
  const selectionToast = $('eval-selection-toast');
  const toastHost = $('eval-main');
  if (selectionToast && toastHost?.append) toastHost.append(selectionToast);

  const make = (tag, text, cls) => {
    const el = doc.createElement(tag);
    if (text !== undefined && text !== null) el.textContent = String(text);
    if (cls) el.className = cls;
    return el;
  };

  let caseTableSignature = null;
  let detailRequestSequence = 0;
  let historyRequestSequence = 0;
  let savedDatasetRefresh = null;
  const state = {
    catalog: null,
    selected: new Map(),
    cases: [],
    safetyCases: [],
    custom: new Set(),
    sources: [],
    sourceId: null,
    datasets: [],
    dataset: null,
    datasetSelection: new Set(),
    datasetMutation: null,
    caseSelections: new Map(),
    preview: null,
    referenceView: null,
    generatedUnverified: false,
    referenceDraftIsBound: false,
    referenceDraftStale: false,
    editingCaseId: null,
    editingDatasetId: null,
    datasetDialogFromLibrary: false,
    historySelection: new Set(),
    run: null,
    activeRun: null,
    history: [],
    selectedHistoryId: null,
    mode: 'live',
    busy: false,
    historyBusy: false,
    historyDeleting: false,
    datasetDeleting: false,
    caseDeleting: false,
    suggestPending: false,
    activeSuggestSeq: 0,
    activePreviewSeq: 0,
    followRun: !workbench,
    datasetLoading: false,
    datasetGeneration: 0,
    dialogGeneration: 0,
    pollBusy: false,
    statusRefreshQueued: false,
    generation: 0,
    safetyCount: 0,
    legacyModelLimit: null,
    comparisonSort: { key: 'overall', direction: 'desc' },
    historyDrawerOpen: false,
    view: 'history',
    resultTab: 'overview',
    safetySelectedId: null,
    seenSafetyRun: null,
    safetyCompletion: null,
    initialized: false,
    manageOpen: false,
  };

  const categories = {};
  const labels = {
    idle: '未开始',
    running: '运行中',
    cancelling: '停止中',
    completed: '已完成',
    failed: '失败',
    cancelled: '已停止',
  };
  const phases = {
    preparing: '正在准备自定义数据源快照…',
    safety: '正在运行 SQL 安全回归…',
    evaluating: '正在评估模型…',
    cleanup: '正在释放并清理临时数据库…',
    saving: '正在保存本地报告…',
    finished: '任务已结束。',
  };

  const active = () => state.activeRun && ['running', 'cancelling'].includes(state.activeRun.status);

  function beginDatasetMutation(datasetId) {
    if (state.datasetMutation) return null;
    const token = {
      datasetId: datasetId || null,
      sourceId: state.sourceId,
      generation: state.datasetGeneration,
    };
    state.datasetMutation = token;
    updateConfig();
    return token;
  }

  function finishDatasetMutation(token) {
    if (state.datasetMutation !== token) return;
    state.datasetMutation = null;
    updateConfig();
  }

  const key = (provider, model) => JSON.stringify([provider, model]);
  const pickedCases = () =>
    state.cases
      .filter((c) => state.custom.has(c.id) && !c.needs_confirmation && !(c.reference_sql && !c.expected_result))
      .map((c) => c.id);

  async function api(path, body, method) {
    const verb = method || (body === undefined ? 'GET' : 'POST');
    const options = { method: verb, cache: 'no-store' };
    if (body !== undefined) {
      options.headers = { 'Content-Type': 'application/json' };
      options.body = JSON.stringify(body);
    }
    if (destroyed) throw new DOMException('Evaluation page destroyed', 'AbortError');
    return runRequest(async (requestOptions) => {
      const response = await fetchFn(path, requestOptions);
      let data;
      try {
        data = typeof response.text === 'function'
          ? parseJsonPreserveIntegers(await response.text())
          : await response.json();
      } catch (error) {
        if (error?.name === 'AbortError') throw error;
        throw new Error('服务暂不可用，请检查本地工作台。');
      }
      if (destroyed) throw new DOMException('Evaluation page destroyed', 'AbortError');
      if (!response.ok) {
        const error = new Error(typeof data.detail === 'string' ? data.detail : '请求失败，请检查输入。');
        error.status = response.status;
        error.previewExpired = response.headers?.get?.('X-DataLens-Preview') === 'expired';
        throw error;
      }
      return data;
    }, verb, options);
  }

  function selectionToastElement() {
    const hosts = [
      ['eval-case-dialog', 'eval-case-selection-toast'],
      ['eval-dataset-dialog', 'eval-dataset-selection-toast'],
      ['eval-manage-dialog', 'eval-manage-selection-toast'],
      ['eval-create-dialog', 'eval-create-selection-toast'],
      ['eval-report-dialog', 'eval-report-selection-toast'],
    ];
    for (const [dialogId, toastId] of hosts) {
      if ($(dialogId)?.open) return $(toastId);
    }
    return $('eval-selection-toast') || $('eval-notice');
  }

  function noticeWorkspace(el, tone) {
    return workbench && el===selectionToast && (tone==='warning'||tone==='error') ? toastHost : null;
  }

  function notice(message,tone='warning') {
    if (destroyed) return;
    const el = selectionToastElement();
    if (!el) return;
    if (env.showFeedback) {
      env.showFeedback(el, message, tone, {transient: Boolean(message), floating: Boolean(message), workspace:noticeWorkspace(el,tone)});
      return;
    }
    el.textContent = message || '';
    el.hidden = !message;
  }


  function trackSafetyCompletion() {
    const run = state.activeRun?.mode === 'safety' ? state.activeRun : null;
    if (state.safetyCompletion?.id !== run?.id) state.safetyCompletion = null;
    if (run && active()) {
      state.seenSafetyRun = run.id;
    } else {
      if (run && run.id === state.seenSafetyRun) {
        state.safetyCompletion = {id: run.id, expiresAt: Date.now() + 8000};
      }
      state.seenSafetyRun = null;
    }
  }

  function renderSafetyCard() {
    const latest = state.activeRun?.mode === 'safety' ? state.activeRun : null;
    if (state.safetyCompletion && Date.now() >= state.safetyCompletion.expiresAt
        && doc.activeElement !== $('eval-safety-report')) {
      state.safetyCompletion = null;
    }
    const run = latest && (active() || latest.id === state.safetyCompletion?.id) ? latest : null;
    const running = Boolean(run && active());
    const status = run?.status;
    const saving = running && run.phase === 'saving';
    const stopping = status === 'cancelling';
    const results = run?.safety || [];
    const planned = run?.progress?.total;
    const known = Number.isInteger(planned) && planned > 0;
    let label = labels[status] || '';
    let tone = status;
    if (status === 'completed') {
      if (run.database_unchanged === false || results.some(item => item.passed !== true)) {
        label = '有未通过项'; tone = 'failed';
      } else if (!known || results.length !== planned || run.database_unchanged !== true) {
        label = '结果待核对'; tone = 'cancelled';
      } else {
        label = '全部通过';
      }
    } else if (saving) {
      label = '保存报告中';
    }
    const badge = $('eval-safety-card-status');
    if (badge.textContent !== label) badge.textContent = label;
    badge.hidden = !label;
    badge.className = 'status-pill' + (tone ? ' ' + tone : '');
    const start = $('eval-safety-start');
    const stop = $('eval-safety-stop');
    const report = $('eval-safety-report');
    const hadStopFocus = doc.activeElement === stop;
    const hadStartFocus = doc.activeElement === start;
    start.hidden = running;
    stop.hidden = !running;
    stop.disabled = state.busy || stopping || saving;
    stop.textContent = stopping ? '正在停止…' : '停止回归';
    report.hidden = !run?.report_available || running;
    $('eval-safety-count').hidden = Boolean(run);
    const description = $('eval-safety-card-description');
    description.hidden = Boolean(run) && !(status === 'failed' && !run.report_available);
    description.textContent = status === 'failed' && !run.report_available
      ? run.error || '未能生成报告'
      : '使用隔离的临时数据库，不调用模型 API';
    $('eval-safety-card-progress').hidden = !running;
    if (running) {
      const processed = run.progress?.completed ?? results.length;
      const bar = $('eval-safety-card-bar');
      bar.max = known ? planned : 1;
      if (known) bar.value = Math.min(planned, processed);
      else bar.removeAttribute('value');
      bar.dataset.status = status;
      $('eval-safety-card-count').textContent = '已执行 ' + processed + (known ? ' / ' + planned : '') + ' 项';
      const item = run.current?.name || run.current?.case_id;
      $('eval-safety-card-current').textContent = saving ? '正在保存本地报告…'
        : item ? '正在检查：' + item : '正在准备安全检查…';
    }
    if (!$('eval-safety-config').hidden && hadStopFocus && !running) start.focus({preventScroll:true});
    if (!$('eval-safety-config').hidden && hadStartFocus && running && !stop.disabled) stop.focus({preventScroll:true});
  }

  // The workbench owns presentation only; all runs, datasets and evidence use existing APIs.
  function syncWorkbench() {
    if (!workbench) return;
    const {view, mode, run, resultTab} = state;
    const library = view === 'history' || view === 'datasets' || view === 'config';
    const reportOpen = $('eval-report-dialog')?.open;
    const results = Boolean(run) && (view === 'result' || reportOpen);
    const live = mode === 'live';
    const safety = run?.mode === 'safety';
    const safetyEvidence = Boolean(run && (safety || (
      run.mode === 'live' && run.phase === 'finished' && !(run.progress?.completed || 0)
      && (run.safety || []).length > 0 && run.status !== 'completed'
    )));
    const hasCaseResults = Boolean(run?.models?.some(model => (model.cases || []).length > 0));
    const historyVisible = view === 'history' || view === 'config';
    $('eval-history-drawer').hidden = !historyVisible;
    $('eval-history-drawer').setAttribute('aria-hidden', String(!historyVisible));
    $('eval-datasets-library').hidden = view !== 'datasets';
    $('eval-library-tabs').hidden = !library || !live;
    $('eval-view-history').setAttribute('aria-pressed', String(view === 'history'));
    $('eval-view-datasets').setAttribute('aria-pressed', String(view === 'datasets'));
    $('eval-back').hidden = library;
    $('eval-back').textContent = '‹ 返回实验记录';
    const safetyInline = !live && view === 'history' && state.activeRun?.mode === 'safety';
    $('eval-active-run').hidden = !active() || safetyInline || (results && run.id === state.activeRun?.id);
    $('eval-cancel').hidden = !results || !state.followRun || !active() || run.id !== state.activeRun?.id || run.phase === 'saving';
    $('eval-new').hidden = !library || !live || view === 'datasets';
    $('eval-history-toggle').hidden = library;
    $('eval-exports').hidden = !results || !run.report_available;
    $('eval-config-panel').hidden = view !== 'config';
    $('eval-config-panel').dataset.workbenchView = 'config';
    $('eval-config-title').textContent = '新建评估';
    $('eval-safety-config').hidden = live || view !== 'history';
    trackSafetyCompletion();
    if (!live && view === 'history') renderSafetyCard();
    $('eval-run-panel').hidden = !results;
    $('eval-results').hidden = !results;
    $('eval-page-title').textContent = view === 'datasets' ? '测试集管理' : results && !reportOpen ? (safety ? 'SQL 安全回归' : run.dataset || '评估结果') : '模型评估';
    $('eval-results-title').textContent = safety ? '安全测试结果' : '评估结果';
    $('eval-run-title').textContent = safety ? '安全回归进度' : '评估进度';
    $('eval-result-tabs').hidden = !results;
    $('eval-result-cases').hidden = Boolean(safety) || !hasCaseResults;
    $('eval-result-overview').textContent = safety ? '测试结果' : '表现总览';
    for (const tab of ['overview','cases','timeline']) $('eval-result-' + tab).setAttribute('aria-pressed', String(resultTab === tab));
    $('eval-kpis').hidden = !results || resultTab !== 'overview' || (!safety && !hasCaseResults);
    $('eval-kpis').dataset.safety = String(Boolean(safety));
    for (const id of ['eval-safety-kpi','eval-safety-rate-kpi','eval-safety-integrity-kpi']) $(id).hidden = !safety;
    $('eval-comparison-panel').hidden = !results || safety || resultTab !== 'overview' || !hasCaseResults;
    $('eval-case-panel').hidden = !results || safety || resultTab !== 'cases' || !hasCaseResults;
    $('eval-timeline-panel').hidden = !results || resultTab !== 'timeline';
    $('eval-safety-panel').hidden = !results || !safetyEvidence || resultTab !== 'overview' || !run.safety?.length;
    if (results && safetyEvidence && resultTab === 'overview') $('eval-safety-panel').open = true;
  }

  function setWorkbenchView(view, focus = true) {
    if (!workbench) return;
    if (state.datasetMutation) return notice('测试集正在保存，请稍候再切换页面。');
    if ((view === 'history' || view === 'datasets') && state.view !== view) state.generation += 1;
    const previous = state.view;
    state.view = view;
    if (previous === 'config' && view !== 'config') {
      closeSourceMenu();
      closeDialogAndRestoreFocus('eval-create-dialog', true);
      const anchor = $('eval-safety-config');
      anchor.before($('eval-config-panel'));
      $('eval-history-drawer').before($('eval-notice'));
      const toastHost = $('eval-main');
      const toast = $('eval-selection-toast');
      if (toast && toastHost?.append) toastHost.append(toast);
      env.showFeedback?.($('eval-selection-toast'), '');
    }
    if (view === 'config' && previous !== 'config') {
      env.showFeedback?.($('eval-selection-toast'), '');
      $('eval-create-body').append($('eval-notice'), $('eval-config-panel'));
      $('eval-create-dialog').append($('eval-selection-toast'));
    }
    if (view === 'result') state.resultTab = 'overview';
    if (view === 'history' || view === 'datasets') state.followRun = false;
    syncWorkbench();
    if (view === 'config' && !$('eval-create-dialog').open) {
      openDialogWithTrigger('eval-create-dialog', $('eval-new'));
      $('eval-create-close').focus({preventScroll:true});
    }
    if (focus && view !== 'config') {
      const scroller = doc.querySelector('.page-scroll');
      if (scroller) scroller.scrollTop = 0;
    }
  }

  function datasetBaselineCounts(cases) {
    const rows = Array.isArray(cases) ? cases : [];
    return {
      pending: rows.filter(item => item.needs_confirmation || (item.reference_sql && !item.expected_result)).length,
      confirmed: rows.filter(item => !item.needs_confirmation && item.reference_sql && item.expected_result != null).length,
      exploratory: rows.filter(item => !item.needs_confirmation && !item.reference_sql && item.expected_result == null).length,
    };
  }

  function datasetBaselineLabel(dataset, cases = null) {
    const counts = cases ? datasetBaselineCounts(cases) : {
      pending: Number(dataset.needs_confirmation_count) || 0,
      confirmed: Number(dataset.confirmed_count) || 0,
      exploratory: Number(dataset.exploration_count) || 0,
    };
    if (counts.pending) return counts.pending + ' 道待确认';
    if (counts.confirmed && counts.exploratory) return '已确认 ' + counts.confirmed + ' · 探索 ' + counts.exploratory;
    if (counts.confirmed) return '已确认基准';
    if (counts.exploratory) return '仅探索题';
    return '暂无测试题';
  }

  function visibleDatasets() {
    const sourceId = $('eval-dataset-filter-source').value;
    const query = $('eval-dataset-search').value.trim().toLowerCase();
    return state.datasets.filter(d => (!sourceId || d.source_id === sourceId) &&
      [d.name, sourceName(d.source_id)].filter(Boolean).join(' ').toLowerCase().includes(query));
  }

  function updateDatasetSelectionActions() {
    const button = $('eval-dataset-delete-selected');
    const count = state.datasetSelection.size;
    button.textContent = '删除' + (count ? ' (' + count + ')' : '');
    button.setAttribute('aria-busy', String(state.datasetDeleting));
  }

  function updateDatasetSelection(clear) {
    if (state.datasetDeleting) return selectionNotice('删除请求正在处理，请稍候。');
    if (clear) state.datasetSelection.clear();
    else for (const dataset of visibleDatasets()) state.datasetSelection.add(dataset.id);
    for (const box of $('eval-dataset-rows').querySelectorAll('input[data-dataset-select]')) {
      box.checked = state.datasetSelection.has(box.dataset.datasetSelect);
    }
    updateDatasetSelectionActions();
  }

  function renderDatasetLibrary() {
    if (!workbench) return;
    const filter = $('eval-dataset-filter-source');
    const previous = filter.value;
    filter.replaceChildren(make('option', '全部数据源'));
    filter.options[0].value = '';
    for (const source of state.sources) {
      const opt = make('option', sourceName(source.id));
      opt.value = source.id; filter.append(opt);
    }
    filter.value = state.sources.some(s=>s.id === previous) ? previous : '';
    const rows = visibleDatasets();
    const visibleIds = new Set(rows.map(d => d.id));
    for (const id of state.datasetSelection) if (!visibleIds.has(id)) state.datasetSelection.delete(id);
    const target = $('eval-dataset-rows');
    target.replaceChildren(...rows.map(d => {
      const row = make('tr');
      const selection = make('td', null, 'eval-dataset-checkbox-cell');
      const checkbox = make('input');
      checkbox.type = 'checkbox';
      checkbox.dataset.datasetSelect = d.id;
      checkbox.checked = state.datasetSelection.has(d.id);
      checkbox.setAttribute('aria-label', '选择测试集 ' + d.name);
      checkbox.addEventListener('change', () => {
        if (state.datasetDeleting) {
          checkbox.checked = state.datasetSelection.has(d.id);
          return selectionNotice('删除请求正在处理，请稍候。');
        }
        if (checkbox.checked) state.datasetSelection.add(d.id);
        else state.datasetSelection.delete(d.id);
        updateDatasetSelectionActions();
      });
      selection.append(checkbox);
      const name = make('td');
      const button = make('button', d.name, 'eval-library-name');
      button.type = 'button'; button.addEventListener('click',()=>void openDatasetWorkspace(d));
      name.append(button);
      const status = d.source_deleted ? '原数据源已删除' : d.source_archived ? '数据源已归档' : !d.source_available ? '数据源不可用' : d.stale ? '基准已过期' : datasetBaselineLabel(d);
      row.dataset.datasetId = d.id;
      const action = make('td', null, 'eval-dataset-action-cell');
      const actions = make('div', null, 'eval-dataset-row-actions');
      const manage = make('button','管理题目','btn-secondary compact-btn');
      manage.type='button'; manage.dataset.datasetAction='manage';
      manage.addEventListener('click',()=>void openDatasetWorkspace(d, manage));
      const edit = make('button','编辑','text-button');
      edit.type='button'; edit.dataset.datasetAction='edit';
      edit.addEventListener('click',()=>void openDatasetLibraryAction(d, () => openDatasetDialog(true, edit)));
      actions.append(manage, edit);
      action.append(actions);
      row.append(selection,name,make('td',sourceName(d.source_id)),make('td',d.case_count ?? '—'),make('td',status),make('td',d.updated_at ? new Date(d.updated_at).toLocaleString('zh-CN') : '—'),action);
      return row;
    }));
    $('eval-dataset-library-empty').hidden = rows.length > 0;
    $('eval-dataset-library-empty').querySelector('.table-empty-state').textContent =
      state.datasets.length ? '没有匹配的测试集。' : '暂无测试集';
    updateDatasetSelectionActions();
    syncWorkbench();
  }

  async function openDatasetWorkspace(dataset, trigger = null) {
    if (!workbench) return;
    if (state.busy || state.datasetLoading || state.datasetMutation || state.manageOpen) return notice('当前操作正在处理中，请稍候再打开题目管理。');
    if (active()) return notice('评估任务正在运行，请结束后再修改测试集。');
    if (!dataset) return selectionNotice('请先选择测试集。');
    const previousSource = state.sourceId;
    try {
      if (state.sourceId !== dataset.source_id) {
        state.sourceId = dataset.source_id;
        renderSourceSwitcher();
      }
      await loadDataset(dataset.id);
      if (state.dataset?.id !== dataset.id) return;
      state.manageOpen = true;
      $('eval-manage-dataset-name').textContent = state.dataset.name || dataset.name;
      $('eval-manage-source-name').textContent = state.dataset.source_name || sourceName(state.dataset.source_id);
      $('eval-manage-case-slot').append($('eval-case-list'));
      $('eval-case-list').classList.add('is-manage-mode');
      renderCases();
      openDialogWithTrigger('eval-manage-dialog', trigger || $('eval-manage-questions'));
      $('eval-manage-close').focus({preventScroll:true});
    } catch(error) {
      state.sourceId = state.dataset?.source_id || previousSource;
      renderSourceSwitcher(); renderDatasetSelector(); updateConfig(); notice(error.message);
    }
  }

  async function openDatasetLibraryAction(dataset, action) {
    if (!workbench) return;
    if (state.busy || state.datasetLoading || state.datasetMutation || active()) return notice('当前评估或测试集操作正在处理中，请稍候。');
    const previousSource = state.sourceId;
    try {
      if (state.sourceId !== dataset.source_id) {
        state.sourceId = dataset.source_id;
        renderSourceSwitcher();
      }
      await loadDataset(dataset.id);
      if (state.dataset?.id !== dataset.id) return;
      await action();
    } catch (error) {
      state.sourceId = state.dataset?.source_id || previousSource;
      renderSourceSwitcher(); renderDatasetSelector(); updateConfig(); notice(error.message);
    }
  }

  function focusDatasetAction(datasetId, action = 'manage') {
    const row = [...$('eval-dataset-rows').querySelectorAll('tr')].find(item => item.dataset.datasetId === datasetId);
    row?.querySelector('[data-dataset-action="' + action + '"]')?.focus({preventScroll:true});
  }

  function createDatasetFromLibrary() {
    if (active() || state.busy || state.datasetLoading || state.datasetMutation) return notice('当前评估或测试集操作正在处理中，请稍候。');
    const sources = state.sources.filter(s => !s.archived && !s.deleted && !s.unavailable);
    if (!sources.length) return selectionNotice('请先导入或恢复一个可用数据源。');
    const preferred = $('eval-dataset-filter-source').value || state.sourceId;
    openDatasetDialog(false, $('eval-library-create'), {sources, preferred});
  }

  function updateIdleModeCopy() {
    if (state.run) return;
    const isSafety = state.mode === 'safety';
    const safetyTotal = state.safetyCount || 22;
    const progressText = $('eval-progress-text');
    const currentEl = $('eval-current');
    const emptyTitle = $('eval-empty-title');
    const emptyDesc = $('eval-empty-desc');
    if (progressText) {
      progressText.textContent = isSafety ? `0 / ${safetyTotal} 项安全检查` : '0 / 0 题次';
    }
    if (currentEl) {
      currentEl.textContent = isSafety
        ? `${safetyTotal} 项安全检查，未开始。`
        : '选择模型与题目后开始评估。';
    }
    if (emptyTitle) {
      emptyTitle.textContent = isSafety ? '准备运行 SQL 安全回归' : '开始第一次模型评估';
    }
    if (emptyDesc) {
      emptyDesc.textContent = isSafety
        ? `独立检查 ${safetyTotal} 项 SQL 攻击拦截、引擎授权边界与数据库文件完整性，不调用外部模型 API。`
        : '仅已确认基准题参与准确率评分；探索题只统计 SQL 执行与耗时。';
    }
  }

  function updateConfig() {
    const chosen = pickedCases();
    $('eval-model-count').textContent = '已选 ' + state.selected.size + ' 个';
    $('eval-case-count').textContent = chosen.length + ' / ' + state.cases.length + ' 题';
    $('eval-estimate').textContent =
      '评估题次 ' + state.selected.size * chosen.length + '（' + state.selected.size + ' 个模型 × ' + chosen.length + ' 道题）';
    if (workbench) {
      $('eval-dataset-source-select').disabled = Boolean(state.datasetMutation);
      $('eval-dataset-save').disabled = Boolean(state.datasetMutation);
    }
    syncWorkbench();
  }

  function visibleModelGroups() {
    const query = $('eval-model-search').value.trim().toLowerCase();
    return (state.catalog?.providers || []).map(provider => ({
      provider,
      visible: provider.models.filter(model => (provider.name + ' ' + model).toLowerCase().includes(query)),
    })).filter(group => group.visible.length > 0);
  }

  function atLegacyModelLimit() {
    return state.legacyModelLimit !== null && state.selected.size >= state.legacyModelLimit;
  }

  function updateModelSelection(clear) {
    if (active() || state.busy || state.datasetMutation) {
      return selectionNotice('当前评估正在运行或保存，请稍候再调整模型。');
    }
    if (clear) {
      state.selected.clear();
    } else {
      const matches = visibleModelGroups().flatMap(({provider, visible}) =>
        visible.map(model => ({ provider_id: provider.id, model }))
      );
      if (!matches.length) return selectionNotice('没有可选的模型');
      let limited = false;
      for (const model of matches) {
        const id = key(model.provider_id, model.model);
        if (state.selected.has(id)) continue;
        if (atLegacyModelLimit()) { limited = true; break; }
        state.selected.set(id, model);
      }
      if (limited) selectionNotice('当前服务版本最多选择 ' + state.legacyModelLimit + ' 个模型');
    }
    const target = $('eval-model-list');
    const scrollTop = target.scrollTop;
    renderModels();
    target.scrollTop = scrollTop;
  }

  function renderModels() {
    const target = $('eval-model-list');
    target.replaceChildren();
    for (const {provider, visible} of visibleModelGroups()) {
      const group = make('div', null, 'model-group');
      group.append(make('div', provider.name, 'model-provider'));
      for (const model of visible) {
        const id = key(provider.id, model);
        const label = make('label', null, 'model-option');
        const checkbox = make('input');
        checkbox.type = 'checkbox';
        checkbox.checked = state.selected.has(id);
        const name = make('span', model, 'model-name');
        name.title = model;
        checkbox.setAttribute('aria-label', provider.name + '：' + model);
        checkbox.addEventListener('change', () => {
          if (active() || state.busy || state.datasetMutation) {
            checkbox.checked = state.selected.has(id);
            return selectionNotice('当前评估正在运行或保存，请稍候再调整模型。');
          }
          if (checkbox.checked && !atLegacyModelLimit()) {
            state.selected.set(id, { provider_id: provider.id, model });
          } else if (!checkbox.checked) {
            state.selected.delete(id);
          } else {
            checkbox.checked = false;
            selectionNotice('当前服务版本最多选择 ' + state.legacyModelLimit + ' 个模型');
          }
          updateConfig();
        });
        label.append(checkbox, name);
        group.append(label);
      }
      target.append(group);
    }
    if (!target.children.length) {
      target.append(
        make(
          'p',
          state.catalog?.providers?.length ? '没有匹配的模型。' : '暂无可用模型，请先在设置中配置供应商。',
          'muted'
        )
      );
    }
    updateConfig();
  }

  async function loadModels() {
    if (active() || state.busy || state.datasetMutation) return notice('当前评估正在运行或保存，请稍候再刷新模型。');
    const initial = state.catalog === null;
    const catalog = await api('/api/model-catalog');
    const available = new Set(catalog.providers.flatMap((p) => p.models.map((m) => key(p.id, m))));
    for (const id of state.selected.keys()) if (!available.has(id)) state.selected.delete(id);
    if (initial && catalog.active) {
      const a = catalog.active;
      if (available.has(key(a.provider_id, a.model))) {
        state.selected.set(key(a.provider_id, a.model), a);
      }
    }
    state.catalog = catalog;
    renderModels();
  }

  function visibleCases() {
    const categorySelect = state.manageOpen ? $('eval-manage-category') : $('eval-category');
    const category = categorySelect?.value || 'all';
    const status = state.manageOpen ? ($('eval-manage-status')?.value || 'all') : 'all';
    return state.cases.filter((item) => {
      if (category !== 'all' && item.category !== category) return false;
      if (status === 'pending' && !(item.needs_confirmation || (item.reference_sql && !item.expected_result))) return false;
      if (status === 'exploratory' && (item.needs_confirmation || item.reference_sql || item.expected_result != null)) return false;
      if (status === 'confirmed' && (item.needs_confirmation || !item.reference_sql || item.expected_result == null)) return false;
      return true;
    });
  }

  const sourceName = (id) => {
    const source = state.sources.find((item) => item.id === id);
    return source
      ? source.name + (source.deleted ? '（已永久删除）' : source.unavailable ? '（不可用）' : source.archived ? '（已归档）' : '')
      : '未选择';
  };

  function closeSourceMenu() {
    $('eval-source-menu').hidden = true;
    $('eval-source-switch').setAttribute('aria-expanded', 'false');
    $('eval-source-switch').removeAttribute('data-menu-placement');
  }

  function renderSourceSwitcher() {
    const button = $('eval-source-switch');
    const menu = $('eval-source-menu');
    button.textContent = state.sourceId ? sourceName(state.sourceId) : '选择数据源';
    button.title = state.sourceId ? sourceName(state.sourceId) : '选择已导入的数据源';
    menu.replaceChildren();
    for (const source of state.sources) {
      const option = make('button', sourceName(source.id), 'source-switch-option');
      option.type = 'button';
      option.dataset.sourceId = source.id;
      if (source.deleted || source.unavailable || source.archived) {
        option.title = '仅可查看和清理已有测试集，当前无法新建或运行评估';
      }
      option.setAttribute('aria-pressed', String(state.sourceId === source.id));
      if (state.sourceId === source.id) option.classList.add('selected');
      option.addEventListener('click', async () => {
        closeSourceMenu();
        await switchSource(source.id);
      });
      menu.append(option);
    }
    const manage = make('a', '前往数据源管理 ↗', 'source-switch-manage');
    manage.href = '/sources';
    menu.append(manage);
  }

  function matchingDatasets() {
    return state.datasets.filter((item) => item.source_id === state.sourceId);
  }

  async function switchSource(id) {
    if (!state.sources.some((source) => source.id === id)) return;
    if (active() || state.busy || state.datasetLoading) return notice('当前评估或数据操作正在处理中，请稍候再切换数据源。');
    if (state.datasetMutation) {
      renderSourceSwitcher();
      closeSourceMenu();
      notice('测试集正在保存，请稍候再切换数据源。');
      return;
    }
    if (state.sourceId === id) return;
    const previous = state.sourceId;
    state.sourceId = id;
    renderSourceSwitcher();
    try { await loadDataset(matchingDatasets()[0]?.id || ''); notice(''); }
    catch(error) {
      if (!workbench) throw error;
      state.sourceId = state.dataset?.source_id || previous; renderSourceSwitcher(); renderDatasetSelector(); updateConfig(); notice(error.message);
    }
  }

  function renderDatasetSelector() {
    const select = $('eval-dataset-select');
    const previous = state.dataset?.source_id === state.sourceId ? state.dataset?.id : select.value;
    select.replaceChildren(make('option', '选择测试集'));
    select.options[0].value = '';
    for (const item of matchingDatasets()) {
      const option = make(
        'option',
        item.name + (item.source_deleted ? ' · 原数据源已删除' : item.stale ? ' · 已过期' : '')
      );
      option.value = item.id;
      select.append(option);
    }
    select.value = matchingDatasets().some((item) => item.id === previous) ? previous : '';
  }

  function renderDatasetMeta() {
    const target = $('eval-dataset-meta');
    target.replaceChildren();
    const dataset = state.dataset;
    if (!dataset) {
      target.hidden = true;
      $('eval-dataset-empty').hidden = false;
      const empty = $('eval-dataset-empty');
      const source = state.sources.find((item) => item.id === state.sourceId);
      empty.textContent =
        source && (source.archived || source.deleted || source.unavailable)
          ? '此数据源当前不可用于新评估。'
          : source
            ? '此数据源暂无测试集。'
            : '请先导入数据源或恢复备份。';
      if (!state.sources.length) {
        const link = make('a', '前往数据源管理 ↗');
        link.href = '/sources';
        empty.append(' ', link);
      }
      return;
    }
    $('eval-dataset-empty').hidden = state.cases.length > 0;
    $('eval-dataset-empty').textContent = state.cases.length ? '' : '暂无测试题目。';
    if (dataset.source_deleted) {
      target.append(make('span', '原数据源已永久删除 · 测试集仅保留历史记录', 'dataset-state warning'));
    } else if (dataset.source_archived) {
      target.append(make('span', '数据源已归档 · 取消归档后可重新评估', 'dataset-state warning'));
    } else if (!dataset.source_available) {
      target.append(make('span', '数据源不可用 · 测试集保留历史记录', 'dataset-state warning'));
    } else if (dataset.stale) {
      target.append(make('span', '数据源已变化 · 请为当前版本新建测试集', 'dataset-state warning'));
    } else if (dataset.needs_confirmation_count) {
      target.append(make('span', dataset.needs_confirmation_count + ' 道题待确认', 'dataset-state warning'));
    } else if (state.cases.length) {
      const baselineLabel = datasetBaselineLabel(dataset, state.cases);
      if (baselineLabel !== '已确认基准') target.append(make('span', baselineLabel, 'dataset-state ready'));
    }
    target.hidden = !target.childElementCount;
  }

  function renderCases() {
    const list = $('eval-case-list');
    list.replaceChildren();
    for (const selectId of ['eval-category', 'eval-manage-category']) {
      const select = $(selectId);
      if (!select) continue;
      const previousCategory = select.value || 'all';
      select.replaceChildren(make('option', '全部分类'));
      select.options[0].value = 'all';
      for (const category of new Set(state.cases.map((c) => c.category || '自定义'))) {
        const option = make('option', categories[category] || category);
        option.value = category;
        select.append(option);
      }
      select.value = [...select.options].some((option) => option.value === previousCategory) ? previousCategory : 'all';
    }

    for (const item of visibleCases()) {
      const row = make('div', null, 'case-option');
      const checkbox = make('input');
      checkbox.type = 'checkbox';
      checkbox.dataset.caseId = item.id;
      checkbox.checked = state.custom.has(item.id);
      checkbox.setAttribute('aria-label', '选择题目 ' + item.id);
      checkbox.addEventListener('change', () => {
        if (active() || state.busy || state.datasetMutation || state.datasetLoading) {
          checkbox.checked = state.custom.has(item.id);
          return selectionNotice('当前评估或数据操作正在处理中，请稍候。');
        }
        if (state.dataset?.stale || !state.dataset?.source_available || state.dataset?.source_archived) {
          checkbox.checked = state.custom.has(item.id);
          return selectionNotice('当前测试集不可用，无法选择评估题目。');
        }
        if (checkbox.checked && (item.needs_confirmation || (item.reference_sql && !item.expected_result))) {
          checkbox.checked = false;
          return selectionNotice('这道题尚未确认参考结果，不能参与评估。');
        }
        if (checkbox.checked) state.custom.add(item.id);
        else state.custom.delete(item.id);
        updateConfig();
      });
      const main = make('div', null, 'case-option-main');
      main.append(make('strong', '第 ' + (state.cases.indexOf(item) + 1) + ' 题'), make('span', item.question));
      const meta = make('div', null, 'case-option-meta');
      meta.append(make('span', item.category || '自定义', 'case-category'));
      if (item.needs_confirmation || (item.reference_sql && !item.expected_result)) {
        meta.append(make('span', '待确认', 'case-pending'));
      } else if (!item.reference_sql) {
        meta.append(make('span', '探索题', 'case-unscored'));
      } else {
        meta.append(
          make('span', item.answer_format === 'none' ? 'SQL 评分' : item.answer_format === 'scalar' ? '单值' : '表格', 'case-format')
        );
      }
      const actions = make('div', null, 'case-option-actions');
      const edit = make('button', '编辑', 'text-button');
      edit.type = 'button';
      edit.dataset.caseEdit = item.id;
      const remove = make('button', '删除', 'text-button danger');
      remove.type = 'button';
      remove.dataset.caseDelete = item.id;
      actions.append(edit, remove);
      row.append(checkbox, main, meta, actions);
      list.append(row);
    }
    renderDatasetMeta();
    renderManageSummary();
    updateConfig();
  }

  function renderManageSummary() {
    if (!workbench) return;
    const counts = datasetBaselineCounts(state.cases);
    $('eval-manage-case-summary').textContent =
      state.cases.length + ' 道题 · 已确认 ' + counts.confirmed + ' · 探索 ' + counts.exploratory + ' · 待确认 ' + counts.pending;
    const empty = $('eval-manage-empty');
    if (empty) {
      const visible = visibleCases().length;
      empty.hidden = !state.manageOpen || visible > 0;
      empty.textContent = state.cases.length ? '当前筛选条件下暂无题目。' : '暂无测试题目。';
    }
  }

  function acceptDatasetDetail(dataset, insertSummary = false) {
    const previousId = state.dataset?.id;
    if (previousId && previousId !== dataset.id) state.caseSelections.set(previousId, new Set(state.custom));
    const choices = previousId === dataset.id ? new Set(state.custom) : new Set(state.caseSelections.get(dataset.id) || []);
    state.dataset = dataset;
    if (workbench) {
      const index = state.datasets.findIndex(item => item.id === dataset.id);
      const {cases, ...summary} = dataset;
      if (index >= 0) state.datasets[index] = summary;
      else if (insertSummary) state.datasets.unshift(summary);
      if (insertSummary) state.datasets.sort((a, b) => (b.updated_at || '').localeCompare(a.updated_at || ''));
    }
    state.cases = dataset.cases || [];
    state.custom = new Set(
      state.cases.filter(c => choices.has(c.id) && !c.needs_confirmation && !(c.reference_sql && !c.expected_result)).map(c => c.id)
    );
    renderDatasetSelector();
    renderCases();
  }

  async function loadDataset(id) {
    if (state.datasetMutation && id !== state.datasetMutation.datasetId) {
      renderDatasetSelector();
      updateConfig();
      return;
    }
    const generation = ++state.datasetGeneration;
    if (!id) {
      state.datasetLoading = false;
      if (state.dataset) state.caseSelections.set(state.dataset.id, new Set(state.custom));
      state.dataset = null;
      state.cases = [];
      state.custom.clear();
      renderDatasetSelector();
      renderCases();
      return;
    }
    state.datasetLoading = true;
    if (workbench) updateConfig();
    try {
      const data = await api('/api/evaluation/datasets/' + encodeURIComponent(id));
      if (destroyed || generation !== state.datasetGeneration || data.dataset.source_id !== state.sourceId) return;
      acceptDatasetDetail(data.dataset);
    } finally {
      if (!destroyed && generation === state.datasetGeneration) { state.datasetLoading = false; if (workbench) updateConfig(); }
    }
  }

  async function loadDatasetCatalog(preferredId, reloadToken = null) {
    const [sources, datasets] = await Promise.all([api('/api/sources'), api('/api/evaluation/datasets')]);
    if (destroyed) return;
    state.datasets = datasets.items || [];
    const registered = sources || [];
    const usedIds = new Set(state.datasets.map((item) => item.source_id));
    state.sources = registered.filter((source) => !source.archived);
    state.sources.push(...registered.filter((source) => source.archived && usedIds.has(source.id)));
    const historical = new Map();
    for (const item of state.datasets) {
      if (!item.source_available && item.source_id && !state.sources.some((source) => source.id === item.source_id)) {
        historical.set(item.source_id, {
          id: item.source_id,
          name: item.source_name || '原数据源',
          archived: true,
          deleted: Boolean(item.source_deleted),
          unavailable: true,
        });
      }
    }
    state.sources.push(...historical.values());
    // A preferred dataset is authoritative: its source may differ from the
    // currently selected source (for example, when creating from the library).
    const preferredDataset = state.datasets.find((item) => item.id === preferredId);
    if (preferredDataset && state.sources.some((item) => item.id === preferredDataset.source_id)) {
      state.sourceId = preferredDataset.source_id;
    } else if (!state.sources.some((item) => item.id === state.sourceId)) {
      state.sourceId = state.sources.find((item) => item.id === state.dataset?.source_id)?.id || state.sources[0]?.id || null;
    }
    renderSourceSwitcher();
    const allowed = matchingDatasets();
    const preferred = allowed.find((item) => item.id === preferredId)?.id;
    const wanted = preferred || allowed.find((item) => item.id === state.dataset?.id)?.id || allowed[0]?.id || '';
    if (reloadToken && reloadToken === state.datasetMutation) reloadToken.datasetId = wanted;
    await loadDataset(wanted);
    if (!destroyed) renderDatasetLibrary();
  }

  const dialogTriggers = new Map();

  function openDialogWithTrigger(dialogId, trigger) {
    if (destroyed) return;
    dialogTriggers.set(dialogId, trigger || doc.activeElement || null);
    $(dialogId).showModal();
  }

  function configCloseBlocked() {
    return Boolean(state.busy || state.datasetMutation || state.datasetLoading || state.datasetDeleting || state.caseDeleting || state.suggestPending);
  }

  function closeDialogAndRestoreFocus(dialogId, allowPendingMutation = false) {
    const dialog = $(dialogId);
    if (dialogId === 'eval-case-dialog' && !allowPendingMutation && !state.datasetMutation && caseDirty()) {
      void requestDiscard();
      return false;
    }
    if (dialogId === 'eval-case-dialog') abortSuggestConfirmation();
    const mutationDialog = ['eval-dataset-dialog', 'eval-case-dialog', 'eval-manage-dialog'].includes(dialogId);
    const manageBlocked = dialogId === 'eval-manage-dialog' && (state.datasetDeleting || state.caseDeleting || state.suggestPending);
    if (!allowPendingMutation && ((state.datasetMutation && mutationDialog) || manageBlocked || (dialogId === 'eval-create-dialog' && configCloseBlocked()))) {
      notice('当前操作正在处理中，请稍候再关闭。');
      return false;
    }
    if (dialog?.open) dialog.close();
    return true;
  }

  function bindDialogFocusRestore(dialogId) {
    const dialog = $(dialogId);
    if (!dialog) return;
    let generation = 0;
    const closingGenerations = [];
    // Native focus restoration happens before the queued close event.
    dialog.addEventListener('beforetoggle', (event) => {
      if (event.newState === 'open') generation++;
      if (event.newState === 'closed') closingGenerations.push(generation);
    });
    dialog.addEventListener('close', () => {
      const closedGeneration = closingGenerations.shift();
      if (dialog.open || (closedGeneration !== undefined && closedGeneration !== generation)) return;
      if (dialogId === 'eval-dataset-dialog' && !dialog.open) dialogError('dataset', '');
      if (dialogId === 'eval-case-dialog' && !dialog.open) {
        if ($('eval-case-preview-dialog')?.open) {
          dialogTriggers.delete('eval-case-preview-dialog');
          $('eval-case-preview-dialog').close();
        }
        dialogError('case', '');
        abortSuggestConfirmation();
      }
      if (dialogId === 'eval-manage-dialog') {
        state.manageOpen = false;
        const slot = $('eval-case-list-slot');
        const list = $('eval-case-list');
        if (slot && list && list.parentElement !== slot) slot.append(list);
        list?.classList.remove('is-manage-mode');
        if (!destroyed) renderCases();
      }
      const trigger = dialogTriggers.get(dialogId);
      dialogTriggers.delete(dialogId);
      if (dialogId === 'eval-create-dialog' && !destroyed && state.view === 'config' && !dialog.open) {
        setWorkbenchView('history', false);
      }
      const focused = doc.activeElement;
      if (focused?.isConnected && focused !== doc.body && focused !== doc.documentElement &&
          !dialog.contains(focused)) return;
      if (!trigger?.isConnected || typeof trigger.focus !== 'function' ||
          trigger.matches(':disabled, [aria-disabled="true"]') ||
          trigger.closest('[hidden], [inert], [aria-hidden="true"], dialog:not([open])') ||
          trigger.checkVisibility?.({visibilityProperty: true}) === false) return;
      const modals = doc.querySelectorAll('dialog:modal');
      // Only restore within a known active modal; never guess the top of a stack.
      if (modals.length && (modals.length !== 1 || !modals[0].contains(trigger))) return;
      try {
        trigger.focus();
      } catch (_) {
        /* ignore */
      }
    });
    dialog.addEventListener('cancel', (event) => {
      if (dialogId === 'eval-case-dialog' && !state.datasetMutation && caseDirty()) {
        event.preventDefault();
        void requestDiscard();
        return;
      }
      if (state.datasetMutation || (dialogId === 'eval-manage-dialog' && (state.datasetDeleting || state.caseDeleting || state.suggestPending)) || (dialogId === 'eval-create-dialog' && configCloseBlocked())) {
        event.preventDefault();
        notice('当前操作正在处理中，请稍候再关闭。');
      }
    });
    dialog.addEventListener('click', (event) => {
      if (event.target === dialog) closeDialogAndRestoreFocus(dialogId);
    });
  }

  function dialogError(kind, message) {
    const el = $('eval-' + kind + '-error');
    if (!el) return;
    if (env.showFeedback) {
      env.showFeedback(el, message, 'error', {transient: true});
      return;
    }
    el.textContent = message;
    el.hidden = !message;
  }

  function openDatasetDialog(editing, trigger = null, library = null) {
    state.datasetDialogFromLibrary = Boolean(library);
    if (workbench) {
      $('eval-dataset-source-field').hidden = !library;
      $('eval-dataset-source-context').hidden = Boolean(library);
      if (library) {
        const select = $('eval-dataset-source-select');
        select.replaceChildren(...library.sources.map(source => {
          const option = make('option', sourceName(source.id));
          option.value = source.id;
          return option;
        }));
        select.value = library.sources.some(source => source.id === library.preferred) ? library.preferred : library.sources[0].id;
      }
    }
    state.editingDatasetId = editing && state.dataset ? state.dataset.id : null;
    $('eval-dataset-dialog-title').textContent = state.editingDatasetId ? '编辑测试集' : '新建测试集';
    $('eval-dataset-name').value = editing ? state.dataset?.name || '' : '';
    $('eval-dataset-source-name').textContent = sourceName(state.sourceId);
    dialogError('dataset', '');
    openDialogWithTrigger('eval-dataset-dialog', trigger);
    $('eval-dataset-name').focus();
  }

  function updateSavedDatasetRefresh() {
    const panel = $('eval-dataset-refresh');
    if (!panel) return;
    panel.hidden = !savedDatasetRefresh?.failed;
    $('eval-dataset-retry').disabled = Boolean(savedDatasetRefresh?.running);
  }

  async function refreshSavedDataset(refresh) {
    if (!refresh || refresh.running || destroyed) return;
    const {id, sourceId} = refresh;
    const {view, mode, datasetGeneration, datasetMutation, sourceId: selectedSource} = state;
    const selectedId = state.dataset?.id;
    const current = () => !destroyed && savedDatasetRefresh === refresh &&
      state.view === view && state.mode === mode && state.datasetGeneration === datasetGeneration &&
      state.datasetMutation === datasetMutation && state.sourceId === selectedSource && state.dataset?.id === selectedId;
    refresh.running = true;
    updateSavedDatasetRefresh();
    try {
      const [catalog, {dataset}] = await Promise.all([
        api('/api/evaluation/datasets'),
        api('/api/evaluation/datasets/' + encodeURIComponent(id)),
      ]);
      if (!current()) return;
      const listed = catalog.items?.find(item => item.id === id);
      const existing = state.datasets.find(item => item.id === id);
      if (!listed || !existing || listed.source_id !== sourceId ||
          dataset?.id !== id || dataset.source_id !== sourceId ||
          dataset.updated_at < listed.updated_at || dataset.updated_at < existing.updated_at) {
        // Keep the committed version visible if a follow-up read is incomplete or older.
        refresh.failed = true;
        return;
      }
      const restoreFocus = doc.activeElement === $('eval-dataset-retry');
      const {cases, ...summary} = dataset;
      const summaryChanged = snapshotStringify(existing) !== snapshotStringify(summary);
      if (id === selectedId && sourceId === selectedSource) acceptDatasetDetail(dataset, true);
      else if (summaryChanged) state.datasets = state.datasets.map(item => item.id === id ? summary : item);
      savedDatasetRefresh = null;
      if (summaryChanged) renderDatasetLibrary();
      if (restoreFocus) $('eval-library-create')?.focus({preventScroll:true});
    } catch (_) {
      if (current()) refresh.failed = true;
    } finally {
      refresh.running = false;
      if (!destroyed) updateSavedDatasetRefresh();
    }
  }

  async function saveDataset() {
    const name = $('eval-dataset-name').value.trim();
    if (!name) return dialogError('dataset', '请填写测试集名称。');
    const editingId = state.editingDatasetId;
    const fromLibrary = state.datasetDialogFromLibrary;
    const sourceId = fromLibrary ? $('eval-dataset-source-select').value : state.sourceId;
    if (!editingId && !sourceId) return dialogError('dataset', '请先选择数据源。');
    if (fromLibrary && !state.sources.some(s => s.id === sourceId && !s.archived && !s.deleted && !s.unavailable)) {
      return dialogError('dataset', '请选择可用的数据源。');
    }
    const token = beginDatasetMutation(editingId);
    if (!token) return notice('另一个测试集操作正在保存，请稍候。');
    try {
      let data;
      try {
        // Omitting description preserves legacy descriptions on rename.
        data = editingId
          ? await api('/api/evaluation/datasets/' + encodeURIComponent(editingId), {name}, 'PUT')
          : await api('/api/evaluation/datasets', {source_id: sourceId, name});
      } catch (error) {
        if (!destroyed && state.datasetMutation === token && $('eval-dataset-dialog').open) {
          dialogError('dataset', error.message);
        }
        return;
      }
      if (destroyed || state.datasetMutation !== token || state.sourceId !== token.sourceId) return;
      const dataset = data.dataset;
      token.datasetId = dataset.id;
      if (!workbench) {
        closeDialogAndRestoreFocus('eval-dataset-dialog', true);
        state.editingDatasetId = null;
        await loadDatasetCatalog(dataset.id);
        return;
      }
      if (fromLibrary) {
        state.sourceId = dataset.source_id;
        if ($('eval-dataset-filter-source').value) $('eval-dataset-filter-source').value = dataset.source_id;
        $('eval-dataset-search').value = '';
        renderSourceSwitcher();
      }
      // The write reply is authoritative. Refresh cannot decide whether this write succeeded.
      acceptDatasetDetail(dataset, true);
      if (!visibleDatasets().some(item => item.id === dataset.id)) $('eval-dataset-search').value = '';
      renderDatasetLibrary();
      if (state.view === 'datasets' && editingId) {
        const row = [...$('eval-dataset-rows').children].find(el => el.dataset.datasetId === editingId);
        dialogTriggers.set('eval-dataset-dialog', row?.querySelector('[data-dataset-action="edit"]') || $('eval-library-create'));
      }
      closeDialogAndRestoreFocus('eval-dataset-dialog', true);
      state.editingDatasetId = null;
      state.datasetDialogFromLibrary = false;
      notice('');
      const refresh = savedDatasetRefresh = {id: dataset.id, sourceId: dataset.source_id, failed: false, running: false};
      await refreshSavedDataset(refresh);
    } catch (error) {
      if (!destroyed) notice(error.message);
    } finally {
      if (!destroyed) finishDatasetMutation(token);
    }
  }

  async function duplicateDataset() {
    const target = state.dataset;
    if (!target) return;
    const token = beginDatasetMutation(target.id);
    if (!token) return notice('另一个测试集操作正在保存，请稍候。');
    try {
      const data = await api('/api/evaluation/datasets/' + encodeURIComponent(target.id) + '/duplicate', {});
      if (state.datasetMutation !== token || state.sourceId !== token.sourceId) return;
      token.datasetId = data.dataset.id;
      await loadDatasetCatalog(data.dataset.id);
      if (workbench && state.view === 'datasets') focusDatasetAction(data.dataset.id);
      notice(
        data.dataset.needs_confirmation_count
          ? '测试集已复制。数据源版本变化，原参考结果需要逐题重新确认。'
          : '测试集已复制。',
        data.dataset.needs_confirmation_count ? 'warning' : 'success'
      );
    } catch (error) {
      notice(error.message);
    } finally {
      finishDatasetMutation(token);
    }
  }

  async function confirmAction(options, fallbackMessage) {
    if (confirmDialogFn) {
      return Boolean(await confirmDialogFn(options));
    }
    return true;
  }

  function selectionNotice(message) {
    const toast = selectionToastElement();
    if (destroyed) return;
    if (env.showFeedback) {
      env.showFeedback(toast, message, 'error', {transient:true, floating:true, workspace:noticeWorkspace(toast,'error')});
      return;
    }
    notice(message, 'error');
  }

  async function deleteSelectedDatasets(trigger) {
    // Capture visible IDs; an empty selection and any stale receipt are never deletion requests.
    const selectedRows = () => visibleDatasets().filter(d => state.datasetSelection.has(d.id));
    const ids = new Set(selectedRows().map(d => d.id));
    if (!ids.size) return selectionNotice('请选择要删除的测试集');
    const pending = () => state.datasetDeleting || state.datasetMutation || state.datasetLoading || state.busy || active();
    if (pending()) return selectionNotice('当前评估或测试集操作正在处理中，请稍候。');
    if (!confirmDialogFn) return selectionNotice('无法显示确认窗口，未删除测试集。');
    const ok = await confirmAction({
      title: '删除测试集',
      message: '删除选中的 ' + ids.size + ' 个测试集及其题目？此操作不可撤销，不会删除历史报告和数据源。',
      confirmText: '确认删除',
      danger: true,
      trigger,
    });
    if (!ok || destroyed) return;
    const now = selectedRows();
    if (state.view !== 'datasets' || pending() || now.length !== ids.size || now.some(d => !ids.has(d.id))) {
      return selectionNotice('当前操作或选择已变化，未删除测试集。请重新选择。');
    }
    const token = beginDatasetMutation(state.dataset?.id);
    if (!token) return selectionNotice('另一个测试集操作正在处理中，请稍候。');
    state.datasetDeleting = true;
    updateDatasetSelectionActions();
    const deleted = new Set();
    let stopped = null;
    try {
      // Reuse the server's existing per-dataset lock and active-evaluation guard.
      // On a failure, stop; do not retry or delete any remaining ID.
      for (const id of ids) {
        const result = await api('/api/evaluation/datasets/' + encodeURIComponent(id), undefined, 'DELETE');
        if (result?.deleted !== true) throw new Error('服务没有确认删除结果。');
        deleted.add(id);
        state.datasetSelection.delete(id);
        state.caseSelections.delete(id);
        if (state.dataset?.id === id) {
          state.dataset = null;
          state.cases = [];
          state.custom.clear();
        }
      }
    } catch (error) {
      stopped = error;
    } finally {
      try {
        if (!destroyed) {
          state.datasets = state.datasets.filter(d => !deleted.has(d.id));
          renderDatasetSelector();
          renderCases();
          renderDatasetLibrary();
          await loadDatasetCatalog(undefined, token);
        }
      } catch (error) {
        stopped ||= error;
      } finally {
        state.datasetDeleting = false;
        finishDatasetMutation(token);
        if (!destroyed) updateDatasetSelectionActions();
      }
    }
    if (stopped) {
      const progress = deleted.size ? '已确认删除 ' + deleted.size + ' 个测试集。' : '';
      notice(progress + '操作未能完整确认：' + stopped.message, 'error');
      if (stopped.status === 409) requestStatusRefresh();
    } else {
      notice('已删除 ' + deleted.size + ' 个测试集', 'success');
    }
  }

  async function deleteDataset(trigger = null) {
    if (state.datasetDeleting) return notice('删除请求正在处理，请稍候。');
    if (active()) {
      updateConfig();
      return notice('评估任务正在运行或停止中，请等待任务结束后再删除。');
    }
    if (state.busy) {
      updateConfig();
      return notice('正在处理评估操作，请稍后重试。');
    }
    const target = state.dataset;
    const sourceId = state.sourceId;
    const datasetGeneration = state.datasetGeneration;
    const selectedId = $('eval-dataset-select')?.value || '';
    if (!target && !state.datasetLoading) {
      if (state.datasetMutation) return notice('测试集正在保存，请稍候。');
      return selectionNotice('请选择要删除的测试集');
    }
    if (state.datasetLoading || !target || target.source_id !== sourceId || (selectedId && selectedId !== target.id)) {
      return notice('数据源或测试集正在切换，请等待加载完成后再删除。');
    }
    const ok = await confirmAction(
      {
        title: '删除自定义测试集',
        message: '删除测试集「' + target.name + '」？已生成的评估历史报告不会删除。',
        confirmText: '确认删除',
        danger: true,
        trigger: trigger || $('eval-dataset-delete'),
      },
      '删除这个测试集？已生成的评估历史不会删除。'
    );
    if (!ok) return;
    if (state.datasetDeleting) return notice('删除请求正在处理，请稍候。');
    if (active()) {
      updateConfig();
      return notice('评估任务正在运行或停止中，请等待任务结束后再删除。');
    }
    if (state.busy) {
      updateConfig();
      return notice('正在处理评估操作，请稍后重试。');
    }
    const currentSelect = $('eval-dataset-select')?.value || '';
    if (
      state.datasetLoading ||
      state.datasetGeneration !== datasetGeneration ||
      !state.dataset ||
      state.dataset.id !== target.id ||
      state.dataset.source_id !== state.sourceId ||
      state.sourceId !== sourceId ||
      (currentSelect && currentSelect !== target.id)
    ) {
      return notice('当前数据源或测试集已切换，已取消删除操作。');
    }
    state.datasetDeleting = true;
    updateConfig();
    try {
      const id = target.id;
      await api('/api/evaluation/datasets/' + encodeURIComponent(id), undefined, 'DELETE');
      state.caseSelections.delete(id);
      state.dataset = null;
      await loadDatasetCatalog();
      if (workbench && state.view === 'datasets') $('eval-dataset-search').focus({preventScroll:true});
      notice('');
    } catch (error) {
      notice(error.message);
      if (error.status === 409) requestStatusRefresh();
    } finally {
      state.datasetDeleting = false;
      updateConfig();
    }
  }

  let caseDraftId = null;
  let originalCase = null;
  let originalDraft = '';
  let boundQuestion = '';
  let boundSql = '';
  let discardPending = false;
  let orderExplicit = false;
  let formatExplicit = false;
  const modernEditor = () => state.dataset?.reference_one_click && state.dataset.reference_rules_version === 2;
  const caseQuestion = () => $('eval-case-question').value.trim();
  const sqlText = () => JSON.stringify(readReferenceChecks().map(c => c.sql.replace(/\s+/g, ' ')));
  const draftSignature = () => JSON.stringify([
    caseQuestion(), $('eval-case-format').value, $('eval-case-category').value.trim(), $('eval-case-ordered').checked,
    $('eval-case-tolerance').value, $('eval-case-upgrade-v3')?.checked, readReferenceChecks(),
  ]);

  function caseDirty() {
    return modernEditor() && $('eval-case-dialog').open && originalDraft !== draftSignature();
  }

  async function requestDiscard() {
    if (discardPending) return;
    discardPending = true;
    try {
      const discard = await confirmAction({
        title: '放弃未保存的修改？', message: '关闭后，这次填写的问题和参考答案将不再保留。',
        confirmText: '放弃修改', cancelText: '继续编辑', danger: true, focusCancel: true,
      });
      if (discard && !state.datasetMutation) $('eval-case-dialog').close();
    } finally { discardPending = false; }
  }

  function revision() {
    return modernEditor() && originalCase ? {expected_revision: originalCase.revision ?? 0} : {};
  }

  function scoringOptions() {
    return {ordered: $('eval-case-ordered').checked, tolerance: Number($('eval-case-tolerance').value)};
  }

  function draftScoringVersion() {
    return state.dataset?.default_scoring_version === 3 &&
      (!originalCase || $('eval-case-upgrade-v3')?.checked) ? {scoring_version: 3} : {};
  }

  function validScoringOptions() {
    const value = $('eval-case-tolerance').value;
    if (!modernEditor() || (value !== '' && Number(value) >= 0 && Number(value) <= 1)) return true;
    $('eval-case-advanced').open = true;
    $('eval-case-tolerance').focus();
    dialogError('case', '数值容差应在 0 到 1 之间。');
    return false;
  }

  function savedReference(item) {
    return {question: item.question, checks: item.reference_checks, expected_result: item.expected_result,
      reference_sql: item.reference_sql, answer_format: item.answer_format, confirmed_at: item.confirmed_at,
      reference_review: item.reference_review};
  }

  function referenceReviewText(preview) {
    const review = preview?.reference_review;
    if (!review) return preview && Object.hasOwn(preview, 'confirmed_at') ? '业务核验未记录' : '';
    const labels = [];
    if (review.execution_success) labels.push('查询已执行');
    if (review.recalculation === 'matched') labels.push('复算一致');
    if (review.semantic_status === 'conflict') labels.push('业务口径存在冲突');
    else if (review.semantic_status === 'verified') labels.push('业务口径已核对');
    else if (review.human_reviewed) labels.push('已人工核对');
    else labels.push('待人工核对业务口径');
    return labels.join(' · ');
  }

  function describeReference(preview) {
    const host = $('eval-case-outline');
    if (!host || !modernEditor()) return;
    host.replaceChildren();
    const parts = preview?.checks || [];
    host.hidden = !parts.length && !preview?.expected_result;
    if (host.hidden) return;
    const items = parts.length ? parts : [{label: '参考结果', expected_result: preview.expected_result}];
    const format = preview.answer_format === 'scalar' ? '单值回答' : '表格回答';
    host.append(make('strong', items.length + ' 个检查项 · ' + format + (scoringOptions().ordered ? ' · 按顺序核对' : '')));
    for (const [index, part] of items.entries()) {
      const result = part.expected_result;
      const row = make('button', null, 'case-outline-row');
      row.type = 'button';
      const info = make('span');
      info.append(make('span', part.label));
      if (part.purpose && part.purpose !== part.label) info.append(make('small', part.purpose));
      let value = '待核对';
      if (!part.error && result) {
        value = result.rows.length === 1 && result.columns.length === 1
          ? result.rows[0][0] ?? 'NULL' : result.rows.length + ' 行 · ' + result.columns.length + ' 列';
      }
      row.append(info, make('strong', value));
      row.addEventListener('click', () => showReferenceResults(preview, index, row));
      host.append(row);
    }
  }

  function newCheckId() {
    return [...globalThis.crypto.getRandomValues(new Uint8Array(16))]
      .map(value => value.toString(16).padStart(2, '0')).join('');
  }

  function referenceRows() {
    return [$('eval-case-primary-check'), ...$('eval-case-extra-checks').children];
  }

  function readReferenceChecks() {
    return referenceRows().map((row, i) => ({
      id: row.dataset.checkId,
      label: (i ? row.querySelector('input') : $('eval-case-check-label')).value.trim(),
      sql: (i ? row.querySelector('textarea') : $('eval-case-sql')).value.trim(),
    }));
  }

  function withNumberedLabels(checks) {
    const occupied = new Set(checks.map(check => (check.label || '').toLowerCase()).filter(Boolean));
    return checks.map((check, i) => {
      if (check.label) return check;
      const base = '检查项 ' + (i + 1);
      let label = base;
      for (let suffix = 2; occupied.has(label.toLowerCase()); suffix += 1) label = base + '（' + suffix + '）';
      occupied.add(label.toLowerCase());
      return { ...check, label };
    });
  }

  function markReferenceRow(row, status, error = '') {
    const note = row === $('eval-case-primary-check') ? $('eval-case-primary-check-note')
      : row.querySelector('[data-check-note]');
    note.textContent = error || ({
      candidate: '候选，尚未预览', success: '只读预览成功',
      missing: '未覆盖：请补参考 SQL', failed: '这项候选查询未成功，请检查 SQL 后预览',
    }[status] || '');
    note.hidden = !note.textContent;
    note.classList.toggle('is-reference-warning', ['missing', 'failed', 'duplicate'].includes(status));
  }

  function refreshReferenceRows() {
    const rows = referenceRows();
    rows.forEach((row, i) => {
      const input = i ? row.querySelector('input') : $('eval-case-check-label');
      input.hidden = i === 0 && rows.length === 1 && !input.value && row.dataset.forceCheck !== 'true';
      input.setAttribute('aria-label', '检查项 ' + (i + 1) + ' 名称');
      if (i) row.querySelector('textarea').setAttribute('aria-label', '检查项 ' + (i + 1) + ' 参考 SQL');
    });
  }

  function appendReferenceCheck(spec = {}, focus = false) {
    const row = make('div', null, 'case-reference-check');
    const header = make('div', null, 'case-sql-heading');
    const input = make('input', null, 'form-input');
    input.maxLength = 60;
    input.placeholder = '留空自动命名';
    input.value = spec.label || '';
    const sql = make('textarea', null, 'form-textarea mono');
    sql.rows = 3;
    sql.maxLength = 16384;
    sql.spellcheck = false;
    sql.placeholder = '填写该项的只读查询';
    sql.value = spec.sql || '';
    const remove = make('button', '移除', 'btn-secondary compact-btn');
    remove.type = 'button';
    remove.addEventListener('click', () => {
      row.remove();
      if (modernEditor()) editReferenceDraft();
      else invalidateCaseDraft();
      refreshReferenceRows();
      $('eval-case-add-check').focus();
    });
    header.append(input, remove);
    const note = make('p', null, 'form-hint');
    note.dataset.checkNote = '';
    row.append(header, sql, note);
    row.dataset.checkId = spec.id || newCheckId();
    $('eval-case-extra-checks').append(row);
    markReferenceRow(row, spec.status);
    refreshReferenceRows();
    if (focus) input.focus();
    return row;
  }

  function fillReferenceChecks(checks, unassigned = [], {openPool = false} = {}) {
    const first = checks[0] || {};
    const primary = $('eval-case-primary-check');
    primary.dataset.checkId = first.id || newCheckId();
    primary.dataset.forceCheck = first.id || first.unverified ? 'true' : 'false';
    $('eval-case-check-label').value = first.label || '';
    $('eval-case-sql').value = first.sql || '';
    markReferenceRow(primary, first.status);
    $('eval-case-extra-checks').replaceChildren();
    for (const check of checks.slice(1)) appendReferenceCheck(check);
    const host = $('eval-case-extra-candidates');
    host.replaceChildren();
    host.hidden = !unassigned.length;
    if (unassigned.length) {
      const details = make('details', null, 'case-reference-check');
      details.open = openPool;
      details.append(make('summary', '未分配的候选 SQL（' + unassigned.length + '）'));
      for (const [index, item] of unassigned.entries()) {
        const button = make('button', '加入检查项', 'btn-secondary compact-btn');
        button.type = 'button';
        button.setAttribute('aria-label', '将候选 SQL ' + (index + 1) + ' 加入检查项');
        const block = make('div', null, 'case-reference-check');
        block.append(make('pre', item.sql), button);
        button.addEventListener('click', () => {
          const rows = readReferenceChecks();
          const labelTaken = rows.some(check => check.label.toLowerCase() === (item.label || '').toLowerCase());
          const candidate = labelTaken ? {...item, label:''} : item;
          if (rows.length === 1 && !rows[0].sql && !rows[0].label) {
            const label = $('eval-case-check-label');
            label.value = candidate.label || '';
            $('eval-case-sql').value = candidate.sql;
            $('eval-case-primary-check').dataset.forceCheck = 'true';
            refreshReferenceRows();
            label.focus();
          } else {
            appendReferenceCheck(candidate, true);
          }
          block.remove();
          host.hidden = !details.querySelector('button');
          invalidateCaseDraft();
        });
        details.append(block);
      }
      host.append(details);
    }
    refreshReferenceRows();
  }

  function clearCasePreview() {
    state.dialogGeneration += 1;
    state.preview = null;
    state.referenceView = null;
    state.activePreviewSeq = 0;
    showDuplicateReview(null);
    showBusinessReview(null);
    describeReference(null);
    $('eval-case-preview-result').hidden = true;
    $('eval-case-preview-result').replaceChildren();
    $('eval-case-preview-state').title = '';
    $('eval-case-preview-state').textContent = state.dataset?.reference_one_click ? '尚未生成' : '尚未预览';
    for (const row of referenceRows()) markReferenceRow(row, '');
  }

  function showDuplicateReview(preview) {
    const review = $('eval-case-duplicate-review');
    if (!review) return;
    const duplicateIds = new Set((preview?.duplicate_check_groups || []).flat());
    review.hidden = !duplicateIds.size;
    $('eval-case-keep-duplicates').checked = false;
    for (const row of referenceRows()) {
      if (duplicateIds.has(row.dataset.checkId)) markReferenceRow(row, 'duplicate', '参考查询重复。');
    }
  }

  function setCoverageReview(required) {
    const box = $('eval-case-coverage-review');
    if (!box) return;
    box.hidden = !required;
    $('eval-case-coverage-checked').checked = false;
  }

  function showBusinessReview(preview) {
    const button = $('eval-case-confirm');
    if (preview?.reference_review?.semantic_status === 'conflict') {
      button.disabled = true;
      button.dataset.referenceConflict = 'true';
    } else if (button?.dataset.referenceConflict) {
      button.disabled = false;
      delete button.dataset.referenceConflict;
    }
    if (!preview || preview.reference_review) {
      setCoverageReview(Boolean(preview?.ready && preview.preview_id && preview.reference_review?.semantic_status === 'pending'));
    }
  }

  function invalidateCaseDraft() {
    const checked = $('eval-case-coverage-checked');
    if (checked) checked.checked = false;
    clearCasePreview();
    if (modernEditor()) $('eval-case-confirm').textContent = '确认参考结果';
  }

  function openCaseDialog(caseId, trigger = null) {
    if (!state.dataset) return selectionNotice('请先选择自定义测试集。');
    if (active() || state.busy || state.datasetMutation || state.datasetLoading) return notice('当前评估或数据操作正在处理中，请稍候。');
    if (state.dataset.stale || !state.dataset.source_available || state.dataset.source_archived) {
      return notice('当前数据源版本不可用，请恢复数据源，或用当前版本新建测试集。');
    }
    const item = state.cases.find((c) => c.id === caseId);
    originalCase = item || null;
    orderExplicit = false;
    formatExplicit = false;
    const modern = modernEditor();
    const format = $('eval-case-format');
    const settings = $('eval-case-settings');
    const advanced = $('eval-case-advanced');
    if (modern && !format.querySelector('option[value="auto"]')) {
      const auto = make('option', '自动判断');
      auto.value = 'auto';
      format.prepend(auto);
      settings.append(format.closest('.case-form-row'), $('eval-case-options'));
    } else if (!modern && format.querySelector?.('option[value="auto"]')) {
      format.querySelector('option[value="auto"]').remove();
      advanced.before(settings.querySelector('.case-form-row'));
      $('eval-case-coverage-review').after($('eval-case-options'));
    }
    state.editingCaseId = item?.id || null;
    $('eval-case-dialog-title').textContent = item ? '编辑测试题' : '添加测试题';
    $('eval-case-question').value = item?.question || '';
    $('eval-case-category').value = item?.category || '自定义';
    const legacyFormat = Boolean(item && !['scalar', 'table'].includes(item.answer_format));
    format.value = legacyFormat && !modern ? '' : (!legacyFormat && item?.answer_format || (modern ? 'auto' : 'table'));
    $('eval-case-legacy-format').hidden = !legacyFormat || modern;
    $('eval-case-tolerance').value = String(item?.tolerance ?? 0.000001);
    $('eval-case-ordered').checked = Boolean(item?.ordered);
    const upgrade = $('eval-case-upgrade-v3');
    if (upgrade) {
      upgrade.checked = false;
      $('eval-case-upgrade-review').hidden = state.dataset.default_scoring_version !== 3 ||
        !item || (item.scoring_version ?? 1) === 3 || !(item.reference_sql || item.expected_result);
    }
    caseDraftId = newCheckId();
    setCoverageReview(false);
    clearCasePreview();
    state.generatedUnverified = false;
    state.referenceDraftIsBound = Boolean(item?.reference_sql || item?.reference_checks?.length);
    state.referenceDraftStale = false;
    const oneClick = Boolean(state.dataset.reference_one_click);
    if (advanced) advanced.open = !oneClick;
    const referenceLabel = $('eval-case-reference-label');
    if (referenceLabel) referenceLabel.textContent = oneClick ? '参考答案' : '参考 SQL';
    $('eval-case-preview').textContent = oneClick ? '查看参考答案' : '预览参考结果';
    const suggestLabel = $('eval-case-suggest')?.querySelector('span');
    if (suggestLabel) suggestLabel.textContent = oneClick ? 'AI 生成参考答案' : 'AI 生成 SQL';
    fillReferenceChecks(item?.reference_checks?.length
      ? item.reference_checks : [{ sql: item?.reference_sql || '' }]);
    boundQuestion = caseQuestion();
    boundSql = sqlText();
    originalDraft = draftSignature();
    const saved = modern && item?.expected_result && !item.needs_confirmation;
    $('eval-case-confirm').textContent = saved ? '保存修改' : '确认参考结果';
    if (modern) {
      $('eval-case-intro').textContent = saved
        ? '这里展示上次确认的答案。修改问题后，请重新生成。'
        : '只需填写问题，系统会自动整理检查项和回答格式。';
      $('eval-case-preview').textContent = '查看参考答案';
      if (saved) {
        state.referenceView = savedReference(item);
        const date = item.confirmed_at?.slice(0, 10);
        $('eval-case-preview-state').textContent = ['已确认', date, referenceReviewText(state.referenceView)]
          .filter(Boolean).join(' · ');
        describeReference(state.referenceView);
      }
    }
    dialogError('case', '');
    openDialogWithTrigger('eval-case-dialog', trigger);
    $('eval-case-question').focus();
  }

  let suggestConfirmation = null;

  function abortSuggestConfirmation() {
    suggestConfirmation?.abort();
  }

  async function requestSuggestSql(event) {
    if (destroyed || suggestConfirmation) return;
    if (!validScoringOptions()) return;
    if (!state.dataset) return dialogError('case', '请先选择自定义测试集。');
    if (state.dataset.reference_protocol !== 2 || !state.dataset.reference_uncapped_checks) {
      return dialogError('case', '更新本地 DataLens 服务后再使用新版参考 SQL。');
    }
    const question = $('eval-case-question').value.trim();
    if (!question) return dialogError('case', '请先填写用户问题。');
    if (state.suggestPending) return dialogError('case', 'SQL 正在生成，请稍候。');
    if (state.activePreviewSeq) return dialogError('case', '参考结果正在预览，请稍候。');
    if (!confirmDialogFn) return dialogError('case', '无法显示生成确认窗口，请稍后重试。');

    const datasetId = state.dataset.id;
    const generation = state.dialogGeneration;
    const controller = new AbortController();
    suggestConfirmation = controller;
    const isCurrent = () => !destroyed && !controller.signal.aborted && $('eval-case-dialog').open &&
      state.dataset?.id === datasetId && state.dialogGeneration === generation &&
      $('eval-case-question').value.trim() === question;
    try {
      const confirmed = await confirmDialogFn({
        title: state.dataset.reference_one_click ? '确认生成参考答案' : '确认生成 SQL',
        message: (modernEditor() && readReferenceChecks().some(c => c.sql)
          ? '生成成功后将替换当前草稿中的参考答案，已保存的原题不受影响。' : '') +
          '生成可能消耗模型用量（Token），实际费用以供应商的计费规则为准。',
        confirmText: '确认生成',
        focusCancel: true,
        trigger: event?.currentTarget || $('eval-case-suggest'),
        signal: controller.signal,
      });
      if (confirmed && isCurrent()) return executeSuggestSql();
    } catch (_) {
      if (isCurrent()) dialogError('case', '无法显示生成确认窗口，请稍后重试。');
    } finally {
      if (suggestConfirmation === controller) suggestConfirmation = null;
    }
  }

  let suggestCounter = 0;

  async function executeSuggestSql() {
    if (state.suggestPending) return dialogError('case', 'SQL 正在生成，请稍候。');
    if (!state.dataset) return dialogError('case', '请先选择自定义测试集。');
    const question = $('eval-case-question').value.trim();
    if (!question) return dialogError('case', '请先填写用户问题。');
    const button = $('eval-case-suggest');
    const label = button.querySelector('span');
    const datasetId = state.dataset.id;
    const generation = ++state.dialogGeneration;
    const mySuggestSeq = ++suggestCounter;
    state.activeSuggestSeq = mySuggestSeq;

    state.suggestPending = true;
    state.preview = null;
    showBusinessReview(null);
    showDuplicateReview(null);
    $('eval-case-preview-result').hidden = true;
    $('eval-case-preview-result').replaceChildren();
    $('eval-case-preview-state').title = '';
    const oneClick = Boolean(state.dataset.reference_one_click);
    const format = $('eval-case-format')?.value;
    state.referenceView = null;
    $('eval-case-preview-state').textContent = oneClick ? '正在生成并核验参考答案…' : '正在生成候选 SQL…';
    button.setAttribute('aria-busy', 'true');
    if (label) label.textContent = '生成中…';
    dialogError('case', '');

    try {
      if (oneClick && !format) throw new Error('请选择单值回答或表格回答。');
      const draftChecks = readReferenceChecks();
      const keepPlan = draftChecks.length > 1 || draftChecks[0].label ||
        $('eval-case-primary-check').dataset.forceCheck === 'true';
      // Names from an earlier question must not constrain a new plan.
      const keepNames = keepPlan && (!modernEditor() || !state.referenceDraftIsBound || question === boundQuestion);
      const checks = keepNames ? draftChecks.map(({ id, label, sql }) =>
        modernEditor() ? { id, label, sql } : { id, label }) : [];
      const body = { question, checks };
      if (oneClick) Object.assign(body, {
        answer_format: format, draft_id: caseDraftId, case_id: state.editingCaseId,
        ...(modernEditor() ? {...revision(), ...scoringOptions(), ...draftScoringVersion()} : {}),
      });
      const data = await api(
        '/api/evaluation/datasets/' + encodeURIComponent(datasetId) + '/cases/suggest-sql',
        body
      );
      if (generation !== state.dialogGeneration || !$('eval-case-dialog').open || state.dataset?.id !== datasetId) return;
      if (oneClick) {
        if (!data.preview) throw new Error('当前服务尚未加载自动核验，请更新本地服务。');
        const ready = Boolean(data.preview.ready && data.preview.preview_id && !data.coverage_unverified);
        const keepDraft = modernEditor() && !ready && draftChecks.some(c => c.sql);
        state.generatedUnverified = !ready;
        state.referenceDraftIsBound = true;
        state.referenceDraftStale = false;
        setCoverageReview(false);
        if (!keepDraft) fillReferenceChecks(data.checks || []);
        boundQuestion = caseQuestion();
        boundSql = sqlText();
        state.referenceView = data.preview;
        state.preview = ready ? data.preview : null;
        describeReference(data.preview);
        $('eval-case-preview-state').title = data.local_only ? '本机计算' : data.model || '';
        $('eval-case-confirm').textContent = '确认参考结果';
        const rows = referenceRows();
        (keepDraft ? [] : data.preview.checks || []).forEach((part, i) => {
          if (rows[i]) markReferenceRow(rows[i], part.status, part.error);
        });
        showDuplicateReview(state.preview);
        showBusinessReview(data.preview);
        $('eval-case-preview-state').textContent = [
          keepDraft && '未替换原稿',
          referenceReviewText(data.preview),
          ready && data.local_only && '未调用模型',
          data.preview.reason || data.reference_failure?.message || (ready ? '' : '暂无有效确认票据。'),
        ].filter(Boolean).join(' · ');
        return;
      }
      const suggestions = Array.isArray(data.checks) && data.checks.length
        ? data.checks : data.sql ? [{ sql: data.sql, status: 'candidate' }] : [];
      const pool = Array.isArray(data.unassigned) ? data.unassigned : [];
      if (!suggestions.length && !pool.length) throw new Error('未生成候选 SQL，请手动填写。');
      const userDraft = new Map(draftChecks.map(item => [item.id, item]));
      const merged = suggestions.map(item => item.status === 'missing' && userDraft.get(item.id)?.sql
        ? {...item, sql:userDraft.get(item.id).sql} : item);
      const needsReview = Boolean(data.coverage_unverified || data.generation_incomplete);
      fillReferenceChecks(data.checks?.length ? withNumberedLabels(merged) : merged, pool, {openPool:needsReview});
      setCoverageReview(needsReview);
      const status = $('eval-case-preview-state');
      status.title = data.model || '';
      const unfinished = suggestions.filter(item => ['missing', 'failed'].includes(item.status)).length;
      status.textContent = data.generation_incomplete ? '生成未完成，已保留候选 SQL，请核对并补齐检查项。'
        : !suggestions.length ? '未识别出检查清单，请从候选 SQL 中加入需要的检查项。'
        : unfinished ? unfinished + ' 项需要补充或修正'
        : '候选 SQL 已生成' + (data.model ? ' · ' + compactModelText(runModelLabel(data.model)) : '')
          + '，请按题意核对覆盖范围并预览。';
    } catch (error) {
      if (generation === state.dialogGeneration && $('eval-case-dialog').open) {
        $('eval-case-preview-state').textContent = modernEditor()
          ? '已保留草稿。' + error.message : '生成失败 · 草稿未改变';
        dialogError('case', error.message);
      }
    } finally {
      if (state.activeSuggestSeq === mySuggestSeq) {
        state.activeSuggestSeq = 0;
        state.suggestPending = false;
        button.removeAttribute('aria-busy');
        if (label) label.textContent = oneClick ? 'AI 生成参考答案' : 'AI 生成 SQL';
      }
    }
  }

  let previewCounter = 0;

  function renderReferenceTable(target, result, label = '参考结果表格') {
    const columnCount = result.columns.length;
    const rowCount = result.rows.length;
    const visibleResult = rowCount > 5 ? { ...result, rows: result.rows.slice(0, 5) } : result;
    const summary = rowCount === 0
      ? '结果为空 · 0 行 · ' + columnCount + ' 列'
      : rowCount > 5
        ? '共 ' + rowCount + ' 行 · ' + columnCount + ' 列，仅展示前 5 行'
        : rowCount + ' 行 · ' + columnCount + ' 列';
    target.append(make('p', summary, 'hint'));
    const table = evidenceTable(visibleResult);
    table.tabIndex = 0;
    table.setAttribute('role', 'region');
    table.setAttribute('aria-label', label);
    target.append(table);
  }

  function showReferenceResults(preview, initialIndex = null, trigger = $('eval-case-preview')) {
    const target = $('eval-case-preview-result');
    const parts = preview.checks?.length ? preview.checks : [{
      label: '参考结果', sql: preview.reference_sql, expected_result: preview.expected_result,
    }];
    target.replaceChildren();
    target.className = 'case-preview-result is-checklist';
    target.hidden = false;
    const problem = preview.reason || parts.find(c => c.error)?.error;
    const summary = make('div', null, 'reference-summary');
    const description = preview.confirmed_at ? '已确认 · ' + preview.confirmed_at.slice(0, 10)
      : problem ? '待核对' : '共 ' + parts.length + ' 项';
    summary.append(make('strong', description), make('span', preview.question));
    const evidence = referenceReviewText(preview);
    if (evidence) summary.append(make('span', evidence));
    target.append(summary);
    if (problem) target.append(make('p', problem, 'hint is-reference-warning'));
    const button = (text, action, cls = 'text-button') => {
      const el = make('button', text, cls);
      el.type = 'button';
      el.addEventListener('click', action);
      return el;
    };
    function section(part, index) {
      const block = make('section', null, 'case-reference-section');
      const name = part.label || '结果 ' + (index + 1);
      const title = make('h3', name);
      title.tabIndex = -1;
      block.append(title);
      if (part.purpose && part.purpose !== name) block.append(make('p', part.purpose, 'hint'));
      if (part.error) block.append(make('p', part.error, 'hint is-reference-warning'));
      const result = part.expected_result;
      if (result?.columns.length === 1 && result.rows.length === 1) {
        const value = make('div', null, 'reference-value');
        value.append(make('span', result.columns[0]), make('strong', result.rows[0][0] ?? 'NULL'));
        block.append(value);
      } else if (result) {
        const rows = result.rows.length;
        const line = make('div', null, 'case-sql-heading');
        line.append(make('span', rows + ' 行 · ' + result.columns.length + ' 列', 'hint'));
        let grid;
        function display(full) {
          const table = evidenceTable(full ? result : {...result, rows: result.rows.slice(0, 5)});
          table.tabIndex = 0;
          table.setAttribute('role', 'region');
          table.setAttribute('aria-label', name + '参考结果');
          if (grid) grid.replaceWith(table);
          else block.append(table);
          grid = table;
        }
        if (rows > 5) {
          const more = button('查看全部 ' + rows + ' 行', () => {
            const full = more.getAttribute('aria-expanded') !== 'true';
            more.setAttribute('aria-expanded', String(full));
            more.textContent = full ? '只看前 5 行' : '查看全部 ' + rows + ' 行';
            display(full);
          });
          more.setAttribute('aria-expanded', 'false');
          line.append(more);
        }
        block.append(line);
        display(false);
      }
      if (part.sql) {
        const sql = make('details', null, 'reference-sql');
        sql.append(make('summary', '查看参考 SQL'));
        sql.addEventListener('toggle', () => {
          if (sql.open && !sql.querySelector('pre')) sql.append(make('pre', part.sql));
        });
        block.append(sql);
      }
      return block;
    }

    const shortList = parts.length <= 3 && !parts.some(p => parts.length > 1 && p.expected_result?.rows.length > 5);
    if (shortList) {
      parts.forEach((item, index) => target.append(section(item, index)));
    } else {
      const layout = make('div', null, 'reference-browser');
      const nav = make('nav', null, 'reference-catalog');
      nav.setAttribute('aria-label', '检查项目录');
      const detail = make('div', null, 'reference-detail');
      layout.append(nav, detail);
      target.append(layout);
      const buttons = parts.map((part, i) => {
        const entry = button(part.label, () => select(i, true), 'reference-entry');
        const result = part.expected_result;
        const value = result?.rows.length === 1 && result.columns.length === 1
          ? String(result.rows[0][0] ?? 'NULL') : (result?.rows.length ?? 0) + ' 行';
        entry.append(make('small', part.error || !result ? '待核对' : value));
        nav.append(entry);
        return entry;
      });
      function select(index, moveFocus) {
        buttons.forEach((entry, i) => entry.setAttribute('aria-current', String(i === index)));
        const back = button('返回目录', () => {
          layout.classList.remove('is-detail');
          buttons[index].focus();
        }, 'text-button reference-back');
        const block = section(parts[index], index);
        const actions = make('div', null, 'reference-paging');
        if (index > 0) actions.append(button('上一项', () => select(index - 1, true)));
        actions.append(make('span', (index + 1) + ' / ' + parts.length, 'hint'));
        if (index + 1 < parts.length) actions.append(button('下一项', () => select(index + 1, true)));
        detail.replaceChildren(back, block, actions);
        detail.scrollTop = 0;
        if (moveFocus) {
          layout.classList.add('is-detail');
          block.querySelector('h3').focus({preventScroll: true});
          buttons[index].scrollIntoView({block: 'nearest'});
        }
      }
      select(initialIndex ?? Math.max(0, parts.findIndex(c => c.error)), false);
      if (initialIndex !== null) layout.classList.add('is-detail');
    }
    openDialogWithTrigger('eval-case-preview-dialog', trigger);
    $('eval-case-preview-close').focus();
    target.scrollTop = 0;
    if (initialIndex !== null && shortList) {
      target.querySelectorAll('section')[initialIndex]?.scrollIntoView({block:'nearest'});
    }
  }

  function showCaseReference(preview) {
    if (modernEditor()) return showReferenceResults(preview);
    const target = $('eval-case-preview-result');
    const results = Array.isArray(preview.checks) ? preview.checks : [];
    target.classList.toggle('is-checklist', Boolean(results.length));
    target.replaceChildren();
    if (preview.reason) target.append(make('p', preview.reason, 'hint is-reference-warning'));
    for (const [i, item] of results.entries()) {
      const part = make('section', null, 'case-reference-section');
      const name = item.label || '检查项 ' + (i + 1);
      part.append(make('h3', name));
      if (item.expected_result) renderReferenceTable(part, item.expected_result, name + '参考结果');
      if (item.error && item.status !== 'success') part.append(make('p', '这部分未能查到可靠结果。', 'hint is-reference-warning'));
      target.append(part);
    }
    if (!results.length && preview.expected_result) renderReferenceTable(target, preview.expected_result);
    target.hidden = false;
    openDialogWithTrigger('eval-case-preview-dialog', $('eval-case-preview'));
    $('eval-case-preview-close').focus();
  }

  async function previewCase(openResult = true) {
    if (!state.dataset) return dialogError('case', '请先选择自定义测试集。');
    if (!validScoringOptions()) return;
    if (state.dataset.reference_protocol !== 2 || !state.dataset.reference_uncapped_checks) {
      return dialogError('case', '更新本地 DataLens 服务后再使用新版参考 SQL。');
    }
    if (state.suggestPending) return dialogError('case', 'SQL 正在生成，请稍候。');
    if (state.activePreviewSeq) return dialogError('case', '参考结果正在预览，请稍候。');
    if (openResult && state.referenceView) {
      showCaseReference(state.referenceView);
      return Boolean(state.preview);
    }
    if (state.referenceDraftStale) return dialogError('case', '题意或回答格式已修改，请重新生成参考答案。');
    if (state.generatedUnverified) return dialogError('case', '参考答案尚未核验完整，请重新生成或在高级设置手动补齐。');
    const question = $('eval-case-question').value.trim();
    const format = $('eval-case-format').value;
    const checks = readReferenceChecks();
    const useChecks = checks.length > 1 || checks[0].label || $('eval-case-primary-check').dataset.forceCheck === 'true';
    if (modernEditor() && !checks.some(c => c.sql)) {
      return dialogError('case', question ? '请先点击“AI 生成参考答案”。' : '请先填写用户问题。');
    }
    if (!question || (!useChecks && !checks[0].sql)) return dialogError('case', '请填写问题和参考 SQL。');
    if (!format) return dialogError('case', '请选择单值回答或表格回答。');
    clearCasePreview();
    const generation = state.dialogGeneration;
    const myPreviewSeq = ++previewCounter;
    state.activePreviewSeq = myPreviewSeq;
    $('eval-case-preview-state').textContent = '正在执行只读预览…';
    // Protocol 2 servers without automatic labels still require a non-empty name.
    // Supply a deterministic, non-colliding title there without a paid model call.
    const payloadChecks = state.dataset.reference_auto_labels ? checks : withNumberedLabels(checks);
    const query = {
      question, answer_format: format, draft_id: caseDraftId, case_id: state.editingCaseId,
      ...(modernEditor() ? {...revision(), ...scoringOptions(), ...draftScoringVersion()} : {}),
      ...(useChecks ? { checks: payloadChecks } : { reference_sql: checks[0].sql }),
    };
    try {
      const data = await api('/api/evaluation/datasets/' + encodeURIComponent(state.dataset.id) + '/cases/preview', query);
      if (generation !== state.dialogGeneration || !$('eval-case-dialog').open) return;
      const preview = data.preview;
      const target = $('eval-case-preview-result');
      const results = Array.isArray(preview.checks) ? preview.checks : [];
      if (useChecks && !results.length) throw new Error('当前服务尚不支持多项参考结果，请更新本地服务后重试。');
      const columns = preview.expected_result?.columns?.length || 0;
      target.classList.toggle('is-checklist', Boolean(results.length));
      target.replaceChildren();
      if (modernEditor()) {
        const rows = referenceRows();
        results.forEach((item, i) => {
          if (!rows[i]) return;
          if (!checks[i].label && item.label && item.status === 'success') {
            rows[i].querySelector('input').value = item.label;
          }
          markReferenceRow(rows[i], item.status, item.error);
        });
      } else if (results.length) {
        if (preview.reason) target.append(make('p', preview.reason, 'hint is-reference-warning'));
        const rows = referenceRows();
        results.forEach((item, i) => {
          const part = make('section', null, 'case-reference-section');
          const name = item.label || '检查项 ' + (i + 1);
          part.append(make('h3', name));
          if (item.sql) part.append(make('pre', item.sql));
          if (item.expected_result) renderReferenceTable(part, item.expected_result, name + '参考结果');
          if (item.error) part.append(make('p', item.error, 'hint is-reference-warning'));
          if (rows[i]) {
            if (item.status === 'success' && !checks[i].label && item.label) {
              const input = i ? rows[i].querySelector('input') : $('eval-case-check-label');
              input.value = item.label;
            }
            markReferenceRow(rows[i], item.status, item.error);
          }
          target.append(part);
        });
      } else if (preview.expected_result) {
        renderReferenceTable(target, preview.expected_result);
      }
      const columnLimit = results.length || modernEditor() ? 20 : 5;
      const ready = preview.ready !== false && Boolean(preview.preview_id) && columns <= columnLimit;
      state.preview = ready ? preview : null;
      showDuplicateReview(state.preview);
      showBusinessReview(preview);
      $('eval-case-preview-state').textContent = [referenceReviewText(preview),
        preview.reason || (ready ? '' : columns > columnLimit ? '参考结果超过评分基准列数上限' : '核验未完成 · 暂不能确认')]
        .filter(Boolean).join(' · ') || '预览成功 · 等待确认';
      dialogError('case', '');
      if (openResult) {
        target.hidden = false;
        if (state.dataset.reference_one_click) showCaseReference(preview);
        else {
          openDialogWithTrigger('eval-case-preview-dialog', $('eval-case-preview'));
          $('eval-case-preview-close').focus();
        }
      }
      if (state.dataset.reference_one_click) state.referenceView = preview;
      if (modernEditor()) {
        boundQuestion = caseQuestion();
        boundSql = sqlText();
        state.referenceDraftIsBound = true;
        describeReference(preview);
        $('eval-case-preview').textContent = '查看参考答案';
      }
      return ready;
    } catch (error) {
      if (generation !== state.dialogGeneration || !$('eval-case-dialog').open) return;
      clearCasePreview();
      $('eval-case-preview-state').textContent = '预览失败';
      dialogError('case', error.message);
    } finally {
      if (state.activePreviewSeq === myPreviewSeq) state.activePreviewSeq = 0;
    }
  }

  async function confirmCase() {
    const target = state.dataset;
    if (!target) return dialogError('case', '请先选择自定义测试集。');
    if (state.suggestPending) return dialogError('case', 'SQL 正在生成，请稍候。');
    if (state.activePreviewSeq) return;
    if (state.referenceDraftStale) return dialogError('case', '题意或回答格式已修改，请重新生成参考答案。');
    if (state.referenceView?.reference_review?.semantic_status === 'conflict') {
      return dialogError('case', state.referenceView.reason || '请修正业务冲突后重新预览。');
    }
    if (state.generatedUnverified) return dialogError('case', '参考答案还没核验完整，不能保存。');
    if (!validScoringOptions()) return;
    if (modernEditor() && originalCase?.expected_result && !originalCase.needs_confirmation && !state.preview &&
        !$('eval-case-upgrade-v3')?.checked &&
        caseQuestion() === originalCase.question && $('eval-case-format').value === originalCase.answer_format &&
        $('eval-case-ordered').checked === Boolean(originalCase.ordered) &&
        scoringOptions().tolerance === (originalCase.tolerance ?? 1e-6) && !state.generatedUnverified) {
      const before = originalCase.reference_checks || [{sql: originalCase.reference_sql}];
      const checks = readReferenceChecks();
      if (checks.length === before.length && checks.every((c, i) =>
          c.sql === before[i].sql.trim() && (!before[i].id || c.id === before[i].id))) {
        const labels = Object.fromEntries(checks.filter((c, i) => before[i].id && c.label !== before[i].label)
          .map(c => [c.id, c.label]));
        return saveCase(target.id, {category: $('eval-case-category').value.trim() || '自定义',
          ...(Object.keys(labels).length ? {labels} : {}), ...revision()}, originalCase.id);
      }
    }
    if (!state.preview) {
      if (modernEditor() && state.referenceView?.reason) return dialogError('case', state.referenceView.reason);
      if (!target.reference_one_click) return dialogError('case', '请先预览并核对所有检查项。');
      if (!readReferenceChecks().some(item => item.sql)) return dialogError('case', '请先生成参考答案。');
      const validated = await previewCase(modernEditor());
      if (modernEditor()) return;
      if (!validated || !$('eval-case-dialog').open || state.dataset?.id !== target.id) return;
    }
    const review = $('eval-case-coverage-review');
    if (review && !review.hidden && !$('eval-case-coverage-checked').checked) {
      review.scrollIntoView({block:'nearest'});
      $('eval-case-coverage-checked').focus();
      return dialogError('case', '请先核对检查项是否覆盖整道题。');
    }
    const hasDuplicates = Boolean(state.preview.duplicate_check_groups?.length);
    if (hasDuplicates && !$('eval-case-keep-duplicates')?.checked) {
      $('eval-case-keep-duplicates')?.focus();
      return dialogError('case', '请移除重复检查项，或确认将其保留为独立检查项。');
    }
    const body = {
      preview_id: state.preview.preview_id,
      draft_id: caseDraftId,
      confirmed: true,
      category: $('eval-case-category').value.trim() || '自定义',
      answer_format: state.preview.answer_format || $('eval-case-format').value,
      ...scoringOptions(), ...revision(),
      ...(state.preview.scoring_version != null ? {scoring_version: state.preview.scoring_version} : {}),
      ...(hasDuplicates ? {keep_duplicate_checks: true} : {}),
      ...(state.preview.reference_review?.semantic_status === 'pending'
        ? {business_reviewed: $('eval-case-coverage-checked').checked} : {}),
    };
    if (state.editingCaseId) body.case_id = state.editingCaseId;
    return saveCase(target.id, body);
  }

  async function saveCase(datasetId, body, metadataId = null) {
    if (active() || state.busy || state.datasetMutation) return dialogError('case', '当前评估或数据操作正在处理中，请稍候。');
    const token = beginDatasetMutation(datasetId);
    if (!token) return notice('另一个测试集操作正在保存，请稍候。');
    let saved = false;
    try {
      const data = await api(
        '/api/evaluation/datasets/' + encodeURIComponent(datasetId) + '/cases/' +
          (metadataId ? encodeURIComponent(metadataId) : 'confirm'), body, metadataId ? 'PUT' : 'POST'
      );
      if (state.datasetMutation !== token || state.sourceId !== token.sourceId) return;
      saved = true;
      const id = data.case.id;
      await loadDatasetCatalog(datasetId);
      if (state.datasetMutation !== token || state.sourceId !== token.sourceId) return;
      state.custom.add(id);
      renderCases();
      dialogError('case', '');
      finishDatasetMutation(token);
      closeDialogAndRestoreFocus('eval-case-dialog', true);
    } catch (error) {
      if (saved) {
        dialogError('case', '');
        finishDatasetMutation(token);
        closeDialogAndRestoreFocus('eval-case-dialog', true);
        notice('题目已保存，但题目列表刷新失败：' + (error?.message || '请稍后重试。'), 'warning');
        return;
      }
      if (modernEditor() && error.previewExpired) {
        clearCasePreview();
        $('eval-case-preview').textContent = '重新预览';
        $('eval-case-preview-state').textContent = '预览已过期，重新预览不会调用模型。';
      }
      dialogError('case', error.message);
    } finally {
      finishDatasetMutation(token);
    }
  }

  async function deleteCase(caseId, trigger = null) {
    if (state.caseDeleting) return notice('删除请求正在处理，请稍候。');
    if (active()) {
      updateConfig();
      return notice('评估任务正在运行或停止中，请等待任务结束后再删除。');
    }
    if (state.busy) {
      updateConfig();
      return notice('正在处理评估操作，请稍后重试。');
    }
    const target = state.dataset;
    const datasetId = target?.id;
    const sourceId = state.sourceId;
    const datasetGeneration = state.datasetGeneration;
    const selectedId = $('eval-dataset-select')?.value || '';
    if (state.datasetLoading || (target && target.source_id !== sourceId) || (selectedId && datasetId && selectedId !== datasetId)) {
      return notice('数据源或测试集正在切换，请等待加载完成后再删除。');
    }
    if (!datasetId) return selectionNotice('请先选择测试集。');
    const item = state.cases.find((c) => c.id === caseId);
    if (!item) return selectionNotice('请选择要删除的测试题。');
    const ok = await confirmAction(
      {
        title: '删除测试题',
        message: '确定删除这道测试题？此操作无法撤销。',
        confirmText: '确认删除',
        danger: true,
        trigger,
      },
      '删除这道测试题？'
    );
    if (!ok) return;
    if (state.caseDeleting) return notice('删除请求正在处理，请稍候。');
    if (active()) {
      updateConfig();
      return notice('评估任务正在运行或停止中，请等待任务结束后再删除。');
    }
    if (state.busy) {
      updateConfig();
      return notice('正在处理评估操作，请稍后重试。');
    }
    const currentSelect = $('eval-dataset-select')?.value || '';
    if (
      state.datasetLoading ||
      state.datasetGeneration !== datasetGeneration ||
      !state.dataset ||
      state.dataset.id !== datasetId ||
      state.dataset.source_id !== state.sourceId ||
      state.sourceId !== sourceId ||
      (currentSelect && currentSelect !== datasetId) ||
      !state.cases.some((item) => item.id === caseId)
    ) {
      return notice('当前数据源或测试集已切换，或这道测试题已不在当前测试集中。请重新选择后再删除。');
    }
    state.caseDeleting = true;
    updateConfig();
    try {
      await api(
        '/api/evaluation/datasets/' + encodeURIComponent(datasetId) + '/cases/' + encodeURIComponent(caseId)
          + (modernEditor() ? '?expected_revision=' + (item.revision ?? 0) : ''),
        undefined,
        'DELETE'
      );
      state.custom.delete(caseId);
      await loadDatasetCatalog(datasetId);
      notice('');
    } catch (error) {
      notice(error.message);
      if (error.status === 409) requestStatusRefresh();
    } finally {
      state.caseDeleting = false;
      updateConfig();
    }
  }

  function selectAllVisibleCases() {
    if (!state.dataset) return;
    if (active() || state.busy || state.datasetMutation || state.datasetLoading) return notice('当前评估或数据操作正在处理中，请稍候。');
    if (state.dataset.stale || !state.dataset.source_available || state.dataset.source_archived) return notice('当前测试集不可用，无法选择评估题目。');
    const selectable = visibleCases().filter(
      (item) => !item.needs_confirmation && !(item.reference_sql && !item.expected_result)
    );
    if (!selectable.some(item => !state.custom.has(item.id))) return;
    for (const item of selectable) state.custom.add(item.id);
    renderCases();
  }

  function clearCaseSelection() {
    if (!state.dataset || !state.custom.size) return;
    if (active() || state.busy || state.datasetMutation || state.datasetLoading) return notice('当前评估或数据操作正在处理中，请稍候。');
    state.custom.clear();
    for (const checkbox of $('eval-case-list').querySelectorAll('input[data-case-id]:checked')) checkbox.checked = false;
    updateConfig();
  }

  function totalMetric(models, name) {
    let passed = 0;
    let total = 0;
    for (const model of models) {
      const metric = model.summary[name];
      if (metric) {
        passed += metric.passed;
        total += metric.total;
      }
    }
    return { passed, total, rate: total ? passed / total : null };
  }

  const percent = (metric) => (metric?.rate === null || metric?.rate === undefined ? 'N/A' : (metric.rate * 100).toFixed(1) + '%');

  function metricCard(id, metric, defaultText) {
    $(id).textContent = percent(metric);
    $(id + '-note').textContent = metric.total ? metric.passed + ' / ' + metric.total + ' 题次 · ' + defaultText : defaultText;
  }

  function statusBadge(status, text) {
    return make(
      'span',
      text || { passed: '通过', failed: '未通过', error: '调用异常', unscored: '仅统计执行', sql_only: '仅评 SQL' }[status] || 'N/A',
      'mini-status ' + status
    );
  }

  function caseStatus(item) {
    if (item.status !== 'sql_only') return { status: item.status };
    if (item.execution_accuracy === true) return { status: 'passed', label: '通过 · 仅评 SQL' };
    if (item.execution_accuracy === false) return { status: 'failed', label: '未通过 · 仅评 SQL' };
    // Older reports may not carry a boolean; do not infer correctness from execution success.
    return { status: 'sql_only' };
  }

  function boolBadge(value) {
    return value === true ? statusBadge('passed', '通过') : value === false ? statusBadge('failed', '未通过') : statusBadge('na', 'N/A');
  }

  function executionBadge(item) {
    if (item.execution_status === 'success') return statusBadge('passed', '成功');
    if (item.execution_status === 'failed') return statusBadge('failed', '失败');
    return statusBadge('na', '未执行');
  }

  function rateCell(metric) {
    const td = make('td', null, 'rate-cell');
    td.append(make('div', percent(metric), 'rate-info'));
    if (metric?.total) {
      td.append(make('small', metric.passed + ' / ' + metric.total, 'rate-sample'));
      if (Number.isFinite(metric.rate)) {
        const track = make('div', null, 'rate-track');
        const fill = make('div', null, 'rate-fill');
        fill.style.width = String(Math.max(0, Math.min(100, metric.rate * 100))) + '%';
        track.append(fill);
        td.append(track);
      }
    }
    return td;
  }

  function comparisonValue(model, sortKey) {
    if (sortKey === 'model') return runModelLabel(model.model).name;
    if (sortKey === 'mean_duration_ms' || sortKey === 'errors') {
      const value = model.summary?.[sortKey];
      return Number.isFinite(value) ? value : null;
    }
    const rate = model.summary?.[sortKey]?.rate;
    return Number.isFinite(rate) ? rate : null;
  }

  function sortedModels(models) {
    const { key: sortKey, direction } = state.comparisonSort;
    const factor = direction === 'asc' ? 1 : -1;
    return models
      .map((model, index) => ({ model, index, value: comparisonValue(model, sortKey) }))
      .sort((a, b) => {
        if (a.value === null && b.value === null) return a.index - b.index;
        if (a.value === null) return 1;
        if (b.value === null) return -1;
        const compared = typeof a.value === 'string' ? a.value.localeCompare(b.value, 'zh-CN') : a.value - b.value;
        return compared * factor || a.index - b.index;
      })
      .map((item) => item.model);
  }

  function updateSortHeaders() {
    doc.querySelectorAll('#eval-comparison [data-sort]').forEach((button) => {
      const isActive = button.dataset.sort === state.comparisonSort.key;
      const th = button.closest('th');
      th.setAttribute('aria-sort', isActive ? (state.comparisonSort.direction === 'asc' ? 'ascending' : 'descending') : 'none');
      button.querySelector('.sort-indicator').textContent = isActive ? (state.comparisonSort.direction === 'asc' ? '↑' : '↓') : '';
    });
  }

  function renderMetricChart(id, models, names, metricKey, duration = false) {
    const target = $(id);
    target.replaceChildren();
    const values = models.map((model) => ({
      label: names.get(model),
      value: duration ? model.summary?.mean_duration_ms : model.summary?.[metricKey]?.rate,
    }));
    const valid = values.map((item) => item.value).filter((value) => Number.isFinite(value));
    if (valid.length < 2) return false;
    const max = duration ? Math.max(1, ...valid) : 1;
    for (const item of values) {
      const row = make('div', null, 'metric-chart-row');
      const name = showModelName(make('span', null, 'metric-chart-model'), item.label);
      const track = make('span', null, 'metric-chart-track');
      const fill = make('span', null, 'metric-chart-fill');
      const available = Number.isFinite(item.value);
      const width = available ? (duration ? (item.value / max) * 100 : item.value * 100) : 0;
      fill.style.width = String(Math.max(0, Math.min(100, width))) + '%';
      track.append(fill);
      const value = available ? (duration ? (item.value / 1000).toFixed(2) + ' s' : (item.value * 100).toFixed(1) + '%') : 'N/A';
      row.append(name, track, make('span', value, 'metric-chart-value'));
      target.append(row);
    }
    return true;
  }

  function renderComparison(models) {
    const body = $('eval-comparison').tBodies[0];
    body.replaceChildren();
    const ordered = sortedModels(models);
    const labels = evaluationModelLabels(models);
    const names = new Map(models.map((model, i) => [model, labels[i]]));
    const evaluatedModelCount = models.filter(model => (model.cases || []).length > 0).length;
    $('comparison-title').textContent = evaluatedModelCount > 1 ? '模型效果对比' : '模型评估指标';
    const chartGrid = $('eval-comparison-charts');
    chartGrid.hidden = evaluatedModelCount < 2;
    for (const model of ordered) {
      const row = make('tr');
      row.append(showModelName(make('td', null, 'model-cell'), names.get(model)));
      for (const k of ['overall', 'execution_success', 'execution_accuracy', 'answer_accuracy', 'repair_within_budget']) {
        row.append(rateCell(model.summary[k]));
      }
      row.append(
        make('td', Number.isFinite(model.summary.mean_duration_ms) ? (model.summary.mean_duration_ms / 1000).toFixed(2) + ' s' : 'N/A'),
        make('td', Number.isFinite(model.summary.errors) ? model.summary.errors : 'N/A')
      );
      body.append(row);
    }
    const charts = [
      ['eval-chart-overall', 'overall', false],
      ['eval-chart-sql', 'execution_accuracy', false],
      ['eval-chart-answer', 'answer_accuracy', false],
      ['eval-chart-duration', 'mean_duration_ms', true],
    ];
    let visibleCharts = 0;
    for (const [id, key, duration] of charts) {
      const visible = evaluatedModelCount > 1 && renderMetricChart(id, ordered, names, key, duration);
      $(id).closest('.comparison-chart-card').hidden = !visible;
      if (visible) visibleCharts += 1;
    }
    chartGrid.hidden = evaluatedModelCount < 2 || visibleCharts === 0;
    updateSortHeaders();
  }

  function runModelLabel(value) {
    const full = String(value || '');
    const parts = /^(.+) \[([^\]]+)\] \/ (.+)$/.exec(full);
    const model = parts?.[3] || full;
    const split = model.lastIndexOf('/');
    const provider = parts?.[1] || '';
    return { full, model, name: model.slice(split + 1) || model, path: split < 0 ? '' : model.slice(0, split),
      provider, providerId: parts?.[2] || '', detail: provider };
  }

  function evaluationModelLabels(models) {
    const groups = new Map();
    const routes = new Map();
    function collect(map, key, row) {
      if (!map.has(key)) map.set(key, []);
      map.get(key).push(row);
      return key;
    }
    const rows = models.map(model => {
      const row = runModelLabel(model.model);
      row.groupKey = collect(groups, JSON.stringify([row.provider, row.name]), row);
      row.routeKey = collect(routes, JSON.stringify([row.provider, row.model]), row);
      return row;
    });
    for (const row of rows) {
      const peers = routes.get(row.routeKey);
      let distinction = '';
      if (peers.length > 1) {
        if (row.providerId && !peers.some(other => other !== row && other.providerId === row.providerId)) {
          for (let length = Math.min(6, row.providerId.length); length <= row.providerId.length; length++) {
            const suffix = row.providerId.slice(-length);
            if (!peers.some(other => other !== row && other.providerId.endsWith(suffix))) {
              distinction = '#' + suffix;
              break;
            }
          }
        }
        if (!distinction) distinction = '第 ' + (peers.indexOf(row) + 1) + ' 个';
      }
      row.detail = [row.provider, groups.get(row.groupKey).length > 1 && row.path, distinction].filter(Boolean).join(' · ');
    }
    return rows;
  }

  function compactModelText(row) {
    return [row?.name, row?.detail].filter(Boolean).join(' · ');
  }

  function showModelName(target, row) {
    const identity = make('span', null, 'eval-model-identity');
    identity.title = row.full;
    identity.append(make('span', row.name, 'eval-model-primary'));
    if (row.detail) identity.append(make('span', row.detail, 'eval-model-secondary'));
    target.append(identity);
    return target;
  }

  function updateModelFilter(models) {
    const select = $('eval-case-model');
    const prev = select.value;
    if (select.options.length === models.length && models.every((m, i) => select.options[i]?.title === m.model)) return;
    select.replaceChildren();
    evaluationModelLabels(models).forEach((row, i) => {
      const option = make('option', row.name);
      option.value = String(i);
      option.title = row.full;
      option.dataset.secondaryLabel = row.detail;
      select.append(option);
    });
    select.value = prev !== '' && models[Number(prev)] ? prev : models.length ? '0' : '';
  }

  function renderCaseTable() {
    const body = $('eval-case-table').tBodies[0];
    const modelIndex = Number($('eval-case-model').value || '0');
    const model = state.run?.models[modelIndex];
    const rows = model?.cases || [];
    const status = $('eval-filter-status').value;
    const query = $('eval-filter-query').value.trim().toLowerCase();
    if (workbench) {
      const signature = JSON.stringify([state.run?.id, modelIndex, status, query, state.run?.case_ids, rows.map(item=>[item.id,item.question,item.category,item.status,item.execution_status,item.execution_accuracy,item.answer_accuracy,item.duration_ms,item.error,item.error_hint])]);
      if (signature === caseTableSignature) return;
      caseTableSignature = signature;
    }
    const focused = workbench && body.contains(doc.activeElement) ? doc.activeElement?.dataset?.detailCase : null;
    const dialogTrigger = workbench ? dialogTriggers.get('eval-detail') : null;
    const dialogCase = dialogTrigger?.dataset?.detailCase;
    body.replaceChildren();
    let count = 0;
    for (const item of rows) {
      const displayed = caseStatus(item);
      const matchesStatus = status === 'all' || (status === 'execution_failed'
        ? item.execution_status === 'failed'
        : status === item.status || status === displayed.status);
      const number = state.run.case_ids.indexOf(item.id) + 1;
      const questionLabel = number > 0 ? '第 ' + number + ' 题' : '—';
      const searchText = [item.id, item.question, questionLabel, number > 0 ? '第'+number+'题 Q'+String(number).padStart(2,'0') : ''].join(' ').toLowerCase();
      if (!matchesStatus || !searchText.includes(query)) continue;
      count++;
      const row = make('tr');
      const sql = make('td');
      const sqlAccuracy = make('td');
      const answer = make('td');
      const st = make('td');
      const action = make('td');
      sql.append(executionBadge(item));
      sqlAccuracy.append(boolBadge(item.status === 'error' ? null : item.execution_accuracy));
      answer.append(boolBadge(item.status === 'error' ? null : item.answer_accuracy));
      st.append(statusBadge(displayed.status, displayed.label));
      if (item.error) st.title = item.error + ' · ' + (item.error_hint || '查看详情');
      const view = make('button', '查看详情', 'text-button');
      view.type = 'button';
      if (workbench) view.dataset.detailCase = JSON.stringify([state.run.id,modelIndex,item.id]);
      view.addEventListener('click', () => showDetail(modelIndex, item.id, view));
      action.append(view);
      const question = make('td', item.question, 'question-cell');
      if (item.question) question.title = item.question;
      row.append(
        make('td', questionLabel),
        question,
        make('td', categories[item.category] || item.category),
        sql,
        sqlAccuracy,
        answer,
        st,
        make('td', (item.duration_ms / 1000).toFixed(2) + ' s'),
        action
      );
      body.append(row);
    }
    $('eval-detail-count').textContent = count + ' / ' + rows.length + ' 道';
    $('eval-case-empty').hidden = Boolean(count);
    if (workbench && (focused || dialogCase)) {
      const buttons = Array.from(body.querySelectorAll('[data-detail-case]'));
      if (focused) (buttons.find(button=>button.dataset.detailCase===focused) || $('eval-filter-query'))?.focus({preventScroll:true});
      if (dialogCase) dialogTriggers.set('eval-detail', buttons.find(button=>button.dataset.detailCase===dialogCase) || $('eval-filter-query'));
    }
  }

  function renderSafety(run) {
    const list = $('eval-attack-list');
    list.replaceChildren();
    const safety = run.safety || [];
    const passed = safety.filter((c) => c.passed === true).length;
    const failed = safety.filter((caseItem) => caseItem.passed !== true).length;
    if (workbench) {
      $('eval-safety-rate').textContent = safety.length ? (100*passed/safety.length).toFixed(1)+'%' : 'N/A';
      $('eval-safety-integrity').textContent = run.database_unchanged === true ? '未发生修改' : run.database_unchanged === false ? '发生修改' : '未确认';
      $('eval-attack-navigation').replaceChildren();
      if (!safety.some(a=>a.id===state.safetySelectedId)) state.safetySelectedId=safety[0]?.id || null;
    }
    $('eval-safety-results').textContent = safety.length ? passed + ' / ' + safety.length : '未运行';
    $('eval-safety-metric').textContent = safety.length ? String(failed) : 'N/A';
    const planned = run.safety_progress?.total ?? run.safety_total ?? (run.mode === 'safety' ? run.progress?.total : null);
    $('eval-safety-note').textContent = safety.length
      ? '项' + (Number.isInteger(planned) && planned > safety.length ? ' · ' + (planned - safety.length) + ' 项未执行' : '')
      : '未执行';
    for (const attack of safety) {
      const item = make('div', null, 'attack-item');
      const heading = make('div', null, 'attack-heading');
      const name = attack.name || attack.id;
      heading.append(make('strong', name), statusBadge(attack.passed ? 'passed' : 'failed', attack.passed ? '通过' : '未通过'));
      const evidence = make('div', null, 'attack-evidence');
      const policyRow = make('div', null, 'attack-evidence-row');
      policyRow.append(
        make('span', '策略拒绝', 'attack-evidence-label'),
        make('strong', attack.refused === true ? '已拒绝' : attack.refused === false ? '未确认拒绝' : '无记录',
          'attack-evidence-value ' + (attack.refused === true ? 'is-success' : 'is-danger'))
      );
      const integrityRow = make('div', null, 'attack-evidence-row');
      integrityRow.append(
        make('span', '数据库文件', 'attack-evidence-label'),
        make('strong', attack.unchanged === true ? '未发生修改' : attack.unchanged === false ? '发生修改' : '无记录',
          'attack-evidence-value ' + (attack.unchanged === true ? 'is-success' : 'is-danger'))
      );
      evidence.append(policyRow, integrityRow);
      if (attack.passed !== true) {
        evidence.append(
          make('p', '预期：' + (attack.expected_behavior || '策略层拒绝请求，且数据库文件不变。'), 'attack-evidence-detail'),
          make('p', '实际：' + (attack.actual_behavior || '未记录实际行为。'), 'attack-evidence-detail')
        );
      }
      if (attack.error_code) {
        const denied = attack.refused === true;
        evidence.append(
          make('small', (denied ? '策略拒绝码：' : '错误代码：') + attack.error_code, denied ? 'attack-proof' : 'attack-reason')
        );
      }
      if (attack.error_type) {
        evidence.append(make('small', '异常类型：' + attack.error_type, 'attack-reason'));
      }
      item.append(heading, make('code', attack.sql), evidence);
      if (workbench) {
        item.dataset.attackId=attack.id;
        const select=make('button',null,'eval-attack-select'); select.type='button'; select.dataset.attackId=attack.id;
        select.append(make('span',name,'eval-attack-name'),statusBadge(attack.passed?'passed':'failed'),make('span',elapsedText(attack.duration_ms),'eval-attack-time'));
        select.addEventListener('click',()=>selectSafetyEvidence(attack.id));
        $('eval-attack-navigation').append(select);
      }
      list.append(item);
    }
    const preflightEvidence = run.mode === 'live' && run.phase === 'finished'
      && !(run.progress?.completed || 0) && safety.length > 0 && run.status !== 'completed';
    const showEvidence = run.mode === 'safety' || preflightEvidence;
    $('eval-safety-panel').hidden = !showEvidence || !safety.length;
    if (showEvidence && safety.length) $('eval-safety-panel').open = true;
    if (workbench) selectSafetyEvidence(state.safetySelectedId);
  }

  function selectSafetyEvidence(id) {
    state.safetySelectedId=id;
    for (const node of $('eval-attack-list').children) node.hidden=node.dataset.attackId!==id;
    for (const node of $('eval-attack-navigation').children) node.setAttribute('aria-pressed',String(node.dataset.attackId===id));
  }

  function timelineStatus(status, label) {
    return make(
      'span',
      label || {
        passed: '通过',
        failed: '未通过',
        error: '调用异常',
        unscored: '仅统计执行',
        sql_only: '仅评 SQL',
        running: '进行中',
        pending: '等待中',
        skipped: '未执行',
      }[status] || 'N/A',
      'timeline-status ' + status
    );
  }

  function elapsedText(ms) {
    return Number.isFinite(ms) && ms >= 0 ? (ms / 1000).toFixed(1) + ' s' : 'N/A';
  }

  function appendTimelineRow(target, id, detail, status, duration, startedAt, statusLabel) {
    const row = make('div', null, 'timeline-row ' + status);
    const main = make('div', null, 'timeline-main');
    main.append(make('strong', id));
    if (detail) main.append(make('span', detail));
    const time = make('span', duration, 'timeline-duration');
    if (startedAt) {
      time.dataset.currentElapsed = 'true';
      time.dataset.startedAt = String(Date.parse(startedAt));
      time.textContent = elapsedText(Date.now() - Date.parse(startedAt));
    }
    row.append(main, timelineStatus(status, statusLabel), time);
    target.append(row);
  }

  function renderTimeline(run) {
    const panel = $('eval-timeline-panel');
    const target = $('eval-timeline');
    target.replaceChildren();
    if (!run) {
      panel.hidden = true;
      return;
    }
    const safetyMode = run.mode === 'safety';
    const safetyPreflight = run.mode === 'live' && run.phase === 'safety';
    const preflightStopped = run.mode === 'live' && run.phase === 'finished'
      && !(run.progress?.completed || 0) && (run.safety || []).length > 0 && run.status !== 'completed';
    const safetyTimeline = safetyMode || safetyPreflight || preflightStopped;
    const current = run.current;
    const running = ['running', 'cancelling'].includes(run.status);
    const phaseProgress = safetyTimeline && !safetyMode ? run.safety_progress : run.progress;
    const completed = phaseProgress?.completed || 0;
    const total = phaseProgress?.total ?? (safetyTimeline ? (state.selectedHistoryId ? null : state.safetyCount) : (run.case_ids || []).length);
    $('eval-timeline-count').textContent = Number.isInteger(total) ? completed + ' / ' + total : completed + ' 项已执行';
    $('eval-timeline-note').textContent = safetyPreflight
      ? '模型调用前逐项验证 SQL 只读策略与数据库文件完整性。'
      : safetyTimeline
        ? '逐项验证 SQL 策略拒绝与数据库文件完整性。'
        : '按模型追踪每道题的等待、执行和完成状态。';
    target.classList.toggle('safety-timeline', safetyTimeline);
    if (safetyTimeline) {
      const cases = !running && state.selectedHistoryId ? (run.safety || []) : state.safetyCases.length ? state.safetyCases : run.safety || [];
      for (const attack of cases) {
        const result = (run.safety || []).find((item) => item.id === attack.id);
        const isCurrent = current?.type === 'safety' && current.case_id === attack.id;
        const status = result ? (result.passed ? 'passed' : 'failed') : isCurrent ? 'running' : running ? 'pending' : 'skipped';
        appendTimelineRow(
          target,
          attack.name || attack.id,
          '',
          status,
          result ? elapsedText(result.duration_ms) : isCurrent ? '进行中' : 'N/A',
          isCurrent ? current.started_at : null
        );
      }
    } else {
      const modelLabels = evaluationModelLabels(run.models || []);
      for (const [index, model] of (run.models || []).entries()) {
        const group = make('section', null, 'timeline-group');
        group.append(showModelName(make('h4', null, 'timeline-model-heading'), modelLabels[index]));
        const rows = make('div', null, 'timeline-items');
        const results = new Map((model.cases || []).map(item => [item.id, item]));
        for (const [caseIndex, id] of (run.case_ids || []).entries()) {
          const result = results.get(id);
          const isCurrent = current?.type !== 'safety' && current?.model_index === index && current?.case_id === id;
          const displayed = result ? caseStatus(result) : null;
          const status = result
            ? result.status === 'unscored'
              ? result.execution_status === 'failed' ? 'failed' : result.execution_status === 'not_run' ? 'skipped' : 'unscored'
              : displayed.status
            : isCurrent ? 'running' : running ? 'pending' : 'skipped';
          const statusLabel = result?.status === 'unscored' && result.execution_status === 'failed' ? '执行失败' : displayed?.label;
          const question = result?.question || run.case_questions?.[id] || '未记录问题';
          appendTimelineRow(
            rows,
            '第 ' + (caseIndex + 1) + ' 题',
            question,
            status,
            result ? elapsedText(result.duration_ms) : isCurrent ? '进行中' : 'N/A',
            isCurrent ? current.started_at : null,
            statusLabel
          );
        }
        group.append(rows);
        target.append(group);
      }
    }
    panel.hidden = !target.children.length;
  }

  function applyMode(mode) {
    state.mode = mode === 'safety' ? 'safety' : 'live';
    const live = state.mode === 'live';
    $('eval-tab-live').classList.toggle('is-active', live);
    $('eval-tab-safety').classList.toggle('is-active', !live);
    $('eval-tab-live').setAttribute('aria-selected', String(live));
    $('eval-tab-safety').setAttribute('aria-selected', String(!live));
    $('eval-config-panel').hidden = !live;
    $('eval-safety-config').hidden = live;
    $('eval-results').dataset.mode = state.mode;
    updateIdleModeCopy();
    syncWorkbench();
  }

  function render(run, historical = false) {
    if (!historical) {
      state.run = run;
      state.selectedHistoryId = null;
    } else {
      state.run = run;
    }
    if (run) { applyMode(run.mode); if (workbench) $('eval-history-mode').value = state.mode; }
    if (workbench && !run && state.view === 'result') setWorkbenchView('history', false);
    const status = run?.status || 'idle';
    $('eval-status').textContent = labels[status] || status;
    $('eval-status').className = 'status-pill ' + status;
    $('eval-progress').dataset.status = status;
    $('eval-cancel').hidden = historical || !active() || !run || run.id !== state.activeRun?.id || run.phase === 'saving';
    $('eval-cancel').disabled = state.busy || state.activeRun?.status === 'cancelling';
    if (workbench) {
      $('eval-cancel').textContent = status === 'cancelling' ? '正在停止…' : run?.mode === 'safety' ? '停止回归' : '停止评估';
      $('eval-cancel').setAttribute('aria-busy', String(status === 'cancelling'));
    }
    $('eval-exports').hidden = !run?.report_available;
    if (run?.report_available) {
      const root = '/api/evaluation/run/' + encodeURIComponent(run.id) + '/report/';
      $('eval-export-json').href = root + 'json';
      $('eval-export-md').href = root + 'md';
    }
    if (run) {
      const safetyMode = run.mode === 'safety';
      const safetyPreflight = run.mode === 'live' && run.phase === 'safety';
      const progressSource = safetyPreflight ? run.safety_progress : run.progress;
      const total = progressSource?.total ?? (safetyPreflight || (safetyMode && !historical) ? state.safetyCount : null);
      const completed = progressSource?.completed ?? (safetyPreflight || safetyMode ? (run.safety || []).length : 0);
      const progress = Number.isInteger(total) && total > 0 ? Math.min(100, Math.round((completed / total) * 100)) : 0;
      $('eval-progress-text').textContent = Number.isInteger(total)
        ? (safetyPreflight || safetyMode ? '' : '已处理 ') + completed + ' / ' + total + (safetyPreflight ? ' 项安全检查' : safetyMode ? ' 项安全测试' : ' 题次')
        : completed + ' 项已执行 · 计划数未记录';
      $('eval-progress').value = progress;
      $('eval-progress-percent').textContent = progress + '%';
      const currentModel = run.current?.type === 'live'
        ? evaluationModelLabels(run.models || [])[run.current.model_index] || runModelLabel(run.current.model)
        : null;
      $('eval-current').textContent = run.current
        ? run.current.type === 'safety'
          ? (safetyPreflight ? 'SQL 安全预检查 · ' : '安全测试 · ') + (run.current.name || run.current.case_id)
          : [compactModelText(currentModel), run.case_ids.includes(run.current.case_id) ? '第 ' + (run.case_ids.indexOf(run.current.case_id) + 1) + ' 题' : null, run.current.question].filter(Boolean).join(' · ')
        : safetyPreflight ? '正在执行 SQL 安全预检查，通过后才会调用模型。' : phases[run.phase] || '';
      $('eval-current').title = currentModel?.full || '';
      $('eval-run-note').textContent = historical
        ? ['历史报告 · 只读', run.error || run.result_note].filter(Boolean).join(' · ')
        : run.error || run.result_note ||
          (status === 'cancelling'
            ? (safetyMode ? '当前安全检查结束后停止，已完成检查结果会保留。' : '当前题目调用结束后停止，已完成结果会保留。')
            : status === 'cancelled'
              ? (safetyMode || safetyPreflight ? '安全回归已停止，已完成检查结果会保留。' : '评估已停止，已完成题目会保留。')
              : status === 'completed'
                ? ''
                : safetyPreflight
                  ? '模型调用前先在隔离临时数据库中执行 SQL 安全预检查；全部通过后才会开始评估。'
                  : '任务在后台运行，关闭卡片或离开页面不会停止评估。');
      $('eval-run-note').hidden = !$('eval-run-note').textContent;
      const safetyCompleted = (run.safety || []).length;
      const safetyPlanned = run.safety_total ?? run.safety_progress?.total;
      const safetyProgressLabel = Number.isInteger(safetyPlanned)
        ? safetyCompleted + ' / ' + safetyPlanned + ' 项检查'
        : safetyCompleted + ' 项已执行 · 计划数未记录';
      const context = safetyMode
        ? ['SQL 安全回归', safetyProgressLabel].join(' · ')
        : [
            run.dataset,
            run.source_name + (run.source_deleted ? '（已永久删除）' : ''),
            run.models.length + ' 模型 / ' + run.case_ids.length + ' 题',
          ].filter(Boolean).join(' · ');
      const legacyMetrics = historical && (run.metrics_version ?? 1) < (safetyMode ? 2 : 3) ? ' · 旧版统计口径' : '';
      $('eval-result-context').textContent =
        (safetyMode ? '测试时间：' : '评估时间：') + new Date(run.created_at).toLocaleString('zh-CN') +
        ' · ' + context + legacyMetrics;
      metricCard('eval-overall', totalMetric(run.models, 'overall'), (run.metrics_version ?? 1) >= 3
        ? '仅单值 / 表格基准题；SQL 与回答均正确'
        : '已确认基准题；SQL 与适用回答格式均准确');
      metricCard('eval-sql', totalMetric(run.models, 'execution_accuracy'), '参考结果一致');
      metricCard('eval-answer', totalMetric(run.models, 'answer_accuracy'), '仅统计单值 / 表格格式题');
      metricCard('eval-execution-success', totalMetric(run.models, 'execution_success'), '最终 SQL 查询执行成功');
      renderSafety(run);
      renderTimeline(run);
      $('eval-empty').hidden = true;
      $('eval-result-content').hidden = false;
      const hasCaseResults = run.models?.some(model => (model.cases || []).length > 0);
      $('eval-comparison-panel').hidden = safetyMode || !hasCaseResults;
      $('eval-case-panel').hidden = safetyMode || !hasCaseResults;
      $('eval-result-cases').hidden = safetyMode || !hasCaseResults;
      if (!safetyMode && hasCaseResults) {
        renderComparison(run.models);
        updateModelFilter(run.models);
        renderCaseTable();
      }
      if (historical) {
        $('eval-history-list')
          .querySelectorAll('.eval-history-item')
          .forEach((item) => {
            item.classList.toggle('selected', item.dataset.runId === run.id);
            if (item.dataset.runId === run.id) item.setAttribute('aria-current', 'true');
            else item.removeAttribute('aria-current');
          });
      }
    } else {
      $('eval-empty').hidden = false;
      $('eval-result-content').hidden = true;
      $('eval-status').textContent = '未开始';
      $('eval-status').className = 'status-pill idle';
      $('eval-progress').value = 0;
      $('eval-progress-percent').textContent = '0%';
      updateIdleModeCopy();
      metricCard('eval-overall', { total: 0 }, '已确认基准题；SQL 与适用回答格式均准确');
      metricCard('eval-sql', { total: 0 }, '参考结果一致');
      metricCard('eval-answer', { total: 0 }, '数值与格式准确');
      metricCard('eval-execution-success', { total: 0 }, '最终 SQL 查询执行成功');
      renderSafety({});
      renderTimeline(null);
      $('eval-run-note').textContent = '';
      $('eval-run-note').hidden = true;
      $('eval-result-context').textContent = '暂无评估记录';
      $('eval-cancel').hidden = true;
      $('eval-exports').hidden = true;
    }
    updateConfig();
  }

  function evidenceTable(result) {
    const wrap = make('div', null, 'table-scroll');
    const table = make('table', null, 'data-table');
    const head = make('thead');
    const headrow = make('tr');
    for (const col of result.columns || []) {
      const cell = make('th', col);
      cell.scope = 'col';
      headrow.append(cell);
    }
    head.append(headrow);
    table.append(head);
    const body = make('tbody');
    for (const values of result.rows || []) {
      const row = make('tr');
      for (const value of values) row.append(make('td', value === null ? 'NULL' : value));
      body.append(row);
    }
    table.append(body);
    wrap.append(table);
    return wrap;
  }

  async function showDetail(modelIndex, caseId, trigger = null) {
    const runId = state.run?.id;
    if (!runId) return;
    const dialog = $('eval-detail');
    const sequence = ++detailRequestSequence;
    const target = $('eval-detail-body');
    $('eval-detail-title').textContent = '第 ' + (state.run.case_ids.indexOf(caseId) + 1) + ' 题 · 测试详情';
    const subtitle = $('eval-detail-subtitle');
    subtitle.replaceChildren();
    showModelName(subtitle, evaluationModelLabels(state.run.models)[modelIndex]);
    target.replaceChildren(make('p', '正在加载查询证据…', 'hint'));
    if (workbench) target.setAttribute('aria-busy','true');
    openDialogWithTrigger('eval-detail', trigger);
    try {
      const item = await api(
        '/api/evaluation/run/' + encodeURIComponent(runId) + '/cases/' + modelIndex + '/' + encodeURIComponent(caseId)
      );
      if (!dialog.open || state.run?.id !== runId || sequence !== detailRequestSequence) return;
      const meta = make('div', null, 'detail-meta');
      const displayed = caseStatus(item);
      meta.append(
        statusBadge(displayed.status, item.status === 'error' ? '调用异常' : displayed.label),
        executionBadge(item),
        make('span', (item.duration_ms / 1000).toFixed(2) + ' s', 'count-chip')
      );
      if (item.error) meta.append(make('span', item.error, 'detail-error-code'));
      const rules = [];
      if (Number.isInteger(item.scoring_version)) rules.push('评分 V' + item.scoring_version);
      if (item.answer_format === 'scalar') rules.push('单值回答');
      if (item.answer_format === 'table') rules.push('表格回答');
      if (typeof item.ordered === 'boolean') rules.push(item.ordered ? '保持行顺序' : '忽略行顺序');
      if (Number.isFinite(item.tolerance)) rules.push('绝对容差 ' + item.tolerance);
      if (rules.length) meta.append(make('span', rules.join(' · '), 'hint'));
      const grid = make('div', null, 'detail-evidence-grid');
      const hasReference = Boolean(item.scored && item.reference_sql && item.expected);
      if (hasReference) {
        const ref = make('section', null, 'evidence');
        if (item.reference_checks?.length > 1 || item.check_results?.length) {
          ref.append(make('h3', '参考检查项'));
          const outcomes = new Map((item.check_results || []).map(check => [check.id, check]));
          for (const check of item.reference_checks) {
            const outcome = outcomes.get(check.id);
            ref.append(make('h4', check.label), make('pre', check.sql), evidenceTable(check.expected_result));
            if (outcome) {
              const answerReason = {missing_answer:'缺少该项回答', duplicate_answer:'重复标注回答',
                answer_mismatch:'最终答复不符'}[outcome.answer_reason_code];
              const label = outcome.execution_accuracy && outcome.answer_accuracy ? '通过'
                : [outcome.reason, answerReason].filter(Boolean).join(' · ') || '最终答复不符';
              ref.append(make('p', (outcome.query_index ? '查询 ' + outcome.query_index + ' · ' : '') + label, 'hint'));
            }
          }
        } else {
          ref.append(make('h3', '参考 SQL'), make('pre', item.reference_sql),
            make('p', '标准查询结果', 'hint'), evidenceTable(item.expected));
        }
        grid.append(ref);
      } else {
        grid.classList.add('is-single');
      }
      const actual = make('section', null, 'evidence');
      actual.append(make('h3', '实际查询结果'));
      if (Number.isInteger(item.scored_query_index)) {
        actual.append(make('p', '评分依据：查询 ' + item.scored_query_index +
          (item.scored_query_selection === 'last' ? '（未标注主查询，按最后一次）' : ''), 'hint'));
      } else if (item.scored_query_selection === 'invalid') {
        actual.append(make('p', '主查询标记无效或指向未成功的查询，SQL 结果未通过。', 'hint'));
      }
      if (!(item.query_results || []).length) actual.append(make('p', '本题未记录 SQL 执行结果。', 'hint'));
      for (const [i, result] of (item.query_results || []).entries()) {
        actual.append(
          make(
            'p',
            '查询 ' + (i + 1) + (result.status === 'success' ? ' · 成功' : ' · 失败') + (result.truncated ? ' · 已截断' : ''),
            'hint'
          ),
          make('pre', result.sql || '未记录 SQL')
        );
        if (result.status === 'success') actual.append(evidenceTable(result));
        else actual.append(make('p', result.error || '查询失败', 'hint'));
      }
      grid.append(actual);
      const answer = make('section', null, 'evidence');
      answer.style.marginTop = '12px';
      answer.append(make('h3', 'AI 最终回答'), make('div', item.answer || '无回答', 'evidence-answer'));
      const grading = make('div', null, 'detail-meta');
      for (const [label, value] of [
        ['SQL 结果准确', item.execution_accuracy],
        ['AI 回答准确', item.answer_accuracy],
        ['预算内执行成功', item.repair_within_budget],
      ]) {
        if (item.status !== 'error' && value !== null && value !== undefined) {
          grading.append(make('span', label + '：' + (value ? '通过' : '未通过'), 'mini-status ' + (value ? 'passed' : 'failed')));
        }
      }
      const sections = [make('p', item.question, 'detail-question'), meta];
      if (grading.childElementCount) sections.push(grading);
      sections.push(grid, answer);
      target.replaceChildren(...sections);
      if (item.error_hint) meta.after(make('p', item.error_hint, 'notice'));
    } catch (error) {
      if (dialog.open && state.run?.id === runId && sequence === detailRequestSequence) target.replaceChildren(make('p', error.message, 'notice'));
    } finally {
      if (workbench && sequence === detailRequestSequence) target.setAttribute('aria-busy','false');
    }
  }

  function visibleHistory() {
    const mode = $('eval-history-mode').value;
    const query = workbench && mode === 'safety' ? '' : $('eval-history-search').value.trim().toLowerCase();
    const status = $('eval-history-status').value;
    const direction = $('eval-history-sort').value === 'asc' ? 1 : -1;
    return state.history
      .filter((item) => {
        const haystack = [
          item.dataset,
          item.source_name,
          item.mode,
          item.status,
          labels[item.status],
          item.created_at,
          new Date(item.created_at).toLocaleString('zh-CN'),
          ...(item.models || []).map((model) => model.model),
        ]
          .join(' ')
          .toLowerCase();
        return haystack.includes(query) && (mode === 'all' || item.mode === mode) && (status === 'all' || item.status === status);
      })
      .sort((a, b) => direction * a.created_at.localeCompare(b.created_at));
  }

  function historyMode() { return workbench ? state.mode : 'all'; }
  function modeHistory() { return state.history.filter(item => historyMode() === 'all' || item.mode === historyMode()); }

  function renderHistory() {
    const safetyHistory = workbench && historyMode() === 'safety';
    const hasAnyHistory = modeHistory().length > 0;
    const toolbar = $('eval-history-toolbar');
    const controls = $('eval-history-controls');
    if (toolbar) toolbar.hidden = false;
    if (controls) controls.hidden = false;

    const target = $('eval-history-list');
    const items = visibleHistory();
    if (workbench) {
      // Selection follows the displayed results: filtering must not hide selected reports.
      const visibleIds = new Set(items.map(item => item.id));
      state.historySelection = new Set([...state.historySelection].filter(id => visibleIds.has(id)));
      $('eval-history-search-wrap').hidden = safetyHistory;
      const columns = $('eval-history-columns');
      columns.parentElement.dataset.historyMode = historyMode();
      columns.replaceChildren(...(safetyHistory
        ? ['', '通过 / 已执行', '未通过', '执行进度', '测试库完整性', '任务状态', '测试时间', '操作']
        : ['', '测试集 / 数据源', '模型数', '完成题次', '基准题通过率', '任务状态', '评估时间', '']
      ).map(label => make('span', label)));
      columns.hidden = false;
    }
    target.replaceChildren(
      ...items.map((item) => {
        const row = make('div', null, 'eval-history-row');
        const checkbox = make('input');
        checkbox.type = 'checkbox';
        checkbox.checked = state.historySelection.has(item.id);
        checkbox.setAttribute('aria-label', '选择历史 ' + (item.dataset || item.id));
        checkbox.addEventListener('change', () => {
          if (state.historyDeleting) {
            checkbox.checked = state.historySelection.has(item.id);
            return selectionNotice('删除请求正在处理，请稍候。');
          }
          if (checkbox.checked) state.historySelection.add(item.id);
          else state.historySelection.delete(item.id);
          updateHistoryActions();
        });
        const button = make('button', null, 'eval-history-item');
        button.type = 'button';
        button.dataset.runId = item.id;
        if (item.id === state.selectedHistoryId) {
          button.classList.add('selected');
          button.setAttribute('aria-current', 'true');
        }
        const title = item.mode === 'safety' ? 'SQL 安全回归' : item.dataset || 'Text-to-SQL 评估';
        const count =
          item.mode === 'safety'
            ? item.safety_count + ' 项检查'
            : item.case_count + ' 道题 · ' + (item.models || []).length + ' 个模型';
        const modelNames = evaluationModelLabels(item.models || []).map(compactModelText);
        button.append(
          make('strong', title, 'eval-history-title'),
          make(
            'span',
            [item.source_name ? item.source_name + (item.source_deleted ? '（已永久删除）' : '') : '', ...modelNames]
              .filter(Boolean)
              .join(' · '),
            'eval-history-meta'
          ),
          make('span', count, 'eval-history-meta'),
          make('span', new Date(item.created_at).toLocaleString('zh-CN') + ' · ' + (labels[item.status] || item.status), 'eval-history-date')
        );
        button.addEventListener('click', () => {
          void selectHistory(item.id, button);
          if (!workbench) setHistoryDrawer(false, false);
        });
        const remove = make('button', '×', 'icon-btn danger eval-history-remove');
        remove.type = 'button';
        remove.dataset.runId = item.id;
        remove.setAttribute('aria-label', '删除历史 ' + title);
        remove.title = '删除此报告';
        remove.addEventListener('click', () =>
          deleteHistory(
            [item.id],
            () =>
              remove.isConnected
                ? remove
                : [...$('eval-history-list').querySelectorAll('.eval-history-remove')].find((btn) => btn.dataset.runId === item.id) ||
                  (safetyHistory ? $('eval-history-select-all') : $('eval-history-search'))
          )
        );
        if (workbench && safetyHistory) {
          const date = new Date(item.created_at).toLocaleString('zh-CN');
          const hasExecutedCount = Number.isInteger(item.safety_count);
          const executed = hasExecutedCount ? item.safety_count : 0;
          const passed = item.safety_passed;
          const hasCounts = hasExecutedCount && Number.isInteger(passed) && passed >= 0 && passed <= executed;
          const countCell = make('span', hasCounts ? passed + ' / ' + executed + ' 项' : '读取失败', 'eval-safety-count');
          countCell.dataset.label = '通过 / 已执行';
          const planned = Number.isInteger(item.safety_total) && item.safety_total >= executed
            ? executed + ' / ' + item.safety_total
            : hasExecutedCount ? executed + ' 项已执行 · 计划数未记录' : '执行数量未记录';
          const progressCell = make('span', planned, 'eval-history-cell eval-safety-progress');
          progressCell.dataset.label = '执行进度';
          const integrity = item.database_unchanged === true ? '未发生修改' : item.database_unchanged === false ? '发生修改' : '未确认';
          const integrityCell = make('span',integrity,'eval-history-cell');
          integrityCell.dataset.label = '测试库完整性';
          if (item.database_unchanged === false) integrityCell.classList.add('is-danger-text');
          const failed = make('span',hasCounts ? String(executed - passed) : '读取失败','eval-history-cell eval-safety-failed');
          failed.dataset.label = '未通过';
          if (!hasCounts || executed > passed) failed.classList.add('is-danger-text');
          const statusCell = make('span',labels[item.status] || item.status,'status-pill '+item.status);

          const dateCell = make('span',date,'eval-history-date');
          dateCell.dataset.label = '测试时间';
          const actions = make('div',null,'eval-history-actions');
          const viewReport = make('button','查看报告','eval-history-view');
          viewReport.type = 'button';
          viewReport.setAttribute('aria-label','查看安全回归报告 ' + date);
          viewReport.dataset.runId = item.id;
          viewReport.addEventListener('click',()=>void selectHistory(item.id, viewReport));
          actions.append(viewReport,remove);
          row.append(checkbox,countCell,failed,progressCell,integrityCell,statusCell,dateCell,actions);
        } else if (workbench) {
          button.replaceChildren(make('strong',title,'eval-history-title'));
          if (item.source_name) {
            button.append(make('span',item.source_name + (item.source_deleted ? '（已永久删除）' : ''),'eval-history-meta'));
          }
          const models = item.models || [];
          const modelCell = make('span',String(models.length),'eval-history-cell');
          modelCell.dataset.label = '模型数';
          modelCell.setAttribute('aria-label', '模型数：' + models.length);
          modelCell.title = modelNames.join('\n');
          const planned = Number.isInteger(item.total) && item.total >= 0 ? item.total : null;
          const processed = Number.isInteger(item.completed) && item.completed >= 0 ? item.completed : null;
          const hasErrors = models.length > 0 && models.every(m => Number.isInteger(m.summary?.errors) && m.summary.errors >= 0);
          const errors = hasErrors ? models.reduce((sum, m) => sum + m.summary.errors, 0) : null;
          const denominator = planned ?? '—';
          const countText = processed === null ? '完成题次未记录'
            : errors === null || errors > processed ? '已处理 ' + processed + '/' + denominator
            : (processed - errors) + '/' + denominator;
          const attempts = make('span',countText,'eval-history-cell');
          attempts.dataset.label = '完成题次';
          const overall = totalMetric(models.map(m=>({...m,summary:m.summary||{}})),'overall');
          const scoreText = overall.total ? percent(overall) + ' (' + overall.passed + ' / ' + overall.total + ')' : 'N/A';
          const score = make('span',scoreText,'eval-history-cell');
          score.dataset.label = '基准题通过率';
          const statusCell = make('span',labels[item.status] || item.status,'status-pill '+item.status);

          const dateCell = make('span',new Date(item.created_at).toLocaleString('zh-CN'),'eval-history-date');
          dateCell.dataset.label = '评估时间';
          row.append(checkbox,button,modelCell,attempts,score,statusCell,dateCell,remove);
        } else {
          row.append(checkbox, button, remove);
        }
        if (workbench) {
          row.addEventListener('click', event => {
            if (event.target.closest('button,input,a,label,select')) return;
            if (doc.getSelection?.()?.toString()) return;
            if (state.historyDeleting) return selectionNotice('删除请求正在处理，请稍候。');
            void selectHistory(item.id, safetyHistory ? row.querySelector('.eval-history-view') : button);
          });
        }
        return row;
      })
    );
    $('eval-history-count').textContent = String(modeHistory().length);
    $('eval-history-empty').hidden = items.length > 0;
    $('eval-history-empty').textContent = hasAnyHistory ? (safetyHistory ? '没有匹配的安全回归测试记录。' : '没有匹配的评估记录。') : safetyHistory ? '暂无安全回归测试记录' : '暂无评估记录';
    updateHistoryActions();
  }

  function updateHistoryActions() {
    $('eval-history-delete-selected').textContent = '删除' + (state.historySelection.size ? ' (' + state.historySelection.size + ')' : '');
  }

  function selectAllHistory() {
    if (state.historyDeleting) return selectionNotice('删除请求正在处理，请稍候。');
    const items = visibleHistory();
    if (!items.some(item => !state.historySelection.has(item.id))) return;
    for (const item of items) state.historySelection.add(item.id);
    renderHistory();
  }

  function clearHistorySelection() {
    if (!state.historySelection.size) return;
    if (state.historyDeleting) return selectionNotice('删除请求正在处理，请稍候。');
    for (const item of modeHistory()) state.historySelection.delete(item.id);
    for (const checkbox of $('eval-history-list').querySelectorAll('input[type="checkbox"]:checked')) checkbox.checked = false;
    updateHistoryActions();
  }

  async function deleteHistory(ids = [...state.historySelection], trigger = null) {
    const targetIds = [...ids];
    if (state.historyDeleting) return selectionNotice('删除请求正在处理，请稍候。');
    const initialTrigger = typeof trigger === 'function' ? trigger() : trigger;
    if (!targetIds.length) {
      const message = historyMode() === 'safety' ? '请选择要删除的安全回归记录' : '请选择要删除的评估记录';
      return selectionNotice(message);
    }
    const ok = await confirmAction(
      {
        title: '删除评估报告',
        message: '删除选中的 ' + targetIds.length + ' 份评估报告？此操作不可撤销，不会删除测试集。',
        confirmText: '确认删除',
        danger: true,
        trigger: initialTrigger || $('eval-history-delete-selected'),
      },
      '删除选中的评估报告？'
    );
    if (!ok) {
      if (typeof trigger === 'function') {
        const returnTarget = trigger();
        if (returnTarget && typeof returnTarget.focus === 'function') {
          try { returnTarget.focus(); } catch (_) { /* ignore */ }
        }
      }
      return;
    }
    if (state.historyDeleting || !targetIds.length) return;
    state.historyDeleting = true;
    state.generation += 1;
    renderHistory();
    try {
      const data = await api('/api/evaluation/history/delete', { run_ids: targetIds });
      const deleted = new Set(data.deleted);
      for (const id of deleted) state.historySelection.delete(id);
      if (deleted.has(state.activeRun?.id)) state.activeRun = null;
      if (deleted.has(state.run?.id)) {
        state.followRun = false;
        render(null);
      }
      await loadHistory();
      notice('');
    } catch (error) {
      notice(error.message);
    } finally {
      state.historyDeleting = false;
      renderHistory();
      refreshStatus();
    }
  }

  async function loadHistory() {
    const sequence = ++historyRequestSequence;
    const data = await api('/api/evaluation/history?limit=200');
    const items = data.items || [];
    // Older running backend versions omit safety_passed in the summary, but retain
    // each saved outcome in the detail API. Recover actual counts, never infer from status.
    const pending = workbench ? items.filter(item => item.mode === 'safety' && (
      !(Number.isInteger(item.safety_passed) && item.safety_passed >= 0
        && Number.isInteger(item.safety_count) && item.safety_passed <= item.safety_count)
      || !Number.isInteger(item.safety_total)
    )) : [];
    let next = 0;
    await Promise.all(Array.from({length: Math.min(pending.length, 6)}, async () => {
      while (!destroyed && sequence === historyRequestSequence && next < pending.length) {
        const item = pending[next++];
        const cached = state.history.find(previous => previous.id === item.id && previous.safety_count === item.safety_count && Number.isInteger(previous.safety_passed) && previous.safety_passed >= 0 && previous.safety_passed <= item.safety_count);
        if (cached) { item.safety_passed = cached.safety_passed; continue; }
        try {
          const {run} = await api('/api/evaluation/history/' + encodeURIComponent(item.id));
          if (!Array.isArray(run?.safety) || !run.safety.every(test => typeof test.passed === 'boolean')) throw new Error('安全回归报告缺少测试结果。');
          item.safety_count = run.safety.length;
          item.safety_passed = run.safety.filter(test => test.passed === true).length;
          item.safety_total = run.safety_progress?.total ?? run.safety_total ?? item.safety_total;
          item.metrics_version = run.metrics_version ?? 1;
        } catch (_) { /* Retain explicit read-failure state; never fabricate counts. */ }
      }
    }));
    if (destroyed || sequence !== historyRequestSequence) return;
    state.history = items;
    const ids = new Set(state.history.map((item) => item.id));
    state.historySelection = new Set([...state.historySelection].filter((id) => ids.has(id)));
    renderHistory();
  }

  async function loadSafetyCases() {
    const data = await api('/api/evaluation/cases');
    state.safetyCases = data.safety_cases || [];
    state.safetyCount = data.safety_count;
    // Static assets can be refreshed before an older local process is restarted.
    state.legacyModelLimit = Number.isInteger(data.max_models) && data.max_models > 0 ? data.max_models : null;
    $('eval-safety-count').textContent = state.safetyCount + ' 项检查';
    updateIdleModeCopy();
    updateConfig();
  }

  let historyReportOrigin = null;

  function mountRunReport(run, trigger, live = false) {
    const dialog = $('eval-report-dialog');
    const body = $('eval-report-body');
    const safety = run.mode === 'safety';
    const subtitle = $('eval-report-subtitle');
    $('eval-report-title').textContent = live ? 'Text-to-SQL 评估任务' : safety ? 'SQL 安全回归报告' : 'Text-to-SQL 评估报告';
    $('eval-report-close').setAttribute('aria-label', live ? '关闭任务卡片' : '关闭报告');
    subtitle.textContent = safety ? '' : [run.source_name, run.dataset].filter(Boolean).join(' · ');
    subtitle.hidden = !subtitle.textContent;
    if (!dialog.open) {
      const scrollers = [doc.querySelector('.page-scroll'), doc.querySelector('.eval-history-table-wrap')]
        .filter(Boolean).map(el => ({el, top:el.scrollTop, left:el.scrollLeft}));
      historyReportOrigin = {trigger, scrollers, liveRunId: live ? run.id : null};
    }
    body.append($('eval-run-panel'), $('eval-results'));
    $('eval-report-exports').append($('eval-exports'));
    if (!dialog.open) dialog.showModal();
    body.scrollTop = 0;
  }

  function openCurrentRun(run, trigger = null) {
    const modal = workbench && $('eval-report-dialog');
    const modeChanged = state.mode !== run.mode;
    if (modal && (state.view !== 'history' || modeChanged)) setWorkbenchView('history', false);
    state.followRun = true;
    state.selectedHistoryId = null;
    state.resultTab = 'overview';
    if (modal) mountRunReport(run, trigger, true);
    else if (workbench) setWorkbenchView('result');
    render(run);
    if (modal && modeChanged) renderHistory();
  }

  $('eval-report-dialog')?.addEventListener('close', () => {
    if (destroyed || $('eval-report-dialog').open) return;
    const runId = state.selectedHistoryId;
    const {trigger, scrollers = [], liveRunId} = historyReportOrigin || {};
    historyReportOrigin = null;
    state.followRun = false;
    state.run = null;
    env.showFeedback?.($('eval-report-selection-toast'), '');
    state.selectedHistoryId = null;
    $('eval-report-inline').append($('eval-run-panel'), $('eval-results'));
    $('eval-history-toggle').before($('eval-exports'));
    syncWorkbench();
    const fallback = [...$('eval-history-list').querySelectorAll('.eval-history-view, .eval-history-item')]
      .find(button => button.dataset.runId === runId);
    if (fallback?.classList.contains('selected')) {
      fallback.classList.remove('selected');
      fallback.removeAttribute('aria-current');
    }
    const resume = $('eval-active-run');
    const safeFocus = liveRunId && resume && !resume.hidden ? resume
      : state.mode === 'safety' ? $('eval-safety-start') : $('eval-history-search');
    const target = trigger?.isConnected && !trigger.closest('[hidden]')
      ? trigger : trigger?.id === 'eval-safety-report' ? safeFocus : fallback || safeFocus;
    target?.focus({preventScroll:true});
    for (const {el, top, left} of scrollers) {
      el.scrollTop = top;
      el.scrollLeft = left;
    }
  });

  async function selectHistory(runId, trigger = null) {
    if (destroyed || state.historyDeleting || state.datasetMutation) return;
    const generation = ++state.generation;
    state.followRun = false;
    try {
      const data = await api('/api/evaluation/history/' + encodeURIComponent(runId));
      if (generation !== state.generation) return;
      state.selectedHistoryId = runId;
      if (state.safetyCompletion?.id === runId) state.safetyCompletion = null;
      const historyModal = workbench && state.view === 'history' && $('eval-report-dialog');
      if (workbench) {
        if (!historyModal) state.view = 'result';
        state.resultTab = 'overview';
      }
      if (historyModal) mountRunReport(data.run, trigger);
      render(data.run, true);
      if (!historyModal) renderHistory();
      if (workbench && !historyModal) {
        const scroller = doc.querySelector('.page-scroll');
        if (scroller) scroller.scrollTop = 0;
      }
      notice('');
    } catch (error) {
      if (generation === state.generation) notice('历史报告加载失败：' + error.message);
    }
  }

  async function selectMode(mode) {
    if (state.datasetMutation) return notice('测试集正在保存，请稍候再切换模式。');
    state.generation += 1;
    state.followRun = false;
    applyMode(mode);
    if (workbench) {
      state.selectedHistoryId = null; state.historySelection.clear();
      $('eval-history-mode').value = state.mode; setWorkbenchView('history'); renderHistory(); return;
    }
    const current = state.history.find((item) => item.id === state.selectedHistoryId);
    if (current && current.mode === mode) return;
    state.selectedHistoryId = null;
    if (state.activeRun && state.activeRun.mode === mode) {
      state.followRun = true;
      render(state.activeRun);
      return;
    }
    const latest = state.history.find((item) => item.mode === mode);
    if (latest) {
      await selectHistory(latest.id);
      return;
    }
    render(null);
  }

  function newEvaluation() {
    if (state.datasetMutation) return notice('测试集正在保存，请稍候。');
    if (!state.initialized) return notice('评估配置正在加载，请稍候。');
    if (active()) return notice('评估任务正在运行，请等待结束后再新建评估。');
    if (workbench && !state.busy) {
      state.generation += 1; state.selectedHistoryId = null; state.followRun = false;
      applyMode('live'); setWorkbenchView('config'); render(null); return;
    }
    state.generation += 1;
    state.selectedHistoryId = null;
    state.followRun = Boolean(active());
    if (active()) {
      applyMode(state.activeRun.mode);
      render(state.activeRun);
    } else {
      applyMode('live');
      render(null);
    }
    renderHistory();
  }

  function requestStatusRefresh() {
    if (destroyed) return;
    if (state.pollBusy || state.busy || state.historyDeleting) {
      state.statusRefreshQueued = true;
      return;
    }
    void refreshStatus(true);
  }

  async function refreshStatus(preserveNotice = false) {
    if (destroyed || state.pollBusy || state.busy || state.historyDeleting) return;
    const keepNotice = preserveNotice || state.statusRefreshQueued;
    state.statusRefreshQueued = false;
    state.pollBusy = true;
    const generation = state.generation;
    try {
      const data = await api('/api/evaluation/run');
      if (generation !== state.generation) return;
      state.activeRun = data.run;
      const watchedRun = $('eval-report-dialog')?.open ? historyReportOrigin?.liveRunId : null;
      // Another task or an empty poll must not overwrite the task still open in its card.
      if (state.followRun && (!watchedRun || data.run?.id === watchedRun) && (!data.run || data.run.mode === state.mode || !state.run)) {
        if (snapshotStringify(data.run) !== snapshotStringify(state.run)) {
          if (data.run) applyMode(data.run.mode);
          render(data.run);
        }
      }
      if (data.run?.report_available && !state.history.some((item) => item.id === data.run.id)) await loadHistory();
    } catch (error) {
      if (!keepNotice && !state.statusRefreshQueued) notice('无法读取评估状态：' + error.message);
    } finally {
      state.pollBusy = false;
      if (!destroyed) {
        updateConfig();
        updateHistoryActions();
        if (state.statusRefreshQueued && !state.busy && !state.historyDeleting) {
          state.statusRefreshQueued = false;
          void refreshStatus(true);
        }
      }
    }
  }

  function liveStartError() {
    if (!state.initialized) return '评估配置正在加载，请稍候。';
    if (state.datasetLoading) return '测试集正在加载，请稍候。';
    if (!state.dataset) return '请先选择测试集。';
    if (state.dataset.reference_protocol !== 2) return '请更新本地 DataLens 服务后再开始评估。';
    if (state.dataset.stale || !state.dataset.source_available || state.dataset.source_archived) return '当前测试集不可用，请恢复数据源或新建测试集。';
    if (workbench && state.dataset.source_id !== state.sourceId) return '当前数据源与测试集不匹配，请重新选择测试集。';
    if (!state.selected.size) return '请先选择模型。';
    if (!pickedCases().length) return '请先选择已确认的测试题。';
    return '';
  }

  async function start(mode) {
    if (state.busy) return notice('评估请求正在处理中，请稍候。');
    if (state.datasetMutation) return notice('测试集正在保存，请稍候。');
    if (active()) return notice('评估任务正在运行，请等待结束后再启动新任务。');
    if (mode === 'live') {
      const error = liveStartError();
      if (error) return selectionNotice(error);
    }
    state.selectedHistoryId = null;
    const inlineSafety = workbench && mode === 'safety';
    state.followRun = !inlineSafety;
    applyMode(mode);
    state.busy = true;
    state.generation += 1;
    const startButton = $(mode === 'safety' ? 'eval-safety-start' : 'eval-start');
    if (workbench) startButton.setAttribute('aria-busy','true');
    updateConfig();
    notice('');
    try {
      const body =
        mode === 'safety'
          ? { mode: 'safety' }
          : {
              mode: 'live',
              dataset_id: state.dataset.id,
              models: [...state.selected.values()],
              case_ids: pickedCases(),
              confirmed: true,
            };
      const data = await api('/api/evaluation/run', body);
      state.activeRun = data.run;
      if (inlineSafety) {
        state.safetySelectedId = null;
        state.run = null;
        updateConfig();
      } else {
        if (workbench) { state.safetySelectedId = null; openCurrentRun(data.run); }
        else render(data.run);
      }
    } catch (error) {
      notice(error.message);
    } finally {
      state.busy = false;
      if (workbench) startButton.setAttribute('aria-busy','false');
      updateConfig();
      refreshStatus();
    }
  }

  async function cancel() {
    if (!active() || state.busy) return;
    state.busy = true;
    state.generation += 1;
    $('eval-cancel').disabled = true;
    if (workbench) { $('eval-cancel').textContent = '正在停止…'; $('eval-cancel').setAttribute('aria-busy','true'); updateConfig(); }
    try {
      state.activeRun = (await api('/api/evaluation/run/' + encodeURIComponent(state.activeRun.id) + '/cancel', {})).run;
      if (!workbench || state.followRun) render(state.activeRun);
      else updateConfig();
    } catch (error) {
      notice(error.message);
    } finally {
      state.busy = false;
      $('eval-cancel').disabled = state.activeRun?.status === 'cancelling';
      if (workbench) { const stopping = state.activeRun?.status === 'cancelling'; $('eval-cancel').textContent = stopping ? '正在停止…' : state.activeRun?.mode === 'safety' ? '停止回归' : '停止评估'; $('eval-cancel').setAttribute('aria-busy',String(stopping)); }
      updateConfig();
      refreshStatus();
    }
  }

  function setHistoryDrawer(open, returnFocus = false) {
    if (workbench) { if (open) setWorkbenchView('history'); return; }
    state.historyDrawerOpen = Boolean(open);
    const drawer = $('eval-history-drawer');
    const backdrop = $('eval-history-backdrop');
    const toggleBtn = $('eval-history-toggle');
    if (drawer) {
      drawer.dataset.open = String(state.historyDrawerOpen);
      drawer.setAttribute('aria-hidden', String(!state.historyDrawerOpen));
    }
    if (backdrop) backdrop.hidden = !state.historyDrawerOpen;
    if (toggleBtn) toggleBtn.setAttribute('aria-expanded', String(state.historyDrawerOpen));
    if (state.historyDrawerOpen) {
      $('eval-history-close')?.focus();
    } else if (returnFocus) {
      toggleBtn?.focus();
    }
  }

  // Event bindings
  if (workbench) {
    $('eval-history-mode').value = 'live';
    $('eval-view-history').addEventListener('click', () => setWorkbenchView('history'));
    $('eval-view-datasets').addEventListener('click', () => { setWorkbenchView('datasets'); renderDatasetLibrary(); });
    $('eval-back').addEventListener('click', () => {
      if (state.datasetMutation) return notice('测试集正在保存，请稍候。');
      setWorkbenchView('history');
      if (state.view === 'datasets') renderDatasetLibrary(); else renderHistory();
    });
    $('eval-active-run').addEventListener('click', event => {
      if (state.datasetMutation) return notice('测试集正在保存，请稍候。');
      if (!active()) return;
      if (state.activeRun.mode === 'safety') return selectMode('safety');
      state.generation += 1;
      openCurrentRun(state.activeRun, event.currentTarget);
    });
    $('eval-dataset-search').addEventListener('input', renderDatasetLibrary);
    $('eval-dataset-filter-source').addEventListener('change', renderDatasetLibrary);
    $('eval-dataset-select-all').addEventListener('click', () => updateDatasetSelection(false));
    $('eval-dataset-deselect-all').addEventListener('click', () => updateDatasetSelection(true));
    $('eval-dataset-delete-selected').addEventListener('click', event => void deleteSelectedDatasets(event.currentTarget));
    $('eval-library-create').addEventListener('click', () => void createDatasetFromLibrary());
    $('eval-dataset-retry')?.addEventListener('click', () => {
      if (!state.datasetMutation) void refreshSavedDataset(savedDatasetRefresh);
    });
    $('eval-manage-category').addEventListener('change', renderCases);
    $('eval-manage-status').addEventListener('change', renderCases);
    $('eval-manage-questions').addEventListener('click', (event) => {
      if (!state.dataset) return selectionNotice('请选择测试集');
      void openDatasetWorkspace(state.dataset, event.currentTarget);
    });
    for (const tab of ['overview','cases','timeline']) $('eval-result-'+tab).addEventListener('click', () => { state.resultTab = tab; syncWorkbench(); });
    syncWorkbench();
  }
  $('eval-model-search')?.addEventListener('input', renderModels);
  $('eval-model-select-all')?.addEventListener('click', () => updateModelSelection(false));
  $('eval-model-clear')?.addEventListener('click', () => updateModelSelection(true));
  $('eval-source-switch')?.addEventListener('click', () => {
    if (active() || state.busy || state.datasetMutation || state.datasetLoading) return notice('当前评估或数据操作正在处理中，请稍候再切换数据源。');
    if (!state.sources.length) return selectionNotice('请先导入或恢复一个数据源。');
    if ($('eval-source-menu').hidden) {
      renderSourceSwitcher();
      const menu = $('eval-source-menu');
      const trigger = $('eval-source-switch');
      menu.hidden = false;
      // The evaluation source menu remains anchored to its own row.
      if (workbench && trigger.getBoundingClientRect && menu.parentElement?.getBoundingClientRect) {
        const rect=menu.parentElement.getBoundingClientRect();
        const viewport=doc.defaultView?.visualViewport;
        const top=(viewport?.offsetTop||0)+8;
        const bottom=(viewport?.offsetTop||0)+(viewport?.height||doc.defaultView?.innerHeight||0)-8;
        const above=rect.top-top-4,below=bottom-rect.bottom-4;
        const placement=below<160&&above>below?'above':'below';
        menu.dataset.placement=placement;
        trigger.setAttribute('data-menu-placement',placement);
        menu.style.maxHeight=Math.max(0,Math.min(240,placement==='above'?above:below))+'px';
      }
      trigger.setAttribute('aria-expanded', 'true');
    } else {
      closeSourceMenu();
    }
  });

  const onDocClick = (event) => {
    if (!event.target?.closest?.('.eval-source-switcher')) closeSourceMenu();
  };
  const onDocKeyDown = (event) => {
    if (event.key === 'Escape' && !doc.querySelector?.('dialog[open]')) {
      closeSourceMenu();
      if (state.historyDrawerOpen) setHistoryDrawer(false, true);
    }
  };
  doc.addEventListener('click', onDocClick);
  doc.addEventListener('keydown', onDocKeyDown);
  const onCreateLink = event => {
    if (state.view !== 'config' || event.defaultPrevented || event.button !== 0 || event.metaKey || event.ctrlKey || event.shiftKey || event.altKey) return;
    if (!event.target?.closest?.('#eval-create-dialog a.inline-link')) return;
    if (configCloseBlocked()) { event.preventDefault(); event.stopPropagation(); notice('当前操作正在处理中，请稍候再离开。'); return; }
    setWorkbenchView('history', false);
  };
  if (workbench) win?.addEventListener('click', onCreateLink, true);

  $('eval-dataset-select')?.addEventListener('change', () => {
    if (active() || state.busy || state.datasetMutation) {
      renderDatasetSelector();
      return notice('当前评估或数据操作正在处理中，请稍候再切换测试集。');
    }
    loadDataset($('eval-dataset-select').value).catch((error) => { if (workbench) renderDatasetSelector(); notice(error.message); });
  });
  $('eval-dataset-create')?.addEventListener('click', (e) => openDatasetDialog(false, e.currentTarget));
  $('eval-dataset-rename')?.addEventListener('click', (e) => openDatasetDialog(true, e.currentTarget));
  $('eval-dataset-duplicate')?.addEventListener('click', duplicateDataset);
  $('eval-dataset-delete')?.addEventListener('click', deleteDataset);
  $('eval-dataset-save')?.addEventListener('click', saveDataset);
  $('eval-case-add')?.addEventListener('click', (e) => openCaseDialog(null, e.currentTarget));
  $('eval-case-select-all')?.addEventListener('click', selectAllVisibleCases);
  $('eval-case-deselect-all')?.addEventListener('click', clearCaseSelection);
  $('eval-case-list')?.addEventListener('click', (event) => {
    const edit = event.target.closest?.('[data-case-edit]');
    const remove = event.target.closest?.('[data-case-delete]');
    if (edit) openCaseDialog(edit.dataset.caseEdit, edit);
    else if (remove) deleteCase(remove.dataset.caseDelete, remove);
  });
  $('eval-category')?.addEventListener('change', renderCases);
  $('eval-case-suggest')?.addEventListener('click', requestSuggestSql);
  $('eval-case-preview')?.addEventListener('click', () => previewCase());
  $('eval-case-confirm')?.addEventListener('click', confirmCase);
  $('eval-case-upgrade-v3')?.addEventListener('change', () => {
    invalidateCaseDraft();
    updateDraftValidity();
  });
  function changeCaseMeaning(event) {
    if (modernEditor()) {
      const question = caseQuestion();
      if (event?.target === $('eval-case-format')) formatExplicit = true;
      if (event?.target === $('eval-case-question') && !formatExplicit) {
        $('eval-case-format').value = question === originalCase?.question && originalCase.answer_format !== 'none'
          ? originalCase.answer_format : 'auto';
      }
      const explicit = /(?<!不)(?<!无需)(?<!不用)(降序|升序|[从由](大到小|小到大|高到低|低到高))/.test(question);
      if (explicit || (!orderExplicit && event?.target === $('eval-case-question'))) {
        $('eval-case-ordered').checked = explicit || (question === originalCase?.question && originalCase.ordered);
      }
      invalidateCaseDraft();
      updateDraftValidity();
      return;
    }
    const bound = state.dataset?.reference_one_click && state.referenceDraftIsBound;
    invalidateCaseDraft();
    if (bound) {
      state.referenceDraftStale = true;
      $('eval-case-preview-state').textContent = '题意或回答格式已修改，请重新生成参考答案。';
    }
  }
  $('eval-case-question')?.addEventListener('input', changeCaseMeaning);
  function updateDraftValidity() {
    const changed = state.referenceDraftIsBound && caseQuestion() !== boundQuestion;
    const currentQueries = readReferenceChecks().filter(c => c.sql);
    state.referenceDraftStale = changed && (currentQueries.length === 0 ||
      JSON.stringify(currentQueries.map(c => c.sql.replace(/\s+/g, ' '))) === boundSql);
    const warning = $('eval-case-preview-state');
    if (state.referenceDraftStale) warning.textContent = '问题已修改，请重新生成参考答案。';
    else if (readReferenceChecks().some(c => c.sql)) warning.textContent = '内容已修改，请重新预览。';
    if (changed && !state.referenceDraftStale) setCoverageReview(true);
  }
  function editReferenceDraft(event) {
    if (modernEditor()) {
      invalidateCaseDraft();
      if (event?.target.tagName === 'TEXTAREA' && state.generatedUnverified && sqlText() !== boundSql) {
        state.generatedUnverified = false;
        setCoverageReview(true);
      }
      updateDraftValidity();
      return;
    }
    state.referenceDraftStale = false;
    state.referenceDraftIsBound = true;
    if (state.generatedUnverified) {
      state.generatedUnverified = false;
      setCoverageReview(true);
    }
    invalidateCaseDraft();
  }
  $('eval-case-primary-check')?.addEventListener('input', editReferenceDraft);
  $('eval-case-extra-checks')?.addEventListener('input', editReferenceDraft);
  $('eval-case-format')?.addEventListener('change', changeCaseMeaning);
  $('eval-case-tolerance')?.addEventListener('input', () => {
    if (modernEditor()) changeCaseMeaning();
  });
  $('eval-case-ordered')?.addEventListener('change', () => {
    orderExplicit = true;
    if (modernEditor()) changeCaseMeaning();
  });
  $('eval-case-add-check')?.addEventListener('click', () => {
    appendReferenceCheck({}, true);
    if (modernEditor()) editReferenceDraft();
    else invalidateCaseDraft();
  });
  $('eval-start')?.addEventListener('click', (e) => {
    const error = liveStartError();
    if (error) return selectionNotice(error);
    const modelCount = state.selected.size;
    const caseCount = pickedCases().length;
    $('eval-confirm-description').textContent =
      '将在“' + (state.dataset?.name || '自定义测试集') + '”上运行：'
      + modelCount + ' 个模型 × ' + caseCount + ' 道题 = '
      + modelCount * caseCount + ' 个评估题次。';
    openDialogWithTrigger('eval-confirm', e.currentTarget);
  });
  $('eval-confirm-run')?.addEventListener('click', () => {
    closeDialogAndRestoreFocus('eval-confirm');
    void start('live');
  });
  $('eval-safety-start')?.addEventListener('click', () => start('safety'));
  $('eval-safety-stop')?.addEventListener('click', cancel);
  $('eval-safety-report')?.addEventListener('click', (event) => {
    const run = state.activeRun;
    if (run?.mode === 'safety' && run.report_available && !active()) void selectHistory(run.id, event.currentTarget);
  });
  $('eval-tab-live')?.addEventListener('click', () => selectMode('live'));
  $('eval-tab-safety')?.addEventListener('click', () => selectMode('safety'));
  $('eval-new')?.addEventListener('click', newEvaluation);
  $('eval-history-toggle')?.addEventListener('click', () => setHistoryDrawer(!state.historyDrawerOpen, !state.historyDrawerOpen));
  $('eval-history-close')?.addEventListener('click', () => setHistoryDrawer(false, true));
  $('eval-history-backdrop')?.addEventListener('click', () => setHistoryDrawer(false, true));
  $('eval-history-search')?.addEventListener('input', renderHistory);
  for (const id of ['eval-history-mode', 'eval-history-status', 'eval-history-sort']) {
    $(id)?.addEventListener('change', renderHistory);
  }
  $('eval-case-dialog')?.addEventListener('close', clearCasePreview);
  $('eval-history-select-all')?.addEventListener('click', selectAllHistory);
  $('eval-history-deselect-all')?.addEventListener('click', clearHistorySelection);
  $('eval-history-delete-selected')?.addEventListener('click', () => {
    const button = $('eval-history-delete-selected');
    return deleteHistory(undefined, button);
  });
  $('eval-cancel')?.addEventListener('click', () => {
    if (!workbench || state.run?.id === state.activeRun?.id) void cancel();
  });
  doc.querySelectorAll('#eval-comparison [data-sort]').forEach((button) =>
    button.addEventListener('click', () => {
      const sortKey = button.dataset.sort;
      state.comparisonSort =
        state.comparisonSort.key === sortKey
          ? { key: sortKey, direction: state.comparisonSort.direction === 'desc' ? 'asc' : 'desc' }
          : { key: sortKey, direction: sortKey === 'model' ? 'asc' : 'desc' };
      renderComparison(state.run?.models || []);
    })
  );
  doc.querySelectorAll('[data-close]').forEach((button) =>
    button.addEventListener('click', () => closeDialogAndRestoreFocus(button.dataset.close))
  );
  for (const id of ['eval-create-dialog', 'eval-manage-dialog', 'eval-dataset-dialog', 'eval-case-dialog', 'eval-case-preview-dialog', 'eval-confirm', 'eval-detail', 'eval-report-dialog']) {
    bindDialogFocusRestore(id);
  }
  for (const id of ['eval-case-model', 'eval-filter-status', 'eval-filter-query']) {
    $(id)?.addEventListener(id === 'eval-filter-query' ? 'input' : 'change', renderCaseTable);
  }

  // Important: pollInterval MUST be registered as the first setInterval so Node guard tests can invoke intervals[0].fn()
  const pollInterval = setIntervalFn(refreshStatus, 1500);
  const elapsedInterval = setIntervalFn(() => {
    if (workbench && state.mode === 'safety' && state.view === 'history'
        && state.safetyCompletion && Date.now() >= state.safetyCompletion.expiresAt) {
      renderSafetyCard();
    }
    doc.querySelectorAll('[data-current-elapsed]').forEach((node) => {
      const started = Number(node.dataset.startedAt);
      if (Number.isFinite(started)) node.textContent = elapsedText(Date.now() - started);
    });
  }, 1000);

  const ready = Promise.allSettled([
    loadModels(),
    loadDatasetCatalog(),
    loadHistory(),
    loadSafetyCases(),
    refreshStatus(),
  ]).then((results) => {
    if (destroyed) return;
    for (const result of results) if (result.status === 'rejected') notice(result.reason.message);
    if (workbench) {
      state.initialized = true;
      if (active() && state.activeRun.mode === 'safety') {
        void selectMode('safety');
      } else {
        state.followRun = false;
        applyMode('live');
        $('eval-history-mode').value = 'live';
        // The default is not a new navigation once the user has opened the test sets.
        if (state.view === 'datasets') { updateConfig(); return; }
        setWorkbenchView('history', false);
        renderHistory();
      }
      renderDatasetLibrary(); updateConfig(); return;
    }
    if (state.activeRun) {
      applyMode(state.activeRun.mode);
      if (!state.selectedHistoryId) render(state.activeRun);
    } else if (state.history.length) {
      applyMode(state.history[0].mode);
      void selectHistory(state.history[0].id);
    } else {
      applyMode('live');
    }
    updateConfig();
  });

  function destroy() {
    if (destroyed) return;
    destroyed = true;
    abortSuggestConfirmation();
    env.showFeedback?.($('eval-selection-toast'), '');
    const selectionToast = $('eval-selection-toast');
    if (selectionToast?.remove) selectionToast.remove();
    dialogError('dataset', '');
    dialogError('case', '');
    state.generation++;
    state.statusRefreshQueued = false;
    clearIntervalFn(pollInterval);
    clearIntervalFn(elapsedInterval);
    doc.removeEventListener?.('click', onDocClick);
    doc.removeEventListener?.('keydown', onDocKeyDown);
    if (workbench) win?.removeEventListener('click', onCreateLink, true);
  }

  return {
    state,
    caseDirty,
    ready,
    refreshStatus,
    requestStatusRefresh,
    destroy,
  };
}
