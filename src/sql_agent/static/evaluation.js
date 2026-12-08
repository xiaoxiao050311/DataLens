(() => {
  'use strict';
  const $ = id => document.getElementById(id);
  const make = (tag, text, cls) => {
    const el = document.createElement(tag);
    if (text !== undefined && text !== null) el.textContent = String(text);
    if (cls) el.className = cls;
    return el;
  };
  const state = { catalog: null, selected: new Map(), cases: [], safetyCases: [], custom: new Set(['Q01','Q10']),
    scope: 'quick', run: null, activeRun: null, history: [], selectedHistoryId: null, mode: 'live', busy: false, historyBusy: false, pollBusy: false, generation: 0, safetyCount: 20, maxModels: 4,
    comparisonSort: {key:'overall',direction:'desc'} };
  const categories = {aggregate:'聚合统计',time:'时间趋势',city:'城市分析',category:'品类分析',
    product:'商品分析',join:'跨表查询',advanced:'进阶查询',refusal:'拒答测试'};
  const labels = {idle:'未开始',running:'运行中',cancelling:'停止中',completed:'已完成',failed:'失败',cancelled:'已停止'};
  const phases = {preparing:'正在创建独立评估数据库并验证参考 SQL…',safety:'正在运行 SQL 安全回归…',
    evaluating:'正在评估模型…',cleanup:'正在释放并清理临时数据库…',saving:'正在保存本地报告…',finished:'任务已结束。'};
  const active = () => state.activeRun && ['running','cancelling'].includes(state.activeRun.status);
  const key = (provider, model) => JSON.stringify([provider,model]);
  const pickedCases = () => state.cases.filter(c => state.scope === 'full' ||
    (state.scope === 'quick' ? ['Q01','Q10'].includes(c.id) : state.custom.has(c.id))).map(c => c.id);

  async function api(path, body) {
    const response = await fetch(path, body === undefined ? {cache:'no-store'} : {
      method:'POST', headers:{'Content-Type':'application/json'}, body:JSON.stringify(body), cache:'no-store'
    });
    let data;
    try { data = await response.json(); } catch (_) { throw new Error('服务暂不可用，请检查本地工作台。'); }
    if (!response.ok) throw new Error(typeof data.detail === 'string' ? data.detail : '请求失败，请检查输入。');
    return data;
  }
  function notice(message) {
    $('eval-notice').textContent = message || '';
    $('eval-notice').hidden = !message;
  }

  function updateConfig() {
    const chosen = pickedCases();
    $('eval-model-count').textContent = state.selected.size + ' / ' + state.maxModels;
    $('eval-case-count').textContent = chosen.length + ' 题';
    $('eval-estimate').textContent = '预计 ' + (state.selected.size * chosen.length) + ' 题次（' +
      state.selected.size + ' 模型 × ' + chosen.length + ' 题）';
    const locked = Boolean(active() || state.busy);
    $('eval-start').disabled = locked || !state.selected.size || !chosen.length;
    $('eval-safety-start').disabled = locked;
    $('eval-refresh-models').disabled = locked;
    document.querySelectorAll('input[name=eval-scope], #eval-case-list input, #eval-select-visible, #eval-clear-cases')
      .forEach(el => {el.disabled=locked;});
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
      '没有匹配的模型。' : '暂无可用模型，请先在聊天工作台中配置供应商。','muted'));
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
    const category=$('eval-category').value;
    return state.cases.filter(c => category==='all' || c.category===category);
  }
  function renderCases() {
    const list=$('eval-case-list');list.replaceChildren();
    for (const item of visibleCases()) {
      const label=make('label',null,'case-option'), checkbox=make('input');
      checkbox.type='checkbox';checkbox.checked=state.custom.has(item.id);
      checkbox.addEventListener('change',()=> {
        if (checkbox.checked) state.custom.add(item.id);else state.custom.delete(item.id);
        updateConfig();
      });
      label.append(checkbox,make('strong',item.id),make('span',item.question));list.append(label);
    }
    updateConfig();
  }

  async function loadCases() {
    const data=await api('/api/evaluation/cases');
    state.cases=data.cases;state.safetyCases=data.safety_cases||[];state.safetyCount=data.safety_count;state.maxModels=data.max_models;
    const select=$('eval-category');
    for (const cat of new Set(data.cases.map(c=>c.category))) {
      const option=make('option',categories[cat] || cat);option.value=cat;select.append(option);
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
  function statusBadge(status, text) {return make('span',text || ({passed:'通过',failed:'未通过',error:'异常'}[status] || 'N/A'),'mini-status '+status);}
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
      for (const k of ['overall','execution_success','execution_accuracy','answer_accuracy','refusal_accuracy','repair_within_budget'])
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
      answer.append(boolBadge(item.status==='error'?null:item.refusal_accuracy??item.answer_accuracy));
      st.append(statusBadge(item.status));
      if (item.error) st.title=item.error+' · '+(item.error_hint||'查看详情');
      const view=make('button','查看详情','text-button');
      view.type='button';view.addEventListener('click',()=>showDetail(modelIndex,item.id));
      action.append(view);
      row.append(make('td',item.id),make('td',item.question,'question-cell'),make('td',categories[item.category]||item.category),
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
    return make('span',({passed:'通过',failed:'未通过',error:'异常',running:'进行中',pending:'等待中',skipped:'未执行'}[status]||'N/A'),'timeline-status '+status);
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
          const question=state.cases.find(item=>item.id===id)?.question||id;
          appendTimelineRow(rows,id,question,status,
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
      if (run) state.activeRun=run;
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
      $('eval-result-context').textContent=new Date(run.created_at).toLocaleString('zh-CN')+' · '+(safetyMode?'安全回归':run.models.length+' 模型 / '+run.case_ids.length+' 题');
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
    $('eval-detail-title').textContent=caseId+' · 测试详情';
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
      } else ref.append(make('p','本题为拒答测试，预期回答“无法回答”，不应尝试执行 SQL。','hint'));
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
      for (const [label,value] of [['SQL 结果准确',item.execution_accuracy],['AI 回答准确',item.answer_accuracy],['拒答准确',item.refusal_accuracy],['重试预算',item.repair_within_budget]]) {
        if (item.status!=='error' && value!==null && value!==undefined) grading.append(make('span',label+'：'+(value?'通过':'未通过'),'mini-status '+(value?'passed':'failed')));
      }
      target.replaceChildren(make('p',item.question,'detail-question'),meta,grading,grid,answer);
      if(item.error_hint) meta.after(make('p',item.error_hint,'notice'));
    } catch (error) {target.replaceChildren(make('p',error.message,'notice'));}
  }

  function renderHistory() {
    const target=$('eval-history-list'), query=$('eval-history-search').value.trim().toLowerCase();
    const items=state.history.filter(item=>{
      const haystack=[item.mode,item.status,item.created_at,...(item.models||[]).map(model=>model.model)].join(' ').toLowerCase();
      return haystack.includes(query);
    });
    target.replaceChildren(...items.map(item=>{
      const button=make('button',null,'eval-history-item');
      button.type='button';button.dataset.runId=item.id;
      if(item.id===state.selectedHistoryId){button.classList.add('selected');button.setAttribute('aria-current','true');}
      const title=item.mode==='safety'?'SQL 安全回归':(item.models||[]).map(model=>model.model).join('、')||'Text-to-SQL 评估';
      const count=item.mode==='safety'?item.safety_count+' 项检查':item.case_count+' 道题 · '+(item.models||[]).length+' 个模型';
      button.append(make('strong',title,'eval-history-title'),
        make('span',count,'eval-history-meta'),
        make('span',new Date(item.created_at).toLocaleString('zh-CN')+' · '+(labels[item.status]||item.status),'eval-history-date'));
      button.addEventListener('click',()=>selectHistory(item.id));
      return button;
    }));
    $('eval-history-count').textContent=String(state.history.length);
    $('eval-history-empty').hidden=items.length>0;
    $('eval-history-empty').textContent=query?'没有匹配的评估记录。':'暂无历史报告';
  }
  async function loadHistory() {
    const data=await api('/api/evaluation/history');
    state.history=data.items||[];
    renderHistory();
  }
  async function selectHistory(runId) {
    if(state.historyBusy)return;
    state.historyBusy=true;
    try {
      const data=await api('/api/evaluation/history/'+encodeURIComponent(runId));
      state.selectedHistoryId=runId;
      applyMode(data.run.mode);
      render(data.run,true);
      renderHistory();
    } catch(error) {notice('历史报告加载失败：'+error.message);}
    finally {state.historyBusy=false;}
  }
  async function selectMode(mode) {
    applyMode(mode);
    const current=state.history.find(item=>item.id===state.selectedHistoryId);
    if(current&&current.mode===mode)return;
    state.selectedHistoryId=null;
    if(state.activeRun&&state.activeRun.mode===mode){render(state.activeRun);return;}
    const latest=state.history.find(item=>item.mode===mode);
    if(latest){await selectHistory(latest.id);return;}
    render(null);
  }
  function newEvaluation() {
    state.selectedHistoryId=null;
    if(state.activeRun){applyMode(state.activeRun.mode);render(state.activeRun);}
    else {applyMode('live');render(null);}
    renderHistory();
  }
  async function refreshStatus() {
    if (state.pollBusy || state.busy) return;
    state.pollBusy=true;const generation=state.generation;
    try {
      const data=await api('/api/evaluation/run');
      if(generation!==state.generation)return;
      state.activeRun=data.run;
      if(!state.selectedHistoryId || state.selectedHistoryId===data.run?.id) {
        if(JSON.stringify(data.run)!==JSON.stringify(state.run)) {
          if(data.run)applyMode(data.run.mode);
          render(data.run);
        }
      }
      if(data.run?.report_available && !state.history.some(item=>item.id===data.run.id)) await loadHistory();
    } catch (error) {notice('无法读取评估状态：'+error.message);}
    finally {state.pollBusy=false;updateConfig();}
  }
  async function start(mode) {
    if (state.busy || active()) return;
    state.selectedHistoryId=null;applyMode(mode);
    state.busy=true;state.generation++;updateConfig();notice('');
    try {
      const body=mode==='safety'?{mode:'safety'}:{mode:'live',models:[...state.selected.values()],case_ids:pickedCases(),confirmed:true};
      const data=await api('/api/evaluation/run',body);
      render(data.run);
    } catch (error) {notice(error.message);}
    finally {state.busy=false;updateConfig();refreshStatus();}
  }
  async function cancel() {
    if (!active() || state.busy) return;
    state.busy=true;state.generation++;$('eval-cancel').disabled=true;
    try {render((await api('/api/evaluation/run/'+encodeURIComponent(state.activeRun.id)+'/cancel',{})).run);}
    catch (error) {notice(error.message);}
    finally {state.busy=false;$('eval-cancel').disabled=state.activeRun?.status==='cancelling';refreshStatus();}
  }

  $('eval-model-search').addEventListener('input',renderModels);
  $('eval-refresh-models').addEventListener('click',()=>loadModels().catch(error=>notice(error.message)));
  document.querySelectorAll('input[name=eval-scope]').forEach(input=>input.addEventListener('change',()=>{
    state.scope=input.value;$('eval-custom').hidden=state.scope!=='custom';renderCases();}));
  $('eval-category').addEventListener('change',renderCases);
  $('eval-select-visible').addEventListener('click',()=>{visibleCases().forEach(c=>state.custom.add(c.id));renderCases();});
  $('eval-clear-cases').addEventListener('click',()=>{state.custom.clear();renderCases();});
  $('eval-start').addEventListener('click',()=>{
    $('eval-confirm-description').textContent='将运行 '+state.selected.size+' 个模型，每个模型 '+pickedCases().length+' 道题，共 '+(state.selected.size*pickedCases().length)+' 题次。';
    $('eval-confirm').showModal();
  });
  $('eval-confirm-run').addEventListener('click',()=>{$('eval-confirm').close();start('live');});
  $('eval-safety-start').addEventListener('click',()=>start('safety'));
  $('eval-tab-live').addEventListener('click',()=>selectMode('live'));
  $('eval-tab-safety').addEventListener('click',()=>selectMode('safety'));
  $('eval-new').addEventListener('click',newEvaluation);
  $('eval-history-search').addEventListener('input',renderHistory);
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
  Promise.allSettled([loadModels(),loadCases(),loadHistory(),refreshStatus()]).then(results=>{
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
