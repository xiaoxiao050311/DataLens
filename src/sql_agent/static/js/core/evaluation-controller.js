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
    datasetMutation: null,
    caseSelections: new Map(),
    preview: null,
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
    followRun: true,
    datasetLoading: false,
    datasetGeneration: 0,
    dialogGeneration: 0,
    pollBusy: false,
    statusRefreshQueued: false,
    generation: 0,
    safetyCount: 0,
    maxModels: 4,
    comparisonSort: { key: 'overall', direction: 'desc' },
    historyDrawerOpen: false,
    view: 'history',
    resultTab: 'overview',
    safetySelectedId: null,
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
        data = await response.json();
      } catch (error) {
        if (error?.name === 'AbortError') throw error;
        throw new Error('服务暂不可用，请检查本地工作台。');
      }
      if (destroyed) throw new DOMException('Evaluation page destroyed', 'AbortError');
      if (!response.ok) {
        const error = new Error(typeof data.detail === 'string' ? data.detail : '请求失败，请检查输入。');
        error.status = response.status;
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
    ];
    for (const [dialogId, toastId] of hosts) {
      if ($(dialogId)?.open) return $(toastId);
    }
    return $('eval-selection-toast') || $('eval-notice');
  }

  function notice(message,tone='warning') {
    if (destroyed) return;
    const el = selectionToastElement();
    if (!el) return;
    if (env.showFeedback) {
      env.showFeedback(el, message, tone, {transient: Boolean(message), floating: Boolean(message)});
      return;
    }
    el.textContent = message || '';
    el.hidden = !message;
  }


  // The workbench owns presentation only; all runs, datasets and evidence use existing APIs.
  function syncWorkbench() {
    if (!workbench) return;
    const {view, mode, run, resultTab} = state;
    const library = view === 'history' || view === 'datasets' || view === 'config';
    const results = view === 'result' && Boolean(run);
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
    $('eval-active-run').hidden = !active() || (results && run.id === state.activeRun?.id);
    $('eval-new').hidden = !library || !live || view === 'datasets';
    $('eval-history-toggle').hidden = library;
    $('eval-exports').hidden = !results || !run.report_available;
    $('eval-config-panel').hidden = view !== 'config';
    $('eval-config-panel').dataset.workbenchView = 'config';
    $('eval-config-title').textContent = '新建评估';
    $('eval-safety-config').hidden = live || view !== 'history';
    $('eval-run-panel').hidden = !results;
    $('eval-results').hidden = !results;
    $('eval-page-title').textContent = view === 'datasets' ? '测试集管理' : results ? (safety ? 'SQL 安全回归' : run.dataset || '评估结果') : '模型评估';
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
    const query = $('eval-dataset-search').value.trim().toLowerCase();
    const rows = state.datasets.filter(d => (!filter.value || d.source_id === filter.value) &&
      [d.name,d.description,d.source_name].filter(Boolean).join(' ').toLowerCase().includes(query));
    const target = $('eval-dataset-rows');
    target.replaceChildren(...rows.map(d => {
      const row = make('tr');
      const name = make('td');
      const button = make('button', d.name, 'eval-library-name');
      button.type = 'button'; button.addEventListener('click',()=>void openDatasetWorkspace(d));
      name.append(button);
      if (d.description) name.append(make('small',d.description,'eval-library-meta'));
      const status = d.source_deleted ? '原数据源已删除' : d.source_archived ? '数据源已归档' : !d.source_available ? '数据源不可用' : d.stale ? '基准已过期' : datasetBaselineLabel(d);
      row.dataset.datasetId = d.id;
      const action = make('td', null, 'eval-dataset-row-actions');
      const manage = make('button','管理题目','btn-secondary compact-btn');
      manage.type='button'; manage.dataset.datasetAction='manage';
      manage.addEventListener('click',()=>void openDatasetWorkspace(d, manage));
      const edit = make('button','编辑','text-button');
      edit.type='button'; edit.dataset.datasetAction='edit';
      edit.addEventListener('click',()=>void openDatasetLibraryAction(d, () => openDatasetDialog(true, edit)));
      const duplicate = make('button','复制','text-button');
      duplicate.type='button'; duplicate.dataset.datasetAction='duplicate';
      duplicate.addEventListener('click',()=>void openDatasetLibraryAction(d, () => duplicateDataset()));
      const remove = make('button','删除','text-button danger');
      remove.type='button'; remove.dataset.datasetAction='delete';
      remove.addEventListener('click',()=>void openDatasetLibraryAction(d, () => deleteDataset(remove)));
      action.append(manage, edit, duplicate, remove);
      row.append(name,make('td',sourceName(d.source_id)),make('td',d.case_count ?? '—'),make('td',status),make('td',d.updated_at ? new Date(d.updated_at).toLocaleString('zh-CN') : '—'),action);
      return row;
    }));
    $('eval-dataset-library-empty').hidden = rows.length > 0;
    $('eval-dataset-library-empty').textContent = state.datasets.length ? '没有匹配的测试集。' : '暂无测试集';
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
      if (state.dataset?.id !== dataset.id) await loadDataset(dataset.id);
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
    $('eval-model-count').textContent = state.selected.size + ' / ' + state.maxModels;
    $('eval-case-count').textContent = chosen.length + ' / ' + state.cases.length + ' 题';
    $('eval-estimate').textContent =
      '评估题次 ' + state.selected.size * chosen.length + '（' + state.selected.size + ' 模型 × ' + chosen.length + ' 题次）';
    if (workbench) $('eval-dataset-source-select').disabled = Boolean(state.datasetMutation);
    syncWorkbench();
  }

  function renderModels() {
    const target = $('eval-model-list');
    target.replaceChildren();
    const query = $('eval-model-search').value.trim().toLowerCase();
    for (const provider of state.catalog?.providers || []) {
      const visible = provider.models.filter((model) => (provider.name + ' ' + model).toLowerCase().includes(query));
      if (!visible.length) continue;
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
          if (checkbox.checked && state.selected.size < state.maxModels) {
            state.selected.set(id, { provider_id: provider.id, model });
          } else if (!checkbox.checked) {
            state.selected.delete(id);
          } else {
            checkbox.checked = false;
            selectionNotice('最多选择 ' + state.maxModels + ' 个模型');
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
    target.hidden = false;
    $('eval-dataset-empty').hidden = state.cases.length > 0;
    $('eval-dataset-empty').textContent = state.cases.length ? '' : '暂无测试题目。';
    if (dataset.source_deleted) {
      target.append(make('span', '原数据源已永久删除 · 测试集仅保留历史记录', 'dataset-state warning'));
    } else if (dataset.source_archived) {
      target.append(make('span', '数据源已归档 · 取消归档后可重新评估', 'dataset-state warning'));
    } else if (!dataset.source_available) {
      target.append(make('span', '数据源不可用 · 测试集保留历史记录', 'dataset-state warning'));
    } else if (dataset.stale) {
      target.append(make('span', '数据源已变化 · 请复制并重新确认', 'dataset-state warning'));
    } else if (dataset.needs_confirmation_count) {
      target.append(make('span', dataset.needs_confirmation_count + ' 道题待确认', 'dataset-state warning'));
    } else {
      target.append(make('span', datasetBaselineLabel(dataset, state.cases), 'dataset-state ready'));
    }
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
    $('eval-case-select-all').textContent = '全选';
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
      if (generation !== state.datasetGeneration || data.dataset.source_id !== state.sourceId) return;
      const previousId = state.dataset?.id;
      if (previousId && previousId !== id) state.caseSelections.set(previousId, new Set(state.custom));
      const choices = previousId === id ? new Set(state.custom) : new Set(state.caseSelections.get(id) || []);
      state.dataset = data.dataset;
      if (workbench) {
        const index = state.datasets.findIndex(d=>d.id === data.dataset.id);
        if (index >= 0) { const {cases, ...summary} = data.dataset; state.datasets[index] = summary; }
      }
      state.cases = data.dataset.cases || [];
      state.custom = new Set(
        state.cases
          .filter((c) => choices.has(c.id) && !c.needs_confirmation && !(c.reference_sql && !c.expected_result))
          .map((c) => c.id)
      );
      renderDatasetSelector();
      renderCases();
    } finally {
      if (generation === state.datasetGeneration) { state.datasetLoading = false; if (workbench) updateConfig(); }
    }
  }

  async function loadDatasetCatalog(preferredId) {
    const [sources, datasets] = await Promise.all([api('/api/sources'), api('/api/evaluation/datasets')]);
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
    await loadDataset(wanted);
    renderDatasetLibrary();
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
    if (dialogId === 'eval-case-dialog') hideSuggestConfirmToast();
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
    dialog.addEventListener('close', () => {
      if (dialogId === 'eval-dataset-dialog' && !dialog.open) dialogError('dataset', '');
      if (dialogId === 'eval-case-dialog' && !dialog.open) {
        dialogError('case', '');
        hideSuggestConfirmToast();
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
      if (trigger && typeof trigger.focus === 'function') {
        try {
          trigger.focus();
        } catch (_) {
          /* ignore */
        }
      }
    });
    dialog.addEventListener('cancel', (event) => {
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
    $('eval-dataset-description').value = editing ? state.dataset?.description || '' : '';
    $('eval-dataset-source-name').textContent = sourceName(state.sourceId);
    dialogError('dataset', '');
    openDialogWithTrigger('eval-dataset-dialog', trigger);
    $('eval-dataset-name').focus();
  }

  async function saveDataset() {
    const name = $('eval-dataset-name').value.trim();
    const description = $('eval-dataset-description').value.trim();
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
      let id;
      if (editingId) {
        id = editingId;
        await api('/api/evaluation/datasets/' + encodeURIComponent(id), { name, description }, 'PUT');
      } else {
        if (!sourceId) return dialogError('dataset', '请先选择数据源。');
        const data = await api('/api/evaluation/datasets', { source_id: sourceId, name, description });
        id = data.dataset.id;
      }
      if (state.datasetMutation !== token || state.sourceId !== token.sourceId) return;
      token.datasetId = id;
      if (fromLibrary) {
        state.sourceId = sourceId;
        if ($('eval-dataset-filter-source').value) $('eval-dataset-filter-source').value = sourceId;
        $('eval-dataset-search').value = '';
      }
      closeDialogAndRestoreFocus('eval-dataset-dialog', true);
      state.editingDatasetId = null;
      state.datasetDialogFromLibrary = false;
      await loadDatasetCatalog(id);
      if (workbench && !fromLibrary && state.view === 'datasets') $('eval-dataset-search').focus({preventScroll:true});
      notice('');
    } catch (error) {
      if ($('eval-dataset-dialog').open) dialogError('dataset', error.message);
      else notice(error.message);
    } finally {
      finishDatasetMutation(token);
      if (fromLibrary && !$('eval-dataset-dialog').open) $('eval-library-create').focus({preventScroll:true});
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
      env.showFeedback(toast, message, 'error', {transient: true, floating: true});
      return;
    }
    notice(message, 'error');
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

  function clearCasePreview() {
    state.dialogGeneration += 1;
    state.preview = null;
    state.activePreviewSeq = 0;
    $('eval-case-preview-result').hidden = true;
    $('eval-case-preview-result').replaceChildren();
    $('eval-case-preview-state').textContent = '尚未预览';
  }

  function openCaseDialog(caseId, trigger = null) {
    if (!state.dataset) return selectionNotice('请先选择自定义测试集。');
    if (active() || state.busy || state.datasetMutation || state.datasetLoading) return notice('当前评估或数据操作正在处理中，请稍候。');
    if (state.dataset.stale || !state.dataset.source_available || state.dataset.source_archived) {
      return notice('当前数据源版本不可用，请先复制测试集并重新确认。');
    }
    const item = state.cases.find((c) => c.id === caseId);
    state.editingCaseId = item?.id || null;
    $('eval-case-dialog-title').textContent = item ? '编辑测试题' : '添加测试题';
    $('eval-case-question').value = item?.question || '';
    $('eval-case-category').value = item?.category || '自定义';
    $('eval-case-format').value = item?.answer_format || 'none';
    $('eval-case-sql').value = item?.reference_sql || '';
    $('eval-case-tolerance').value = String(item?.tolerance ?? 0.000001);
    $('eval-case-ordered').checked = Boolean(item?.ordered);
    $('eval-case-save-unscored').hidden = Boolean(item?.reference_sql);
    clearCasePreview();
    dialogError('case', '');
    openDialogWithTrigger('eval-case-dialog', trigger);
    $('eval-case-question').focus();
  }

  function hideSuggestConfirmToast() {
    const toast = $('eval-suggest-confirm-toast');
    if (toast) toast.hidden = true;
  }

  function requestSuggestSql() {
    if (!state.dataset) return dialogError('case', '请先选择自定义测试集。');
    const question = $('eval-case-question').value.trim();
    if (!question) return dialogError('case', '请先填写用户问题。');
    if (state.suggestPending) return dialogError('case', 'SQL 正在生成，请稍候。');
    const toast = $('eval-suggest-confirm-toast');
    if (!toast) return dialogError('case', '无法显示生成确认提示，请稍后重试。');
    toast.hidden = false;
    $('eval-case-suggest-confirm')?.focus();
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
    $('eval-case-preview-result').hidden = true;
    $('eval-case-preview-result').replaceChildren();
    $('eval-case-preview-state').textContent = '正在生成候选 SQL…';
    button.setAttribute('aria-busy', 'true');
    if (label) label.textContent = '生成中…';
    dialogError('case', '');

    try {
      const body = { question };
      const data = await api(
        '/api/evaluation/datasets/' + encodeURIComponent(datasetId) + '/cases/suggest-sql',
        body
      );
      if (generation !== state.dialogGeneration || !$('eval-case-dialog').open || state.dataset?.id !== datasetId) return;
      $('eval-case-sql').value = data.sql;
      state.preview = null;
      $('eval-case-preview-result').hidden = true;
      $('eval-case-preview-result').replaceChildren();
      $('eval-case-preview-state').textContent = '候选 SQL 已生成' + (data.model ? ' · ' + data.model : '') + '，请预览并确认结果。';
    } catch (error) {
      if (generation === state.dialogGeneration && $('eval-case-dialog').open) dialogError('case', error.message);
    } finally {
      if (state.activeSuggestSeq === mySuggestSeq) {
        state.activeSuggestSeq = 0;
        state.suggestPending = false;
        button.removeAttribute('aria-busy');
        if (label) label.textContent = 'AI 生成 SQL';
      }
    }
  }

  let previewCounter = 0;

  async function previewCase() {
    if (!state.dataset) return dialogError('case', '请先选择自定义测试集。');
    if (state.suggestPending) return dialogError('case', 'SQL 正在生成，请稍候。');
    if (state.activePreviewSeq) return dialogError('case', '参考结果正在预览，请稍候。');
    const question = $('eval-case-question').value.trim();
    const reference_sql = $('eval-case-sql').value.trim();
    if (!question || !reference_sql) return dialogError('case', '请填写问题和参考 SQL。');
    clearCasePreview();
    const generation = state.dialogGeneration;
    const myPreviewSeq = ++previewCounter;
    state.activePreviewSeq = myPreviewSeq;
    $('eval-case-preview-state').textContent = '正在执行只读预览…';
    try {
      const data = await api(
        '/api/evaluation/datasets/' + encodeURIComponent(state.dataset.id) + '/cases/preview',
        { question, reference_sql }
      );
      if (generation !== state.dialogGeneration || !$('eval-case-dialog').open) return;
      state.preview = data.preview;
      const target = $('eval-case-preview-result');
      const result = data.preview.expected_result;
      const columnCount = result.columns.length;
      const rowCount = result.rows.length;
      const visibleResult = rowCount > 5 ? { ...result, rows: result.rows.slice(0, 5) } : result;
      const summary = rowCount === 0
        ? `结果为空 · 0 行 · ${columnCount} 列`
        : rowCount > 5
          ? `共 ${rowCount} 行 · ${columnCount} 列，仅展示前 5 行`
          : `${rowCount} 行 · ${columnCount} 列`;
      target.replaceChildren(make('p', summary, 'hint'));
      target.append(evidenceTable(visibleResult));
      target.hidden = false;
      $('eval-case-preview-state').textContent = columnCount > 5
        ? '预览成功 · 超过评分基准列数上限'
        : '预览成功 · 等待确认';
      dialogError('case', '');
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
    if (!state.preview) return dialogError('case', '请先预览参考结果。');
    if ((state.preview.expected_result?.columns?.length || 0) > 5) return dialogError('case', '评分基准必须包含 1–5 列，请调整参考 SQL 后重新预览。');
    if (active() || state.busy || state.datasetMutation) return dialogError('case', '当前评估或数据操作正在处理中，请稍候。');
    const datasetId = target.id;
    const token = beginDatasetMutation(datasetId);
    if (!token) return notice('另一个测试集操作正在保存，请稍候。');
    const body = {
      preview_id: state.preview.preview_id,
      confirmed: true,
      category: $('eval-case-category').value.trim() || '自定义',
      answer_format: $('eval-case-format').value,
      ordered: $('eval-case-ordered').checked,
      tolerance: Number($('eval-case-tolerance').value),
    };
    if (state.editingCaseId) body.case_id = state.editingCaseId;
    try {
      const data = await api(
        '/api/evaluation/datasets/' + encodeURIComponent(datasetId) + '/cases/confirm',
        body
      );
      if (state.datasetMutation !== token || state.sourceId !== token.sourceId) return;
      const id = data.case.id;
      closeDialogAndRestoreFocus('eval-case-dialog', true);
      await loadDatasetCatalog(datasetId);
      state.custom.add(id);
      renderCases();
      dialogError('case', '');
    } catch (error) {
      dialogError('case', error.message);
    } finally {
      finishDatasetMutation(token);
    }
  }

  async function saveUnscoredCase() {
    const target = state.dataset;
    if (!target) return dialogError('case', '请先选择自定义测试集。');
    if (active() || state.busy || state.datasetMutation) return dialogError('case', '当前评估或数据操作正在处理中，请稍候。');
    const datasetId = target.id;
    const question = $('eval-case-question').value.trim();
    const category = $('eval-case-category').value.trim() || '自定义';
    if (!question) return dialogError('case', '请填写用户问题。');
    const existing = state.cases.find((c) => c.id === state.editingCaseId);
    if (existing?.reference_sql) {
      return dialogError('case', '已确认参考基准的题目不能直接改为探索题，请新建探索题。');
    }
    const token = beginDatasetMutation(datasetId);
    if (!token) return notice('另一个测试集操作正在保存，请稍候。');
    try {
      let data;
      if (state.editingCaseId) {
        data = await api(
          '/api/evaluation/datasets/' + encodeURIComponent(datasetId) + '/cases/' + encodeURIComponent(state.editingCaseId),
          { question, category, answer_format: 'none' },
          'PUT'
        );
      } else {
        data = await api('/api/evaluation/datasets/' + encodeURIComponent(datasetId) + '/cases', {
          question,
          category,
        });
      }
      if (state.datasetMutation !== token || state.sourceId !== token.sourceId) return;
      const id = data.case.id;
      closeDialogAndRestoreFocus('eval-case-dialog', true);
      await loadDatasetCatalog(datasetId);
      state.custom.add(id);
      renderCases();
      dialogError('case', '');
    } catch (error) {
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
    if (!state.cases.some((item) => item.id === caseId)) return selectionNotice('请选择要删除的测试题。');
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
        '/api/evaluation/datasets/' + encodeURIComponent(datasetId) + '/cases/' + encodeURIComponent(caseId),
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
      text || { passed: '通过', failed: '未通过', error: '异常', unscored: '仅统计执行', sql_only: '仅评 SQL' }[status] || 'N/A',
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
    if (sortKey === 'model') return model.model || '';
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

  function renderMetricChart(id, models, metricKey, duration = false) {
    const target = $(id);
    target.replaceChildren();
    const values = models.map((model) => ({
      model: model.model,
      value: duration ? model.summary?.mean_duration_ms : model.summary?.[metricKey]?.rate,
    }));
    const valid = values.map((item) => item.value).filter((value) => Number.isFinite(value));
    if (valid.length < 2) return false;
    const max = duration ? Math.max(1, ...valid) : 1;
    for (const item of values) {
      const row = make('div', null, 'metric-chart-row');
      const name = make('span', item.model, 'metric-chart-model');
      name.title = item.model;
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
    const evaluatedModelCount = models.filter(model => (model.cases || []).length > 0).length;
    $('comparison-title').textContent = evaluatedModelCount > 1 ? '模型效果对比' : '模型评估指标';
    const chartGrid = $('eval-comparison-charts');
    chartGrid.hidden = evaluatedModelCount < 2;
    for (const model of ordered) {
      const row = make('tr');
      row.append(make('td', model.model, 'model-cell'));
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
      const visible = evaluatedModelCount > 1 && renderMetricChart(id, ordered, key, duration);
      $(id).closest('.comparison-chart-card').hidden = !visible;
      if (visible) visibleCharts += 1;
    }
    chartGrid.hidden = evaluatedModelCount < 2 || visibleCharts === 0;
    updateSortHeaders();
  }

  function updateModelFilter(models) {
    const select = $('eval-case-model');
    const prev = select.value;
    if (select.options.length !== models.length || models.some((m, i) => select.options[i]?.textContent !== m.model)) {
      select.replaceChildren();
      models.forEach((m, i) => {
        const option = make('option', m.model);
        option.value = String(i);
        select.append(option);
      });
      if (prev !== '' && models[Number(prev)]) select.value = prev;
      else if (models.length) select.selectedIndex = 0;
    }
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
      row.append(
        make('td', questionLabel),
        make('td', item.question, 'question-cell'),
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
        error: '异常',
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
      for (const [index, model] of (run.models || []).entries()) {
        const group = make('section', null, 'timeline-group');
        group.append(make('h4', model.model, 'timeline-model-heading'));
        const rows = make('div', null, 'timeline-items');
        for (const id of run.case_ids || []) {
          const result = (model.cases || []).find((item) => item.id === id);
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
            '第 ' + (run.case_ids.indexOf(id) + 1) + ' 题',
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
    $('eval-cancel').hidden = !active() || !run || run.id !== state.activeRun?.id || run.phase === 'saving';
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
      $('eval-current').textContent = run.current
        ? run.current.type === 'safety'
          ? (safetyPreflight ? 'SQL 安全预检查 · ' : '安全测试 · ') + (run.current.name || run.current.case_id)
          : [run.current.model, run.case_ids.includes(run.current.case_id) ? '第 ' + (run.case_ids.indexOf(run.current.case_id) + 1) + ' 题' : null, run.current.question].filter(Boolean).join(' · ')
        : safetyPreflight ? '正在执行 SQL 安全预检查，通过后才会调用模型。' : phases[run.phase] || '';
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
                  : '后台运行，离开页面不中断。');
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
    const table = make('table');
    const head = make('thead');
    const headrow = make('tr');
    for (const col of result.columns || []) headrow.append(make('th', col));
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
    $('eval-detail-subtitle').textContent = state.run.models[modelIndex].model;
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
      const grid = make('div', null, 'detail-evidence-grid');
      const hasReference = Boolean(item.scored && item.reference_sql && item.expected);
      if (hasReference) {
        const ref = make('section', null, 'evidence');
        ref.append(make('h3', '参考 SQL'), make('pre', item.reference_sql),
          make('p', '标准查询结果', 'hint'), evidenceTable(item.expected));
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
        button.append(
          make('strong', title, 'eval-history-title'),
          make(
            'span',
            [item.source_name ? item.source_name + (item.source_deleted ? '（已永久删除）' : '') : '', ...(item.models || []).map((m) => m.model)]
              .filter(Boolean)
              .join(' · '),
            'eval-history-meta'
          ),
          make('span', count, 'eval-history-meta'),
          make('span', new Date(item.created_at).toLocaleString('zh-CN') + ' · ' + (labels[item.status] || item.status), 'eval-history-date')
        );
        button.addEventListener('click', () => {
          void selectHistory(item.id);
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
          viewReport.addEventListener('click',()=>void selectHistory(item.id));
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
          modelCell.title = models.map(m=>m.model).join(' · ');
          const planned = Number.isInteger(item.total) ? item.total : models.length * item.case_count;
          const completed = Number.isInteger(item.completed) ? item.completed : 0;
          const attempts = make('span',completed + ' / ' + planned,'eval-history-cell');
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
            void selectHistory(item.id);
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
    $('eval-history-select-all').textContent = '全选';
    $('eval-history-delete-selected').textContent = '删除' + (state.historySelection.size ? ' (' + state.historySelection.size + ')' : '');
  }

  function selectAllHistory() {
    if (state.historyDeleting) return selectionNotice('删除请求正在处理，请稍候。');
    const items = visibleHistory();
    if (!items.some(item => !state.historySelection.has(item.id))) return;
    for (const item of items) state.historySelection.add(item.id);
    renderHistory();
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
    state.maxModels = data.max_models;
    $('eval-safety-count').textContent = state.safetyCount + ' 项检查';
    updateIdleModeCopy();
    updateConfig();
  }

  async function selectHistory(runId) {
    if (destroyed || state.historyDeleting || state.datasetMutation) return;
    const generation = ++state.generation;
    state.followRun = false;
    try {
      const data = await api('/api/evaluation/history/' + encodeURIComponent(runId));
      if (generation !== state.generation) return;
      state.selectedHistoryId = runId;
      if (workbench) { state.view = 'result'; state.resultTab = 'overview'; }
      applyMode(data.run.mode);
      render(data.run, true);
      renderHistory();
      if (workbench) {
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
      if (state.followRun && (!data.run || data.run.mode === state.mode || !state.run)) {
        if (JSON.stringify(data.run) !== JSON.stringify(state.run)) {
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
    if (state.dataset.stale || !state.dataset.source_available || state.dataset.source_archived) return '当前测试集不可用，请先恢复或复制测试集。';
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
    state.followRun = true;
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
      if (workbench) { state.safetySelectedId = null; setWorkbenchView('result'); }
      render(data.run);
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
    if (workbench) { $('eval-cancel').textContent = '正在停止…'; $('eval-cancel').setAttribute('aria-busy','true'); }
    try {
      state.activeRun = (await api('/api/evaluation/run/' + encodeURIComponent(state.activeRun.id) + '/cancel', {})).run;
      render(state.activeRun);
    } catch (error) {
      notice(error.message);
    } finally {
      state.busy = false;
      $('eval-cancel').disabled = state.activeRun?.status === 'cancelling';
      if (workbench) { const stopping = state.activeRun?.status === 'cancelling'; $('eval-cancel').textContent = stopping ? '正在停止…' : state.activeRun?.mode === 'safety' ? '停止回归' : '停止评估'; $('eval-cancel').setAttribute('aria-busy',String(stopping)); }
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
    $('eval-active-run').addEventListener('click', () => {
      if (state.datasetMutation) return notice('测试集正在保存，请稍候。');
      if (!active()) return;
      state.generation += 1; state.followRun = true; state.selectedHistoryId = null;
      applyMode(state.activeRun.mode); $('eval-history-mode').value = state.mode;
      setWorkbenchView('result'); render(state.activeRun);
    });
    $('eval-dataset-search').addEventListener('input', renderDatasetLibrary);
    $('eval-dataset-filter-source').addEventListener('change', renderDatasetLibrary);
    $('eval-library-create').addEventListener('click', () => void createDatasetFromLibrary());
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
  $('eval-refresh-models')?.addEventListener('click', () => loadModels().catch((error) => notice(error.message)));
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
  $('eval-case-list')?.addEventListener('click', (event) => {
    const edit = event.target.closest?.('[data-case-edit]');
    const remove = event.target.closest?.('[data-case-delete]');
    if (edit) openCaseDialog(edit.dataset.caseEdit, edit);
    else if (remove) deleteCase(remove.dataset.caseDelete, remove);
  });
  $('eval-category')?.addEventListener('change', renderCases);
  $('eval-case-suggest')?.addEventListener('click', requestSuggestSql);
  $('eval-case-suggest-confirm')?.addEventListener('click', () => {
    hideSuggestConfirmToast();
    return executeSuggestSql();
  });
  $('eval-case-suggest-cancel')?.addEventListener('click', () => {
    hideSuggestConfirmToast();
    $('eval-case-suggest')?.focus();
  });
  $('eval-case-preview')?.addEventListener('click', previewCase);
  $('eval-case-confirm')?.addEventListener('click', confirmCase);
  $('eval-case-save-unscored')?.addEventListener('click', saveUnscoredCase);
  $('eval-case-question')?.addEventListener('input', clearCasePreview);
  $('eval-case-sql')?.addEventListener('input', clearCasePreview);
  $('eval-start')?.addEventListener('click', (e) => {
    const error = liveStartError();
    if (error) return selectionNotice(error);
    $('eval-confirm-description').textContent =
      '将在“' +
      (state.dataset?.name || '自定义测试集') +
      '”上运行 ' +
      state.selected.size +
      ' 个模型，每个模型 ' +
      pickedCases().length +
      ' 道题，共 ' +
      state.selected.size * pickedCases().length +
      ' 题次。';
    openDialogWithTrigger('eval-confirm', e.currentTarget);
  });
  $('eval-confirm-run')?.addEventListener('click', () => {
    closeDialogAndRestoreFocus('eval-confirm');
    void start('live');
  });
  $('eval-safety-start')?.addEventListener('click', () => start('safety'));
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
  $('eval-history-delete-selected')?.addEventListener('click', () => {
    const button = $('eval-history-delete-selected');
    return deleteHistory(undefined, button);
  });
  $('eval-cancel')?.addEventListener('click', cancel);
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
  for (const id of ['eval-create-dialog', 'eval-manage-dialog', 'eval-dataset-dialog', 'eval-case-dialog', 'eval-confirm', 'eval-detail']) {
    bindDialogFocusRestore(id);
  }
  for (const id of ['eval-case-model', 'eval-filter-status', 'eval-filter-query']) {
    $(id)?.addEventListener(id === 'eval-filter-query' ? 'input' : 'change', renderCaseTable);
  }

  // Important: pollInterval MUST be registered as the first setInterval so Node guard tests can invoke intervals[0].fn()
  const pollInterval = setIntervalFn(refreshStatus, 1500);
  const elapsedInterval = setIntervalFn(() => {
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
      if (active()) { applyMode(state.activeRun.mode); $('eval-history-mode').value = state.mode; setWorkbenchView('result'); render(state.activeRun); }
      else { state.followRun = false; applyMode('live'); $('eval-history-mode').value = 'live'; setWorkbenchView('history'); renderHistory(); }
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
    ready,
    refreshStatus,
    requestStatusRefresh,
    destroy,
  };
}
