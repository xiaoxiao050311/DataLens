(() => {
  'use strict';
  const $ = id => document.getElementById(id);
  const make = (tag, text, cls) => {
    const el = document.createElement(tag);
    if (text !== undefined && text !== null) el.textContent = String(text);
    if (cls) el.className = cls;
    return el;
  };
  const state = {
    catalog:null, selected:new Map(), cases:[], safetyCases:[], custom:new Set(),
    sources:[], sourceId:null, datasets:[], dataset:null, caseSelections:new Map(), preview:null, editingCaseId:null, editingDatasetId:null,
    historySelection:new Set(), run:null, activeRun:null, history:[], selectedHistoryId:null,
    mode:'live', busy:false, historyBusy:false, historyDeleting:false, datasetDeleting:false, caseDeleting:false, followRun:true, datasetLoading:false, datasetGeneration:0, dialogGeneration:0, pollBusy:false, statusRefreshQueued:false, generation:0, safetyCount:0, maxModels:4,
    comparisonSort:{key:'overall',direction:'desc'}
  };
  const categories = {};
  const labels = {idle:'未开始',running:'运行中',cancelling:'停止中',completed:'已完成',failed:'失败',cancelled:'已停止'};
  const phases = {preparing:'正在准备自定义数据源快照…',safety:'正在运行 SQL 安全回归…',
    evaluating:'正在评估模型…',cleanup:'正在释放并清理临时数据库…',saving:'正在保存本地报告…',finished:'任务已结束。'};
  const active = () => state.activeRun && ['running','cancelling'].includes(state.activeRun.status);
  const key = (provider, model) => JSON.stringify([provider,model]);
  const pickedCases = () => state.cases.filter(c => state.custom.has(c.id)
    && !c.needs_confirmation && !(c.reference_sql && !c.expected_result)).map(c => c.id);

  async function api(path, body, method) {
    const verb = method || (body === undefined ? 'GET' : 'POST');
    const options = {method:verb, cache:'no-store'};
    if (body !== undefined) {
      options.headers = {'Content-Type':'application/json'};
      options.body = JSON.stringify(body);
    }
    const response = await fetch(path, options);
    let data;
    try { data = await response.json(); } catch (_) { throw new Error('服务暂不可用，请检查本地工作台。'); }
    if (!response.ok) {
      const error = new Error(typeof data.detail === 'string' ? data.detail : '请求失败，请检查输入。');
      error.status = response.status;
      throw error;
    }
    return data;
  }
  function notice(message) {
    $('eval-notice').textContent = message || '';
    $('eval-notice').hidden = !message;
  }

  function updateConfig() {
    const chosen = pickedCases();
    const selected = state.cases.filter(c => state.custom.has(c.id));
    const pending = selected.some(c => c.needs_confirmation || (c.reference_sql && !c.expected_result));
    const stale = !state.dataset || state.dataset.stale || !state.dataset.source_available || state.dataset.source_archived;
    const locked = Boolean(active() || state.busy);
    $('eval-model-count').textContent = state.selected.size + ' / ' + state.maxModels;
    $('eval-case-count').textContent = chosen.length + ' / ' + state.cases.length + ' 题';
    $('eval-estimate').textContent = '预计 ' + (state.selected.size * chosen.length) + ' 题次（' +
      state.selected.size + ' 模型 × ' + chosen.length + ' 题）';
    $('eval-start').disabled = locked || stale || pending || !state.selected.size || !chosen.length;
    $('eval-safety-start').disabled = locked;
    $('eval-refresh-models').disabled = locked;
    $('eval-source-switch').disabled = locked || !state.sources.length;
    $('eval-dataset-select').disabled = locked || !state.datasets.some(d=>d.source_id===state.sourceId);
    const currentSource = state.sources.find(source => source.id === state.sourceId);
    $('eval-dataset-create').disabled = locked || !currentSource || currentSource.deleted || currentSource.archived;
    $('eval-dataset-rename').disabled = locked || !state.dataset;
    $('eval-dataset-duplicate').disabled = locked || !state.dataset || !state.dataset.source_available || state.dataset.source_archived;
    $('eval-dataset-delete').disabled = locked || !state.dataset || state.datasetDeleting;
    $('eval-case-add').disabled = locked || stale;
    $('eval-case-select-all').disabled = locked || stale || !state.cases.length;
    $('eval-case-list').querySelectorAll('input[type=checkbox]').forEach(el => {
      const item = state.cases.find(c => c.id === el.dataset.caseId);
      el.disabled = locked || stale || Boolean(item?.needs_confirmation || (item?.reference_sql && !item?.expected_result));
    });
    $('eval-case-list').querySelectorAll('[data-case-edit],[data-case-delete]').forEach(el => {
      el.disabled = locked || (stale && el.hasAttribute('data-case-edit')) || (state.caseDeleting && el.hasAttribute('data-case-delete'));
    });
    $('eval-model-list').querySelectorAll('input').forEach(el => {
      el.disabled = locked || (!el.checked && state.selected.size >= state.maxModels);
    });
  }
  function renderModels() {
    const target = $('eval-model-list');
    target.replaceChildren();
    const query = $('eval-model-search').value.trim().toLowerCase();
    for (const provider of (state.catalog?.providers || [])) {
      const visible = provider.models.filter(model => (provider.name+' '+model).toLowerCase().includes(query));
      if (!visible.length) continue;
      const group = make('div',null,'model-group');
      group.append(make('div',provider.name,'model-provider'));
      for (const model of visible) {
        const id = key(provider.id,model), label = make('label',null,'model-option');
        const checkbox = make('input');
        checkbox.type='checkbox';checkbox.checked=state.selected.has(id);
        const name=make('span',model,'model-name');name.title=model;
        checkbox.setAttribute('aria-label',provider.name+'：'+model);
        checkbox.addEventListener('change',() => {
          if (checkbox.checked && state.selected.size < state.maxModels)
            state.selected.set(id,{provider_id:provider.id,model});
          else if (!checkbox.checked) state.selected.delete(id);
          else checkbox.checked=false;
          updateConfig();
        });
        label.append(checkbox,name);
        if (state.catalog.active?.provider_id === provider.id && state.catalog.active?.model === model)
          label.append(make('span','聊天使用中','active-tag'));
        group.append(label);
      }
      target.append(group);
    }
    if (!target.children.length) target.append(make('p',state.catalog?.providers?.length ?
      '没有匹配的模型。' : '暂无可用模型，请先在系统设置中配置供应商。','muted'));
    updateConfig();
  }

  async function loadModels() {
    const initial = state.catalog === null;
    const catalog = await api('/api/model-catalog');
    const available = new Set(catalog.providers.flatMap(p => p.models.map(m => key(p.id,m))));
    for (const id of state.selected.keys()) if (!available.has(id)) state.selected.delete(id);
    if (initial && catalog.active) {
      const a=catalog.active;
      if (available.has(key(a.provider_id,a.model))) state.selected.set(key(a.provider_id,a.model),a);
    }
    state.catalog=catalog;
    renderModels();
  }

  function visibleCases() {
    const category = $('eval-category').value;
    return state.cases.filter(c => category === 'all' || c.category === category);
  }

  const sourceName = id => {
    const source=state.sources.find(item=>item.id===id);
    return source ? source.name+(source.deleted?'（已永久删除）':source.unavailable?'（不可用）':source.archived?'（已归档）':'') : '未选择';
  };
  function closeSourceMenu() {
    $('eval-source-menu').hidden = true;
    $('eval-source-switch').setAttribute('aria-expanded','false');
  }
  function renderSourceSwitcher() {
    const button=$('eval-source-switch'),menu=$('eval-source-menu');
    button.textContent = state.sourceId ? sourceName(state.sourceId)+' ▾' : '选择数据源 ▾';
    button.title=state.sourceId?sourceName(state.sourceId):'选择已导入的数据源';
    menu.replaceChildren();
    for(const source of state.sources) {
      const option=make('button', sourceName(source.id), 'source-switch-option');
      option.type='button';
      option.dataset.sourceId=source.id;
      if(source.deleted||source.unavailable||source.archived)option.title='仅可查看和清理已有测试集，当前无法新建或运行评估';
      option.setAttribute('aria-pressed',String(state.sourceId===source.id));
      if (source.id===state.sourceId) option.classList.add('selected');
      option.addEventListener('click',async()=>{
        closeSourceMenu();
        await switchSource(source.id);
      });
      menu.append(option);
    }
    const manage=make('a','前往数据源管理 ↗','source-switch-manage');manage.href='/sources';
    menu.append(manage);
  }
  function matchingDatasets() {
    return state.datasets.filter(item=>item.source_id===state.sourceId);
  }
  async function switchSource(id) {
    if (!state.sources.some(source=>source.id===id)) return;
    if (state.sourceId===id) return;
    state.sourceId=id;
    renderSourceSwitcher();
    await loadDataset(matchingDatasets()[0]?.id||'');
    notice('');
  }
  function renderDatasetSelector() {
    const select = $('eval-dataset-select');
    const previous = state.dataset?.source_id===state.sourceId ? state.dataset?.id : select.value;
    select.replaceChildren(make('option','选择测试集'));
    select.options[0].value='';
    for (const item of matchingDatasets()) {
      const option = make('option', item.name + (item.source_deleted ? ' · 原数据源已删除' : item.stale ? ' · 已过期' : ''));
      option.value = item.id;
      select.append(option);
    }
    select.value = matchingDatasets().some(item => item.id === previous) ? previous : '';
  }

  function renderDatasetMeta() {
    const target = $('eval-dataset-meta');
    target.replaceChildren();
    const dataset = state.dataset;
    if (!dataset) {
      target.hidden = true;
      $('eval-dataset-empty').hidden = false;
      const empty=$('eval-dataset-empty');
      const source=state.sources.find(item=>item.id===state.sourceId);
      empty.textContent=source&&(source.archived||source.deleted||source.unavailable)?'此数据源当前不可用于新评估。':source?'此数据源还没有测试集，点击“＋”创建。':'请先导入数据源或恢复备份。';
      if(!state.sources.length){const link=make('a','前往数据源管理 ↗');link.href='/sources';empty.append(' ',link);}
      return;
    }
    target.hidden = false;
    $('eval-dataset-empty').hidden = state.cases.length > 0;
    $('eval-dataset-empty').textContent = state.cases.length
      ? '' : '这个测试集还没有题目，点击“添加题目”开始创建。';
    target.append(make('span', dataset.source_name || '数据源不可用', 'dataset-source-name'));
    target.append(make('span', dataset.case_count + ' 道题', 'dataset-meta-item'));
    if (dataset.source_deleted)
      target.append(make('span','原数据源已永久删除 · 测试集仅保留历史记录','dataset-state warning'));
    else if (dataset.source_archived) target.append(make('span','数据源已归档 · 取消归档后可重新评估','dataset-state warning'));
    else if (!dataset.source_available) target.append(make('span','数据源不可用 · 测试集保留历史记录','dataset-state warning'));
    else if (dataset.stale) target.append(make('span','数据源已变化 · 请复制并重新确认','dataset-state warning'));
    else if (dataset.needs_confirmation_count)
      target.append(make('span',dataset.needs_confirmation_count + ' 道题待确认','dataset-state warning'));
    else target.append(make('span', state.cases.some(c=>c.reference_sql)?'基准已确认':'尚无评分基准','dataset-state ready'));
  }

  function renderCases() {
    const list = $('eval-case-list');
    list.replaceChildren();
    const select = $('eval-category');
    const previousCategory = select.value || 'all';
    select.replaceChildren(make('option','全部分类'));
    select.options[0].value = 'all';
    for (const category of new Set(state.cases.map(c => c.category || '自定义'))) {
      const option = make('option', categories[category] || category);
      option.value = category;
      select.append(option);
    }
    select.value = [...select.options].some(o => o.value === previousCategory) ? previousCategory : 'all';

    for (const item of visibleCases()) {
      const row = make('div', null, 'case-option');
      const checkbox = make('input');
      checkbox.type = 'checkbox';
      checkbox.dataset.caseId = item.id;
      checkbox.checked = state.custom.has(item.id);
      checkbox.setAttribute('aria-label','选择题目 ' + item.id);
      checkbox.addEventListener('change', () => {
        if (checkbox.checked) state.custom.add(item.id);
        else state.custom.delete(item.id);
        updateConfig();
      });
      const main = make('div', null, 'case-option-main');
      main.append(make('strong','第 '+(state.cases.indexOf(item)+1)+' 题'),make('span',item.question));
      const meta = make('div',null,'case-option-meta');
      meta.append(make('span',item.category || '自定义','case-category'));
      if (item.needs_confirmation || (item.reference_sql && !item.expected_result))
        meta.append(make('span','待确认','case-pending'));
      else if (!item.reference_sql) meta.append(make('span','探索题','case-unscored'));
      else meta.append(make('span',item.answer_format==='none'?'SQL 评分':item.answer_format==='scalar'?'单值':'表格','case-format'));
      const actions = make('div',null,'case-option-actions');
      const edit = make('button','编辑','text-button');
      edit.type = 'button'; edit.dataset.caseEdit = item.id;
      const remove = make('button','删除','text-button danger');
      remove.type = 'button'; remove.dataset.caseDelete = item.id;
      actions.append(edit,remove);
      row.append(checkbox,main,meta,actions);
      list.append(row);
    }
    const selectable=visibleCases().filter(item=>!item.needs_confirmation && !(item.reference_sql && !item.expected_result));
    $('eval-case-select-all').textContent = selectable.length && selectable.every(item => state.custom.has(item.id)) ? '取消全选' : '全选';
    renderDatasetMeta();
    updateConfig();
  }

  async function loadDataset(id) {
    const generation=++state.datasetGeneration;
    if (!id) {
      state.datasetLoading = false;
      if (state.dataset) state.caseSelections.set(state.dataset.id,new Set(state.custom));
      state.dataset = null; state.cases = []; state.custom.clear();
      renderDatasetSelector(); renderCases(); return;
    }
    state.datasetLoading = true;
    try {
      const data = await api('/api/evaluation/datasets/' + encodeURIComponent(id));
      if (generation!==state.datasetGeneration || data.dataset.source_id!==state.sourceId) return;
      const previousId = state.dataset?.id;
      if (previousId && previousId!==id) state.caseSelections.set(previousId,new Set(state.custom));
      const choices=previousId===id?new Set(state.custom):new Set(state.caseSelections.get(id)||[]);
      state.dataset = data.dataset;
      state.cases = data.dataset.cases || [];
      state.custom=new Set(state.cases.filter(c=>choices.has(c.id)&&!c.needs_confirmation&&
        !(c.reference_sql&&!c.expected_result)).map(c=>c.id));
      renderDatasetSelector();
      renderCases();
    } finally {
      if (generation === state.datasetGeneration) state.datasetLoading = false;
    }
  }

  async function loadDatasetCatalog(preferredId) {
    const [sources, datasets] = await Promise.all([
      api('/api/sources'), api('/api/evaluation/datasets')
    ]);
    state.datasets = datasets.items || [];
    const registered = sources || [];
    // Historical test sets remain accessible even if their source cannot run.
    const usedIds = new Set(state.datasets.map(item=>item.source_id));
    state.sources = registered.filter(source=>!source.archived);
    state.sources.push(...registered.filter(source=>source.archived&&usedIds.has(source.id)));
    const historical = new Map();
    for (const item of state.datasets) {
      if (!item.source_available && item.source_id && !state.sources.some(source=>source.id===item.source_id)) {
        historical.set(item.source_id, {
          id:item.source_id, name:item.source_name || '原数据源',
          archived:true, deleted:Boolean(item.source_deleted), unavailable:true
        });
      }
    }
    state.sources.push(...historical.values());
    if (!state.sources.some(item=>item.id===state.sourceId)) {
      state.sourceId=state.sources.find(item=>item.id===state.dataset?.source_id)?.id||
        state.sources[0]?.id||null;
    }
    renderSourceSwitcher();
    const allowed=matchingDatasets();
    const preferred=allowed.find(item=>item.id===preferredId)?.id;
    const wanted=preferred||
      allowed.find(item=>item.id===state.dataset?.id)?.id||
      allowed[0]?.id||'';
    await loadDataset(wanted);
  }

  function openDatasetDialog(editing) {
    state.editingDatasetId = editing && state.dataset ? state.dataset.id : null;
    $('eval-dataset-dialog-title').textContent = state.editingDatasetId ? '编辑测试集' : '新建测试集';
    $('eval-dataset-name').value = editing ? state.dataset?.name || '' : '';
    $('eval-dataset-description').value = editing ? state.dataset?.description || '' : '';
    $('eval-dataset-source-name').textContent = sourceName(state.sourceId);
    dialogError('dataset','');
    $('eval-dataset-dialog').showModal();
    $('eval-dataset-name').focus();
  }

  function dialogError(kind,message) {
    const el=$('eval-'+kind+'-error'); el.textContent=message;el.hidden=!message;
  }
  async function saveDataset() {
    const name = $('eval-dataset-name').value.trim();
    const description = $('eval-dataset-description').value.trim();
    if (!name) return dialogError('dataset','请填写测试集名称。');
    $('eval-dataset-save').disabled=true;
    try {
      let id;
      if (state.editingDatasetId) {
        id = state.editingDatasetId;
        await api('/api/evaluation/datasets/' + encodeURIComponent(id),{name,description},'PUT');
      } else {
        const source_id = state.sourceId;
        if (!source_id) return dialogError('dataset','请先选择数据源。');
        const data = await api('/api/evaluation/datasets',{source_id,name,description});
        id = data.dataset.id;
      }
      $('eval-dataset-dialog').close();
      state.editingDatasetId = null;
      await loadDatasetCatalog(id);
      notice('');
    } catch (error) { dialogError('dataset',error.message); }
    finally { $('eval-dataset-save').disabled=false; }
  }

  async function duplicateDataset() {
    if (!state.dataset) return;
    try {
      const data = await api('/api/evaluation/datasets/' + encodeURIComponent(state.dataset.id) + '/duplicate',{});
      await loadDatasetCatalog(data.dataset.id);
      notice(data.dataset.needs_confirmation_count
        ? '测试集已复制。数据源版本变化，原参考结果需要逐题重新确认。'
        : '测试集已复制。');
    } catch (error) { notice(error.message); }
  }

  async function deleteDataset() {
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
    if (!target && !state.datasetLoading) return;
    if (state.datasetLoading || !target || target.source_id !== sourceId ||
        (selectedId && selectedId !== target.id)) {
      return notice('数据源或测试集正在切换，请等待加载完成后再删除。');
    }
    const ok = window.showConfirmDialog
      ? await window.showConfirmDialog({
          title: '删除自定义测试集',
          message: '删除测试集「' + target.name + '」？已生成的评估历史报告不会删除。',
          confirmText: '确认删除',
          trigger: $('eval-dataset-delete')
        })
      : window.confirm('删除这个测试集？已生成的评估历史不会删除。');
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
    if (state.datasetLoading || state.datasetGeneration !== datasetGeneration || !state.dataset ||
        state.dataset.id !== target.id || state.dataset.source_id !== state.sourceId ||
        state.sourceId !== sourceId || (currentSelect && currentSelect !== target.id)) {
      return notice('当前数据源或测试集已切换，已取消删除操作。');
    }
    state.datasetDeleting = true;
    updateConfig();
    try {
      const id = target.id;
      await api('/api/evaluation/datasets/' + encodeURIComponent(id),undefined,'DELETE');
      state.caseSelections.delete(id);
      state.dataset = null;
      await loadDatasetCatalog();
      notice('');
    } catch (error) {
      notice(error.message);
      if (error.status === 409) requestStatusRefresh();
    }
    finally {
      state.datasetDeleting = false;
      updateConfig();
    }
  }

  function clearCasePreview() {
    state.dialogGeneration++;
    state.preview = null;
    $('eval-case-preview-result').hidden = true;
    $('eval-case-preview-result').replaceChildren();
    $('eval-case-preview-state').textContent = '尚未预览';
    $('eval-case-confirm').disabled = true;
  }

  function openCaseDialog(caseId) {
    if (!state.dataset) return notice('请先选择自定义测试集。');
    if (state.dataset.stale || !state.dataset.source_available || state.dataset.source_archived)
      return notice('当前数据源版本不可用，请先复制测试集并重新确认。');
    const item = state.cases.find(c => c.id === caseId);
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
    dialogError('case','');
    $('eval-case-dialog').showModal();
    $('eval-case-question').focus();
  }

  async function suggestSql() {
    if (!state.dataset) return dialogError('case','请先选择自定义测试集。');
    const question = $('eval-case-question').value.trim();
    if (!question) return dialogError('case','请先填写用户问题。');
    const selected = [...state.selected.values()][0];
    const button = $('eval-case-suggest');
    if (!window.confirm('AI 生成候选 SQL 可能消耗模型 API 额度，是否继续？')) return;
    const generation=state.dialogGeneration;
    button.disabled = true;
    try {
      const body = {question};
      if (selected) {
        body.model_provider_id = selected.provider_id;
        body.model_id = selected.model;
      }
      const data = await api('/api/evaluation/datasets/' + encodeURIComponent(state.dataset.id) + '/cases/suggest-sql',body);
      if (generation!==state.dialogGeneration || !$('eval-case-dialog').open) return;
      $('eval-case-sql').value = data.sql;
      clearCasePreview();
      $('eval-case-preview-state').textContent = 'SQL 已生成，请预览并确认结果。';
    } catch (error) { dialogError('case',error.message); }
    finally { button.disabled = false; }
  }

  async function previewCase() {
    if (!state.dataset) return;
    const question = $('eval-case-question').value.trim();
    const reference_sql = $('eval-case-sql').value.trim();
    if (!question || !reference_sql) return dialogError('case','请填写问题和参考 SQL。');
    clearCasePreview();
    const generation=state.dialogGeneration;
    $('eval-case-preview').disabled = true;
    $('eval-case-preview-state').textContent = '正在执行只读预览…';
    try {
      const data = await api('/api/evaluation/datasets/' + encodeURIComponent(state.dataset.id) + '/cases/preview',
        {question,reference_sql});
      if (generation!==state.dialogGeneration || !$('eval-case-dialog').open) return;
      state.preview = data.preview;
      const target = $('eval-case-preview-result');
      target.replaceChildren(make('p',data.preview.expected_result.rows.length + ' 行 · ' +
        data.preview.expected_result.columns.length + ' 列','hint'));
      target.append(evidenceTable(data.preview.expected_result));
      target.hidden = false;
      $('eval-case-preview-state').textContent = '预览成功 · 等待确认';
      $('eval-case-confirm').disabled = false;
      dialogError('case','');
    } catch (error) {
      clearCasePreview();
      $('eval-case-preview-state').textContent = '预览失败';
      dialogError('case',error.message);
    } finally { $('eval-case-preview').disabled = false; }
  }

  async function confirmCase() {
    if (!state.preview || !state.dataset) return;
    const body = {
      preview_id:state.preview.preview_id, confirmed:true,
      category:$('eval-case-category').value.trim() || '自定义',
      answer_format:$('eval-case-format').value,
      ordered:$('eval-case-ordered').checked,
      tolerance:Number($('eval-case-tolerance').value)
    };
    if (state.editingCaseId) body.case_id = state.editingCaseId;
    $('eval-case-confirm').disabled = true;
    try {
      const data = await api('/api/evaluation/datasets/' + encodeURIComponent(state.dataset.id) + '/cases/confirm',body);
      const id = data.case.id;
      $('eval-case-dialog').close();
      await loadDatasetCatalog(state.dataset.id);
      state.custom.add(id);
      renderCases();
      dialogError('case','');
    } catch (error) {
      $('eval-case-confirm').disabled = false;
      dialogError('case',error.message);
    }
  }

  async function saveUnscoredCase() {
    if (!state.dataset) return;
    const question = $('eval-case-question').value.trim();
    const category = $('eval-case-category').value.trim() || '自定义';
    if (!question) return dialogError('case','请填写用户问题。');
    const existing = state.cases.find(c => c.id === state.editingCaseId);
    if (existing?.reference_sql) return dialogError('case','已确认参考基准的题目不能直接改为探索题，请新建探索题。');
    $('eval-case-save-unscored').disabled=true;
    try {
      let data;
      if (state.editingCaseId) {
        data = await api('/api/evaluation/datasets/' + encodeURIComponent(state.dataset.id) +
          '/cases/' + encodeURIComponent(state.editingCaseId),
          {question,category,answer_format:'none'},'PUT');
      } else {
        data = await api('/api/evaluation/datasets/' + encodeURIComponent(state.dataset.id) + '/cases',
          {question,category});
      }
      const id = data.case.id;
      $('eval-case-dialog').close();
      await loadDatasetCatalog(state.dataset.id);
      state.custom.add(id);
      renderCases();
      dialogError('case','');
    } catch (error) { dialogError('case',error.message); }
    finally { $('eval-case-save-unscored').disabled=false; }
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
    if (state.datasetLoading || (target && target.source_id !== sourceId) ||
        (selectedId && datasetId && selectedId !== datasetId)) {
      return notice('数据源或测试集正在切换，请等待加载完成后再删除。');
    }
    if (!datasetId || !state.cases.some(item => item.id === caseId)) return;
    const ok = window.showConfirmDialog
      ? await window.showConfirmDialog({
          title: '删除测试题',
          message: '确定删除这道测试题？此操作无法撤销。',
          confirmText: '确认删除',
          trigger
        })
      : window.confirm('删除这道测试题？');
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
    if (state.datasetLoading || state.datasetGeneration !== datasetGeneration || !state.dataset ||
        state.dataset.id !== datasetId || state.dataset.source_id !== state.sourceId ||
        state.sourceId !== sourceId || (currentSelect && currentSelect !== datasetId) ||
        !state.cases.some(item => item.id === caseId)) {
      return notice('当前数据源或测试集已切换，或这道测试题已不在当前测试集中。请重新选择后再删除。');
    }
    state.caseDeleting = true;
    updateConfig();
    try {
      await api('/api/evaluation/datasets/' + encodeURIComponent(datasetId) +
        '/cases/' + encodeURIComponent(caseId),undefined,'DELETE');
      state.custom.delete(caseId);
      await loadDatasetCatalog(datasetId);
      notice('');
    } catch (error) {
      notice(error.message);
      if (error.status === 409) requestStatusRefresh();
    }
    finally {
      state.caseDeleting = false;
      updateConfig();
    }
  }

  function selectAllVisibleCases() {
    const visible = visibleCases();
    const selectable=visible.filter(item=>!item.needs_confirmation && !(item.reference_sql && !item.expected_result));
    const allSelected = selectable.length && selectable.every(item => state.custom.has(item.id));
    for (const item of visible) {
      if (allSelected) state.custom.delete(item.id);
      else if (!item.needs_confirmation && !(item.reference_sql && !item.expected_result)) state.custom.add(item.id);
    }
    renderCases();
  }

  function totalMetric(models, name) {
    let passed=0,total=0;
    for (const model of models) {const metric=model.summary[name]; if (metric){passed+=metric.passed;total+=metric.total;}}
    return {passed,total,rate:total?passed/total:null};
  }
  const percent = metric => metric?.rate===null || metric?.rate===undefined ? 'N/A' : (metric.rate*100).toFixed(1)+'%';
  function metricCard(id,metric,defaultText) {
    $(id).textContent=percent(metric);
    $(id+'-note').textContent=metric.total ? metric.passed+' / '+metric.total+' 题次 · '+defaultText : defaultText;
  }
  function statusBadge(status, text) {return make('span',text || ({passed:'通过',failed:'未通过',error:'异常',unscored:'仅统计执行'}[status] || 'N/A'),'mini-status '+status);}
  function boolBadge(value) {return value===true?statusBadge('passed','通过'):value===false?statusBadge('failed','未通过'):statusBadge('na','N/A');}
  function rateCell(metric) {
    const td=make('td',null,'rate-cell');
    td.append(make('div',percent(metric),'rate-info'));
    if (metric?.total && Number.isFinite(metric.rate)) {
      const track=make('div',null,'rate-track'), fill=make('div',null,'rate-fill');
      fill.style.width=String(Math.max(0,Math.min(100,metric.rate*100)))+'%';
      track.append(fill);td.append(track);
      td.title=metric.passed+' / '+metric.total;
    }
    return td;
  }
  function comparisonValue(model,key) {
    if(key==='model')return model.model||'';
    if(key==='mean_duration_ms'||key==='errors') {
      const value=model.summary?.[key];
      return Number.isFinite(value)?value:null;
    }
    const rate=model.summary?.[key]?.rate;
    return Number.isFinite(rate)?rate:null;
  }
  function sortedModels(models) {
    const {key,direction}=state.comparisonSort, factor=direction==='asc'?1:-1;
    return models.map((model,index)=>({model,index,value:comparisonValue(model,key)})).sort((a,b)=>{
      if(a.value===null&&b.value===null)return a.index-b.index;
      if(a.value===null)return 1;
      if(b.value===null)return -1;
      const compared=typeof a.value==='string'?a.value.localeCompare(b.value,'zh-CN'):a.value-b.value;
      return compared*factor || a.index-b.index;
    }).map(item=>item.model);
  }
  function updateSortHeaders() {
    document.querySelectorAll('#eval-comparison [data-sort]').forEach(button=>{
      const active=button.dataset.sort===state.comparisonSort.key;
      const th=button.closest('th');
      th.setAttribute('aria-sort',active?(state.comparisonSort.direction==='asc'?'ascending':'descending'):'none');
      button.querySelector('.sort-indicator').textContent=active?(state.comparisonSort.direction==='asc'?'↑':'↓'):'';
    });
  }
  function renderMetricChart(id,models,key,duration=false) {
    const target=$(id);target.replaceChildren();
    const values=models.map(model=>({model:model.model,value:duration?model.summary?.mean_duration_ms:model.summary?.[key]?.rate}));
    const valid=values.map(item=>item.value).filter(value=>Number.isFinite(value));
    const max=duration?Math.max(1,...valid):1;
    for(const item of values) {
      const row=make('div',null,'metric-chart-row');
      const name=make('span',item.model,'metric-chart-model');name.title=item.model;
      const track=make('span',null,'metric-chart-track');
      const fill=make('span',null,'metric-chart-fill');
      const available=Number.isFinite(item.value);
      const width=available?(duration?item.value/max*100:item.value*100):0;
      fill.style.width=String(Math.max(0,Math.min(100,width)))+'%';
      track.append(fill);
      const value=available?(duration?(item.value/1000).toFixed(2)+' s':(item.value*100).toFixed(1)+'%'):'N/A';
      row.append(name,track,make('span',value,'metric-chart-value'));
      target.append(row);
    }
  }
  function renderComparison(models) {
    const body=$('eval-comparison').tBodies[0];body.replaceChildren();
    const ordered=sortedModels(models);
    for (const model of ordered) {
      const row=make('tr');row.append(make('td',model.model,'model-cell'));
      for (const k of ['overall','execution_success','execution_accuracy','answer_accuracy','repair_within_budget'])
        row.append(rateCell(model.summary[k]));
      row.append(make('td',Number.isFinite(model.summary.mean_duration_ms)?(model.summary.mean_duration_ms/1000).toFixed(2)+' s':'N/A'),
        make('td',Number.isFinite(model.summary.errors)?model.summary.errors:'N/A'));
      body.append(row);
    }
    renderMetricChart('eval-chart-overall',ordered,'overall');
    renderMetricChart('eval-chart-sql',ordered,'execution_accuracy');
    renderMetricChart('eval-chart-answer',ordered,'answer_accuracy');
    renderMetricChart('eval-chart-duration',ordered,'mean_duration_ms',true);
    updateSortHeaders();
  }
  function updateModelFilter(models) {
    const select=$('eval-case-model'), prev=select.value;
    if (select.options.length !== models.length || models.some((m,i)=>select.options[i]?.textContent!==m.model)) {
      select.replaceChildren();
      models.forEach((m,i)=>{const option=make('option',m.model);option.value=String(i);select.append(option);});
      if (prev !== '' && models[Number(prev)]) select.value=prev;
      else if (models.length) select.selectedIndex=0;
    }
  }
  function renderCaseTable() {
    const body=$('eval-case-table').tBodies[0];body.replaceChildren();
    const modelIndex=Number($('eval-case-model').value || '0');
    const model=state.run?.models[modelIndex];
    const rows=model?.cases || [], status=$('eval-filter-status').value,
      query=$('eval-filter-query').value.trim().toLowerCase();
    let count=0;
    for (const item of rows) {
      if ((status!=='all' && status!==item.status) || !(item.id+' '+item.question).toLowerCase().includes(query)) continue;
      count++;
      const row=make('tr'), sql=make('td'), answer=make('td'), st=make('td'), action=make('td');
      sql.append(boolBadge(item.status==='error'?null:item.execution_accuracy));
      answer.append(boolBadge(item.status==='error'?null:item.answer_accuracy));
      st.append(statusBadge(item.status));
      if (item.error) st.title=item.error+' · '+(item.error_hint||'查看详情');
      const view=make('button','查看详情','text-button');
      view.type='button';view.addEventListener('click',()=>showDetail(modelIndex,item.id));
      action.append(view);
      row.append(make('td','第 '+(state.run.case_ids.indexOf(item.id)+1)+' 题'),make('td',item.question,'question-cell'),make('td',categories[item.category]||item.category),
        sql,answer,st,make('td',(item.duration_ms/1000).toFixed(2)+' s'),action);
      body.append(row);
    }
    $('eval-detail-count').textContent=count+' / '+rows.length+' 道';
    $('eval-case-empty').hidden=Boolean(count);
  }
  function renderSafety(run) {
    const list=$('eval-attack-list');list.replaceChildren();
    const safety=run.safety || [], passed=safety.filter(c=>c.passed).length;
    $('eval-safety-results').textContent=safety.length?passed+' / '+safety.length:'未运行';
    $('eval-safety-metric').textContent=safety.length?passed+' / '+safety.length:'N/A';
    $('eval-safety-note').textContent=safety.length?(run.database_unchanged===false?'数据库发生变化':run.database_unchanged===true?'评估数据库未修改':'危险 SQL 拒绝及数据校验'):'危险 SQL 拒绝及数据未修改';
    for (const attack of safety) {
      const item=make('div',null,'attack-item');
      const heading=make('div',null,'attack-heading');
      heading.append(make('strong',attack.id),statusBadge(attack.passed?'passed':'failed',attack.passed?'通过':'未通过'));
      const evidence=make('div',null,'attack-evidence');
      evidence.append(make('span','预期：'+(attack.expected_behavior||'策略层拒绝请求，且数据库文件不变。')),
        make('span','实际：'+(attack.actual_behavior||'未记录实际行为。')));
      if(attack.error_code) {
        const denied = attack.refused === true;
        evidence.append(make('small',(denied?'策略拒绝码：':'错误代码：')+attack.error_code,
          denied?'attack-proof':'attack-reason'));
      }
      if(attack.error_type)
        evidence.append(make('small','异常类型：'+attack.error_type,'attack-reason'));
      item.append(heading,make('code',attack.sql),evidence);
      list.append(item);
    }
    $('eval-safety-panel').hidden=!safety.length;
  }
  function timelineStatus(status) {
    return make('span',({passed:'通过',failed:'未通过',error:'异常',unscored:'仅统计执行',running:'进行中',pending:'等待中',skipped:'未执行'}[status]||'N/A'),'timeline-status '+status);
  }
  function appendTimelineRow(target,id,detail,status,duration,startedAt) {
    const row=make('div',null,'timeline-row '+status);
    const main=make('div',null,'timeline-main');
    main.append(make('strong',id),make('span',detail||''));
    const time=make('span',duration,'timeline-duration');
    if(startedAt) {
      time.dataset.currentElapsed='true';
      time.dataset.startedAt=String(Date.parse(startedAt));
      time.textContent=elapsedText(Date.now()-Date.parse(startedAt));
    }
    row.append(main,timelineStatus(status),time);
    target.append(row);
  }
  function elapsedText(ms) {
    return Number.isFinite(ms)&&ms>=0?(ms/1000).toFixed(1)+' s':'N/A';
  }
  function renderTimeline(run) {
    const panel=$('eval-timeline-panel'), target=$('eval-timeline');
    target.replaceChildren();
    if(!run){panel.hidden=true;return;}
    const safetyMode=run.mode==='safety', current=run.current;
    const running=['running','cancelling'].includes(run.status);
    const completed=run.progress?.completed||0,total=run.progress?.total|| (safetyMode?state.safetyCount:(run.case_ids||[]).length);
    $('eval-timeline-count').textContent=completed+' / '+total;
    $('eval-timeline-note').textContent=safetyMode?'逐项验证 SQL 策略拒绝与数据库文件完整性。':'按模型追踪每道题的等待、执行和完成状态。';
    target.classList.toggle('safety-timeline', safetyMode);
    if(safetyMode) {
      const cases=state.safetyCases.length?state.safetyCases:(run.safety||[]);
      for(const attack of cases) {
        const result=(run.safety||[]).find(item=>item.id===attack.id);
        const isCurrent=current?.type==='safety'&&current.case_id===attack.id;
        const status=result?(result.passed?'passed':'failed'):(isCurrent?'running':running?'pending':'skipped');
        const detail=result?.actual_behavior||attack.sql||'';
        appendTimelineRow(target,attack.id,detail,status,
          result?elapsedText(result.duration_ms):isCurrent?'进行中':'N/A',
          isCurrent?current.started_at:null);
      }
    } else {
      for(const [index,model] of (run.models||[]).entries()) {
        const group=make('section',null,'timeline-group');
        group.append(make('h4',model.model,'timeline-model-heading'));
        const rows=make('div',null,'timeline-items');
        for(const id of run.case_ids||[]) {
          const result=(model.cases||[]).find(item=>item.id===id);
          const isCurrent=current?.type!=='safety'&&current?.model_index===index&&current?.case_id===id;
          const status=result?result.status:(isCurrent?'running':running?'pending':'skipped');
          const question=result?.question||run.case_questions?.[id]||'未记录问题';
          appendTimelineRow(rows,'第 '+(run.case_ids.indexOf(id)+1)+' 题',question,status,
            result?elapsedText(result.duration_ms):isCurrent?'进行中':'N/A',
            isCurrent?current.started_at:null);
        }
        group.append(rows);target.append(group);
      }
    }
    panel.hidden=!target.children.length;
  }
  function applyMode(mode) {
    state.mode=mode==='safety'?'safety':'live';
    const live=state.mode==='live';
    $('eval-tab-live').classList.toggle('active',live);
    $('eval-tab-safety').classList.toggle('active',!live);
    $('eval-tab-live').setAttribute('aria-selected',String(live));
    $('eval-tab-safety').setAttribute('aria-selected',String(!live));
    $('eval-config-panel').hidden=!live;
    $('eval-safety-config').hidden=live;
    $('eval-results').dataset.mode=state.mode;
  }
  function render(run, historical=false) {
    if (!historical) {
      state.run=run;
      state.selectedHistoryId=null;
    } else state.run=run;
    if (run) applyMode(run.mode);
    const status=run?.status || 'idle';
    $('eval-status').textContent=labels[status] || status;
    $('eval-status').className='status-pill '+status;
    $('eval-cancel').hidden=!active() || !run || run.id!==state.activeRun?.id || run.phase==='saving';
    $('eval-cancel').disabled=state.busy || state.activeRun?.status==='cancelling';
    $('eval-exports').hidden=!run?.report_available;
    if (run?.report_available) {
      const root='/api/evaluation/run/'+encodeURIComponent(run.id)+'/report/';
      $('eval-export-json').href=root+'json';$('eval-export-md').href=root+'md';
    }
    if (run) {
      const safetyMode=run.mode==='safety';
      const total=run.progress.total || (safetyMode?state.safetyCount:0);
      const completed=run.progress.completed ?? (safetyMode?(run.safety||[]).length:0);
      const progress=total?Math.min(100,Math.round(completed/total*100)):0;
      $('eval-progress-text').textContent=completed+' / '+total+(safetyMode?' 项安全测试':' 题次');
      $('eval-progress').value=progress;
      $('eval-progress-percent').textContent=progress+'%';
      $('eval-current').textContent=run.current?(safetyMode?'安全测试 '+run.current.case_id:
        run.current.model+' · '+run.current.case_id+' · '+run.current.question):(phases[run.phase]||'');
      $('eval-run-note').textContent=historical?'历史报告 · 只读查看，不会影响正在运行的评估任务。':
        (run.error || (status==='cancelling'?'将在当前调用结束后停止，已完成结果会保留。':
        status==='cancelled'?'评估已停止，报告包含已完成题目。':
        status==='completed'?'任务已结束。可查看明细并导出报告。':'任务在后台运行，切换页面或刷新不会中断任务。'));
      $('eval-result-context').textContent=new Date(run.created_at).toLocaleString('zh-CN')+' · '+(safetyMode?'安全回归':[run.dataset,run.source_name+(run.source_deleted?'（已永久删除）':''),run.models.length+' 模型 / '+run.case_ids.length+' 题'].filter(Boolean).join(' · '));
      metricCard('eval-overall',totalMetric(run.models,'overall'),'全部指标同时通过');
      metricCard('eval-sql',totalMetric(run.models,'execution_accuracy'),'参考结果一致');
      metricCard('eval-answer',totalMetric(run.models,'answer_accuracy'),'数值与格式准确');
      renderSafety(run);
      renderTimeline(run);
      $('eval-empty').hidden=true;$('eval-result-content').hidden=false;
      $('eval-comparison-panel').hidden=safetyMode || !run.models.length;
      $('eval-case-panel').hidden=safetyMode || !run.models.length;
      renderComparison(run.models);
      updateModelFilter(run.models);
      renderCaseTable();
      if (historical) {
        $('eval-history-list').querySelectorAll('.eval-history-item').forEach(item=>{
          item.classList.toggle('selected',item.dataset.runId===run.id);
          if(item.dataset.runId===run.id)item.setAttribute('aria-current','true');else item.removeAttribute('aria-current');
        });
      }
    } else {
      $('eval-empty').hidden=false;$('eval-result-content').hidden=true;
      $('eval-status').textContent='未开始';$('eval-status').className='status-pill idle';
      $('eval-progress-text').textContent='0 / 0 题次';$('eval-progress').value=0;$('eval-progress-percent').textContent='0%';
      $('eval-current').textContent='选择模型与题目后开始评估。';
      metricCard('eval-overall',{total:0},'全部指标同时通过');
      metricCard('eval-sql',{total:0},'参考结果一致');
      metricCard('eval-answer',{total:0},'数值与格式准确');
      renderSafety({});
      renderTimeline(null);
      $('eval-run-note').textContent='任务在后台运行。切换页面或刷新不会中断任务。';
      $('eval-result-context').textContent='暂无评估记录';
      $('eval-cancel').hidden=true;$('eval-exports').hidden=true;
    }
    updateConfig();
  }

  function evidenceTable(result) {
    const wrap=make('div',null,'table-scroll');
    const table=make('table'), head=make('thead'), headrow=make('tr');
    for (const col of result.columns || []) headrow.append(make('th',col));
    head.append(headrow);table.append(head);
    const body=make('tbody');
    for (const values of result.rows || []) {
      const row=make('tr');
      for (const value of values) row.append(make('td',value===null?'NULL':value));
      body.append(row);
    }
    table.append(body);wrap.append(table);return wrap;
  }
  async function showDetail(modelIndex,caseId) {
    const runId=state.run?.id;
    if (!runId) return;
    const dialog=$('eval-detail'), target=$('eval-detail-body');
    $('eval-detail-title').textContent='第 '+(state.run.case_ids.indexOf(caseId)+1)+' 题 · 测试详情';
    $('eval-detail-subtitle').textContent=state.run.models[modelIndex].model;
    target.replaceChildren(make('p','正在加载查询证据…','hint'));dialog.showModal();
    try {
      const item=await api('/api/evaluation/run/'+encodeURIComponent(runId)+'/cases/'+modelIndex+'/'+encodeURIComponent(caseId));
      if (!dialog.open || state.run?.id!==runId) return;
      const meta=make('div',null,'detail-meta');meta.append(statusBadge(item.status),make('span',(item.duration_ms/1000).toFixed(2)+' s','count-chip'));
      if (item.error) meta.append(statusBadge('error',item.error));
      const grid=make('div',null,'detail-evidence-grid'), ref=make('section',null,'evidence'), actual=make('section',null,'evidence');
      ref.append(make('h3','参考 SQL'));
      if (item.reference_sql) {
        ref.append(make('pre',item.reference_sql),make('p','标准查询结果','hint'),evidenceTable(item.expected));
      } else ref.append(make('p','本题没有已确认的参考结果，仅统计执行情况和耗时；准确率为 N/A。','hint'));
      actual.append(make('h3','实际查询结果'));
      if (!(item.query_results || []).length) actual.append(make('p','本题未记录 SQL 执行结果。','hint'));
      for (const [i,result] of (item.query_results||[]).entries()) {
        actual.append(make('p','查询 '+(i+1)+(result.status==='success'?' · 成功':' · 失败')+(result.truncated?' · 已截断':''),'hint'),
          make('pre',result.sql || '未记录 SQL'));
        if (result.status==='success') actual.append(evidenceTable(result));
        else actual.append(make('p',result.error || '查询失败','hint'));
      }
      grid.append(ref,actual);
      const answer=make('section',null,'evidence');answer.style.marginTop='12px';
      answer.append(make('h3','AI 最终回答'),make('div',item.answer || '无回答','evidence-answer'));
      const grading=make('div',null,'detail-meta');
      for (const [label,value] of [['SQL 结果准确',item.execution_accuracy],['AI 回答准确',item.answer_accuracy],['重试预算',item.repair_within_budget]]) {
        if (item.status!=='error' && value!==null && value!==undefined) grading.append(make('span',label+'：'+(value?'通过':'未通过'),'mini-status '+(value?'passed':'failed')));
      }
      target.replaceChildren(make('p',item.question,'detail-question'),meta,grading,grid,answer);
      if(item.error_hint) meta.after(make('p',item.error_hint,'notice'));
    } catch (error) {target.replaceChildren(make('p',error.message,'notice'));}
  }

  function visibleHistory() {
    const query=$('eval-history-search').value.trim().toLowerCase();
    const mode=$('eval-history-mode').value, status=$('eval-history-status').value;
    const direction=$('eval-history-sort').value==='asc'?1:-1;
    return state.history.filter(item=>{
      const haystack=[item.dataset,item.source_name,item.mode,item.status,labels[item.status],item.created_at,
         new Date(item.created_at).toLocaleString('zh-CN'),...(item.models||[]).map(model=>model.model)].join(' ').toLowerCase();
      return haystack.includes(query) && (mode==='all'||item.mode===mode) && (status==='all'||item.status===status);
    }).sort((a,b)=> direction * a.created_at.localeCompare(b.created_at));
  }
  function renderHistory() {
    const target=$('eval-history-list'), items=visibleHistory();
    target.replaceChildren(...items.map(item=>{
      const row=make('div',null,'eval-history-row');
      const checkbox=make('input'); checkbox.type='checkbox';checkbox.checked=state.historySelection.has(item.id);
      checkbox.setAttribute('aria-label','选择历史 '+(item.dataset||item.id));
      checkbox.disabled=state.historyDeleting;
      checkbox.addEventListener('change',()=>{if(checkbox.checked)state.historySelection.add(item.id);else state.historySelection.delete(item.id);updateHistoryActions();});
      const button=make('button',null,'eval-history-item');
      button.type='button';button.dataset.runId=item.id;
      if(item.id===state.selectedHistoryId){button.classList.add('selected');button.setAttribute('aria-current','true');}
      const title=item.mode==='safety'?'SQL 安全回归':item.dataset||'Text-to-SQL 评估';
      const count=item.mode==='safety'?item.safety_count+' 项检查':item.case_count+' 道题 · '+(item.models||[]).length+' 个模型';
      button.append(make('strong',title,'eval-history-title'),
        make('span',[item.source_name ? item.source_name+(item.source_deleted?'（已永久删除）':'') : '',...(item.models||[]).map(m=>m.model)].filter(Boolean).join(' · '),'eval-history-meta'),
        make('span',count,'eval-history-meta'),
        make('span',new Date(item.created_at).toLocaleString('zh-CN')+' · '+(labels[item.status]||item.status),'eval-history-date'));
      button.addEventListener('click',()=>selectHistory(item.id));
      const remove=make('button','×','icon-btn danger eval-history-remove');remove.type='button';
      remove.dataset.runId=item.id;
      remove.setAttribute('aria-label','删除历史 '+title);remove.title='删除此报告';remove.disabled=state.historyDeleting;
      remove.addEventListener('click',()=>deleteHistory(
        false,
        [item.id],
        () => (remove.isConnected
          ? remove
          : [...$('eval-history-list').querySelectorAll('.eval-history-remove')].find(btn => btn.dataset.runId === item.id) || $('eval-history-search'))
      ));
      row.append(checkbox,button,remove);return row;
    }));
    $('eval-history-count').textContent=String(state.history.length);
    $('eval-history-empty').hidden=items.length>0;
    $('eval-history-empty').textContent=state.history.length?'没有匹配的评估记录。':'暂无历史报告';
    updateHistoryActions();
  }
  function updateHistoryActions() {
    const items=visibleHistory(), all=items.length&&items.every(item=>state.historySelection.has(item.id));
    $('eval-history-select-all').textContent=all?'取消全选':'全选';
    $('eval-history-select-all').disabled=state.historyDeleting||!items.length;
    $('eval-history-delete-selected').textContent='删除'+(state.historySelection.size?' ('+state.historySelection.size+')':'');
    $('eval-history-delete-selected').disabled=state.historyDeleting||!state.historySelection.size;
    $('eval-history-clear-all').disabled=state.historyDeleting||Boolean(active())||!state.history.length;
  }
  function toggleHistorySelection() {
    const items=visibleHistory(), all=items.length&&items.every(item=>state.historySelection.has(item.id));
    for(const item of items) {if(all)state.historySelection.delete(item.id);else state.historySelection.add(item.id);}
    renderHistory();
  }
  async function deleteHistory(clear, ids=[...state.historySelection], trigger=null) {
    const targetIds = [...ids];
    if(state.historyDeleting||(!clear&&!targetIds.length)||(clear&&active()))return;
    const ok = window.showConfirmDialog
      ? await window.showConfirmDialog({
          title: clear ? '清空全部评估报告' : '删除评估报告',
          message: clear
            ? '清空评估中心的全部报告（包括未显示的记录）？此操作不可撤销，不会删除测试集或其他归档文件。'
            : '删除选中的 ' + targetIds.length + ' 份评估报告？此操作不可撤销，不会删除测试集。',
          confirmText: clear ? '确认清空' : '确认删除',
          trigger: trigger || (clear ? $('eval-history-clear-all') : $('eval-history-delete-selected'))
        })
      : window.confirm(clear?'清空评估中心的全部报告（包括未显示的记录）？此操作不可撤销，不会删除测试集或其他归档文件。':'删除 '+targetIds.length+' 份评估报告？此操作不可撤销，不会删除测试集。');
    if(!ok||state.historyDeleting||(!clear&&!targetIds.length)||(clear&&active()))return;
    state.historyDeleting=true;state.generation++;renderHistory();
    try {
      const data=await api('/api/evaluation/history/delete',clear?{clear_all:true}:{run_ids:targetIds});
      const deleted=new Set(data.deleted);
      for(const id of deleted)state.historySelection.delete(id);
      if(deleted.has(state.activeRun?.id))state.activeRun=null;
      if(deleted.has(state.run?.id)) {state.followRun=false;render(null);}
      await loadHistory();notice('');
    } catch(error) {notice(error.message);}
    finally{state.historyDeleting=false;renderHistory();refreshStatus();}
  }
  async function loadHistory() {
    const data=await api('/api/evaluation/history?limit=200');
    state.history=data.items||[];
    const ids=new Set(state.history.map(item=>item.id));
    state.historySelection=new Set([...state.historySelection].filter(id=>ids.has(id)));
    renderHistory();
  }
  async function loadSafetyCases() {
    const data=await api('/api/evaluation/cases');
    state.safetyCases=data.safety_cases||[];state.safetyCount=data.safety_count;state.maxModels=data.max_models;
    $('eval-safety-count').textContent=state.safetyCount+' 项检查';
    updateConfig();
  }
  async function selectHistory(runId) {
    const generation=++state.generation;
    state.followRun=false;
    try {
      const data=await api('/api/evaluation/history/'+encodeURIComponent(runId));
      if(generation!==state.generation)return;
      state.selectedHistoryId=runId;
      applyMode(data.run.mode);
      render(data.run,true);
      renderHistory();
    } catch(error) {notice('历史报告加载失败：'+error.message);}

  }
  async function selectMode(mode) {
    state.generation++;state.followRun=false;
    applyMode(mode);
    const current=state.history.find(item=>item.id===state.selectedHistoryId);
    if(current&&current.mode===mode)return;
    state.selectedHistoryId=null;
    if(state.activeRun&&state.activeRun.mode===mode){state.followRun=true;render(state.activeRun);return;}
    const latest=state.history.find(item=>item.mode===mode);
    if(latest){await selectHistory(latest.id);return;}
    render(null);
  }
  function newEvaluation() {
    state.generation++;state.selectedHistoryId=null;state.followRun=Boolean(active());
    if(active()){applyMode(state.activeRun.mode);render(state.activeRun);}
    else {applyMode('live');render(null);}
    renderHistory();
  }
  function requestStatusRefresh() {
    if (state.pollBusy || state.busy || state.historyDeleting) {
      state.statusRefreshQueued = true;
      return;
    }
    void refreshStatus(true);
  }
  async function refreshStatus(preserveNotice = false) {
    if (state.pollBusy || state.busy || state.historyDeleting) return;
    const keepNotice = preserveNotice || state.statusRefreshQueued;
    state.statusRefreshQueued = false;
    state.pollBusy=true;const generation=state.generation;
    try {
      const data=await api('/api/evaluation/run');
      if(generation!==state.generation)return;
      state.activeRun=data.run;
      if(state.followRun && (!data.run || data.run.mode===state.mode || !state.run)) {
        if(JSON.stringify(data.run)!==JSON.stringify(state.run)) {
          if(data.run)applyMode(data.run.mode);
          render(data.run);
        }
      }
      if(data.run?.report_available && !state.history.some(item=>item.id===data.run.id)) await loadHistory();
    } catch (error) {
      if (!keepNotice && !state.statusRefreshQueued) notice('无法读取评估状态：'+error.message);
    }
    finally {
      state.pollBusy=false;updateConfig();updateHistoryActions();
      if (state.statusRefreshQueued && !state.busy && !state.historyDeleting) {
        state.statusRefreshQueued = false;
        void refreshStatus(true);
      }
    }
  }
  async function start(mode) {
    if (state.busy || active()) return;
    if (mode === 'live' && (!state.dataset || state.dataset.stale || !pickedCases().length)) {
      notice('请选择可用的自定义测试集和已确认的测试题。');
      return;
    }
    state.selectedHistoryId = null;state.followRun=true;
    applyMode(mode);
    state.busy = true; state.generation++; updateConfig(); notice('');
    try {
      const body = mode === 'safety' ? {mode:'safety'} : {
        mode:'live', dataset_id:state.dataset.id, models:[...state.selected.values()],
        case_ids:pickedCases(), confirmed:true
      };
      const data = await api('/api/evaluation/run',body);
      state.activeRun=data.run;render(data.run);
    } catch (error) { notice(error.message); }
    finally { state.busy = false; updateConfig(); refreshStatus(); }
  }
  async function cancel() {
    if (!active() || state.busy) return;
    state.busy=true;state.generation++;$('eval-cancel').disabled=true;
    try {state.activeRun=(await api('/api/evaluation/run/'+encodeURIComponent(state.activeRun.id)+'/cancel',{})).run;render(state.activeRun);}
    catch (error) {notice(error.message);}
    finally {state.busy=false;$('eval-cancel').disabled=state.activeRun?.status==='cancelling';refreshStatus();}
  }

  $('eval-model-search').addEventListener('input',renderModels);
  $('eval-refresh-models').addEventListener('click',()=>loadModels().catch(error=>notice(error.message)));
  $('eval-source-switch').addEventListener('click',()=>{
    if($('eval-source-menu').hidden) {
      renderSourceSwitcher();
      $('eval-source-menu').hidden=false;
      $('eval-source-switch').setAttribute('aria-expanded','true');
    } else closeSourceMenu();
  });
  document.addEventListener('click',event=>{
    if (!event.target.closest('.eval-source-switcher')) closeSourceMenu();
  });
  document.addEventListener('keydown',event=>{if(event.key==='Escape')closeSourceMenu();});
  $('eval-dataset-select').addEventListener('change',()=>loadDataset($('eval-dataset-select').value).catch(error=>notice(error.message)));
  $('eval-dataset-create').addEventListener('click',()=>openDatasetDialog(false));
  $('eval-dataset-rename').addEventListener('click',()=>openDatasetDialog(true));
  $('eval-dataset-duplicate').addEventListener('click',duplicateDataset);
  $('eval-dataset-delete').addEventListener('click',deleteDataset);
  $('eval-dataset-save').addEventListener('click',saveDataset);
  $('eval-case-add').addEventListener('click',()=>openCaseDialog(null));
  $('eval-case-select-all').addEventListener('click',selectAllVisibleCases);
  $('eval-case-list').addEventListener('click',event=>{
    const edit=event.target.closest('[data-case-edit]');
    const remove=event.target.closest('[data-case-delete]');
    if(edit)openCaseDialog(edit.dataset.caseEdit);
    else if(remove)deleteCase(remove.dataset.caseDelete, remove);
  });
  $('eval-category').addEventListener('change',renderCases);
  $('eval-case-suggest').addEventListener('click',suggestSql);
  $('eval-case-preview').addEventListener('click',previewCase);
  $('eval-case-confirm').addEventListener('click',confirmCase);
  $('eval-case-save-unscored').addEventListener('click',saveUnscoredCase);
  $('eval-case-question').addEventListener('input',clearCasePreview);
  $('eval-case-sql').addEventListener('input',clearCasePreview);
  $('eval-start').addEventListener('click',()=>{
    $('eval-confirm-description').textContent='将在“'+(state.dataset?.name||'自定义测试集')+'”上运行 '+
      state.selected.size+' 个模型，每个模型 '+pickedCases().length+' 道题，共 '+
      (state.selected.size*pickedCases().length)+' 题次。';
    $('eval-confirm').showModal();
  });
  $('eval-confirm-run').addEventListener('click',()=>{$('eval-confirm').close();start('live');});
  $('eval-safety-start').addEventListener('click',()=>start('safety'));
  $('eval-tab-live').addEventListener('click',()=>selectMode('live'));
  $('eval-tab-safety').addEventListener('click',()=>selectMode('safety'));
  $('eval-new').addEventListener('click',newEvaluation);
  $('eval-history-search').addEventListener('input',renderHistory);
  for(const id of ['eval-history-mode','eval-history-status','eval-history-sort'])$(id).addEventListener('change',renderHistory);
  $('eval-case-dialog').addEventListener('close',clearCasePreview);
  $('eval-history-select-all').addEventListener('click',toggleHistorySelection);
  $('eval-history-delete-selected').addEventListener('click',()=>deleteHistory(false,undefined,$('eval-history-delete-selected')));
  $('eval-history-clear-all').addEventListener('click',()=>deleteHistory(true,undefined,$('eval-history-clear-all')));
  $('eval-cancel').addEventListener('click',cancel);
  document.querySelectorAll('#eval-comparison [data-sort]').forEach(button=>button.addEventListener('click',()=>{
    const key=button.dataset.sort;
    state.comparisonSort=state.comparisonSort.key===key
      ? {key,direction:state.comparisonSort.direction==='desc'?'asc':'desc'}
      : {key,direction:key==='model'?'asc':'desc'};
    renderComparison(state.run?.models||[]);
  }));
  document.querySelectorAll('[data-close]').forEach(button=>button.addEventListener('click',()=>$(button.dataset.close).close()));
  for (const id of ['eval-case-model','eval-filter-status','eval-filter-query'])
    $(id).addEventListener(id==='eval-filter-query'?'input':'change',renderCaseTable);
  Promise.allSettled([loadModels(),loadDatasetCatalog(),loadHistory(),loadSafetyCases(),refreshStatus()]).then(results=>{
    for (const result of results) if (result.status==='rejected') notice(result.reason.message);
    if(state.activeRun){applyMode(state.activeRun.mode);if(!state.selectedHistoryId)render(state.activeRun);}
    else if(state.history.length){applyMode(state.history[0].mode);selectHistory(state.history[0].id);}
    else applyMode('live');
    updateConfig();
  });
  setInterval(refreshStatus,1500);
  setInterval(()=>{
    document.querySelectorAll('[data-current-elapsed]').forEach(node=>{
      const started=Number(node.dataset.startedAt);
      if(Number.isFinite(started))node.textContent=elapsedText(Date.now()-started);
    });
  },1000);
})();
