'use strict';
const $ = id => document.getElementById(id);
const el = (tag, text, cls) => {const n=document.createElement(tag);if(text!==undefined)n.textContent=text;if(cls)n.className=cls;return n;};
const fmt = n => Number(n).toLocaleString('zh-CN');
const types = {csv:'CSV',xlsx:'XLSX',db:'SQLite',sqlite:'SQLite',sqlite3:'SQLite'};
const importDetails=$('source-import-details');
let importDisclosureTouched=false;
if(importDetails){
  const summary=importDetails.querySelector('summary');
  summary.addEventListener('click',()=>{importDisclosureTouched=true;});
  const syncDisclosure=()=>{
    if(importDisclosureTouched)return;
    const mobile=window.matchMedia?window.matchMedia('(max-width:900px)').matches:window.innerWidth<=900;
    importDetails.open=!mobile;
  };
  syncDisclosure();
  window.addEventListener('resize',syncDisclosure);
}
let sources=[], selected=null, detail=null, serial=0, busy=false, deleteCanProceed=false;
let profileData=null;
const profileDrafts=new Map();
window.addEventListener('beforeunload',event=>{
  if(profileDrafts.size===0)return;
  event.preventDefault();
  event.returnValue='';
});
function syncProfileDraftControls(){
  const count=profileDrafts.size;
  $('profile-save').textContent=count?'保存 '+count+' 项修改':'保存字段设置';
  $('profile-save').disabled=busy||count===0;
}
function syncProfileDraftSummary(pending=0,unclassified=0){
  const labels=[
    pending?pending+' 个待确认':'',
    unclassified?unclassified+' 个未识别':'',
    profileDrafts.size?profileDrafts.size+' 项待保存':''
  ].filter(Boolean);
  $('profile-pending').textContent=labels.join(' · ');
  syncProfileDraftControls();
}
const semanticRoles={
  time:'时间维度',dimension:'分类维度',measure:'数值指标',identifier:'标识符',
  status:'状态字段',geo:'地理维度',text:'文本字段',boolean:'布尔字段',unknown:'未分类'
};
const aggregations={
  none:'不设置',sum:'求和',avg:'平均值',min:'最小值',max:'最大值',
  count:'计数',count_distinct:'去重计数'
};
const sourceFile=$('source-file');
const sourceFileName=$('source-file-name');
function syncSourceFileName() {
  sourceFileName.textContent=sourceFile.files?.[0]?.name || '未选择文件';
  const restoring=sourceFile.files?.[0]?.name.toLowerCase().endsWith('.zip');
  $('source-upload-button').textContent=restoring?'恢复备份':'导入数据';
  $('source-name').placeholder=restoring?'默认使用备份中的名称':'默认使用文件名';
}
sourceFile.addEventListener('change',()=>{
  syncSourceFileName();
  if(!busy&&$('source-message').classList.contains('error'))message('');
});
async function api(path,options={}) {
  const response=await fetch(path,{cache:'no-store',...options});
  const data=await response.json();
  if(!response.ok)throw new Error(typeof data.detail==='string'?data.detail:'请求失败');
  return data;
}
let messageTimer = null;
const MESSAGE_STATES = new Set(['info', 'pending', 'success', 'warning', 'error']);
function message(text, state = 'info'){
  const node=$('source-message');
  if(messageTimer)window.clearTimeout(messageTimer);
  node.textContent=text||'';node.hidden=!text;
  node.classList.remove('info','pending','success','warning','error');
  if(!text)return;
  const resolvedState = MESSAGE_STATES.has(state) ? state : 'info';
  node.classList.add(resolvedState);
  if(resolvedState==='success')messageTimer=window.setTimeout(()=>{
    if(node.textContent===text){node.hidden=true;node.textContent='';node.classList.remove('success');}
  },3200);
}
function setBusy(value){busy=value;$('source-upload-button').disabled=value;$('source-refresh').disabled=value;$('source-table').disabled=value;$('profile-fields').closest('.profile-table-scroll')?.classList.toggle('is-busy',value);for(const button of $('source-edit').querySelectorAll('button'))button.disabled=value;$('source-delete-confirm').disabled=value||!deleteCanProceed;for(const button of document.querySelectorAll('#source-list button,#source-archived-list button,#source-table-list button'))button.disabled=value;syncProfileDraftControls();}
function sourceMatches(source, query) {
  return !query || [source.name,source.filename,source.kind].filter(Boolean).join(' ').toLocaleLowerCase().includes(query);
}
function renderSourceItems(target, items) {
  target.replaceChildren(...items.map(s=>{
    const button=el('button',undefined,'source-item');button.type='button';button.title=s.name;button.disabled=busy;
    if(s.id===selected)button.setAttribute('aria-current','true');
    const label=el('span');label.append(el('strong',s.name),el('small',fmt(s.table_count)+' 张表 · '+fmt(s.row_count)+' 行'));
    button.append(el('span',types[s.kind]||s.kind,'source-kind'),label);
    if(s.archived)button.append(el('span','已归档','archived-tag'));
    button.addEventListener('click',()=>selectSource(s.id));return button;
  }));
}
function renderList(){
  const query=$('source-search').value.trim().toLocaleLowerCase();
  const active=sources.filter(s=>!s.archived&&sourceMatches(s,query));
  const archived=sources.filter(s=>s.archived&&sourceMatches(s,query));
  $('source-count').textContent=fmt(sources.length)+' 个数据源 · '+fmt(sources.filter(s=>s.archived).length)+' 个已归档';
  $('source-active-count').textContent=fmt(active.length);
  $('source-archived-count').textContent=fmt(archived.length);
  renderSourceItems($('source-list'),active);
  renderSourceItems($('source-archived-list'),archived);
  $('source-empty').hidden=active.length+archived.length>0;
  $('source-empty').textContent=query?'没有匹配的数据源。':'暂无数据源。';
}
function renderTableList(tables, active) {
  const target=$('source-table-list');
  target.replaceChildren(...tables.map(table=>{
    const button=el('button',undefined,'source-table-item');
    button.type='button';button.textContent=table.name;button.title=table.original_name||table.name;button.disabled=busy;
    if(table.name===active)button.setAttribute('aria-current','true');
    button.addEventListener('click',()=>{$('source-table').value=table.name;preview();});
    return button;
  }));
}
async function refresh(id=selected){
  sources=await api('/api/sources');renderList();
  const source=sources.find(s=>s.id===id)||sources[0];
  if(source)await selectSource(source.id);
  else{
    selected=null;detail=null;serial++;profileData=null;profileDrafts.clear();
    $('detail-title').textContent='数据详情';
    $('detail-subtitle').textContent='选择左侧数据源。';
    $('detail-body').hidden=true;$('detail-empty').hidden=false;$('source-analyze').hidden=true;
    $('detail-empty').textContent='选择一个数据源，查看结构和数据。';
    syncProfileDraftControls();
  }
}
async function selectSource(id){
  if(selected!==id&&profileDrafts.size>0){
    const proceed=window.confirm('当前数据源有未保存的字段语义修改，切换后将丢弃这些修改。仍要切换吗？');
    if(!proceed)return;
  }
  if(selected!==id){profileDrafts.clear();profileData=null;}
  selected=id;detail=null;const ticket=++serial;renderList();
  $('detail-body').hidden=true;$('detail-empty').hidden=false;$('source-analyze').hidden=true;
  $('detail-empty').textContent='正在读取数据源…';
  try{
    const data=await api('/api/sources/'+encodeURIComponent(id));
    if(ticket!==serial)return;
    detail=data;$('detail-title').textContent=data.name;$('detail-subtitle').textContent=data.filename||'—';
    $('detail-tables').textContent=fmt(data.table_count);$('detail-rows').textContent=fmt(data.row_count);$('detail-state').textContent=data.archived?'已归档':'可使用';
    const metadata=[
      ['类型',types[data.kind]||String(data.kind||'').toUpperCase()],
      ['导入时间',data.created_at?new Date(data.created_at).toLocaleString('zh-CN'):'—']
    ];
    $('source-meta').replaceChildren(...metadata.map(([label,value])=>{
      const item=el('div',undefined,'source-meta-item');item.append(el('span',label),el('strong',value));return item;
    }));

    $('source-analyze').hidden=data.archived;$('source-analyze').href='/?source='+encodeURIComponent(id)+'#analysis';
    $('source-edit').hidden=false;$('edit-name').value=data.name;$('source-archive').textContent=data.archived?'恢复':'归档';
    $('source-table').replaceChildren(...data.tables.map(t=>{const opt=el('option',t.name);opt.value=t.name;return opt;}));
    renderTableList(data.tables,data.tables[0]?.name);
    $('detail-body').hidden=false;$('detail-empty').hidden=true;
    await preview();
  }catch(error){if(ticket===serial){$('detail-empty').textContent='读取失败：'+error.message;$('detail-body').hidden=true;$('detail-empty').hidden=false;}}
}
function profileMetric(label,value,detail){
  const item=el('div',undefined,'profile-metric');
  item.append(el('span',label),el('strong',value),el('small',detail||''));
  return item;
}
function profilePendingCounts(fields,tableName){
  let pending=0,unclassified=0;
  for(const field of fields){
    const draft=profileDrafts.get(JSON.stringify([tableName,field.name]));
    const roleDraft=draft?.role!==undefined&&draft?.role!==null;
    if(roleDraft)continue;
    if(field.semantic?.status==='needs_confirmation')pending++;
    if(field.semantic?.status==='unclassified')unclassified++;
  }
  return {pending,unclassified};
}
function renderProfile(profile,tableName){
  profileData=profile;
  $('profile-save').disabled=busy||profileDrafts.size===0;
  const table=(profile.tables||[]).find(item=>item.name===tableName);
  const body=$('profile-fields').querySelector('tbody');
  body.replaceChildren();
  if(!table){
    $('profile-summary').textContent='当前数据表暂无可用画像。';
    $('profile-metrics').replaceChildren();
    syncProfileDraftSummary();
    $('profile-empty').hidden=false;
    $('profile-empty').textContent='当前数据表没有可分析字段。';
    return;
  }
  const fields=table.columns||[];
  const {pending,unclassified}=profilePendingCounts(fields,tableName);
  const confirmed=fields.filter(field=>field.semantic?.status==='confirmed').length;
  $('profile-summary').textContent=fmt(table.row_count)+' 行 · '+fields.length+' 个字段 · '+confirmed+' 个已确认';
  syncProfileDraftSummary(pending,unclassified);
  const nullPercent=table.null_ratio===null||table.null_ratio===undefined?'—':(table.null_ratio*100).toFixed(1)+'%';
  const completePercent=table.null_ratio===null||table.null_ratio===undefined?'—':((1-table.null_ratio)*100).toFixed(1)+'%';
  $('profile-metrics').replaceChildren(
    profileMetric('记录数',fmt(table.row_count),'当前数据表'),
    profileMetric('字段数',fmt(table.column_count),'Schema 字段'),
    profileMetric('空值单元格',fmt(table.null_cells),'缺失比例 '+nullPercent),
    profileMetric('完整率',completePercent,'按字段单元格计算')
  );
  $('profile-empty').hidden=fields.length>0;
  if(!fields.length)return;

  for(const field of fields){
    const semantic=field.semantic||{};
    const row=el('tr');
    const name=el('td',undefined,'profile-field-name');
    const nameText=el('strong',field.name);
    nameText.title=field.original_name||field.name;
    name.append(nameText);
    if(field.original_name&&field.original_name!==field.name){
      name.append(el('small','原始名：'+field.original_name,'profile-original-name'));
    }
    const type=el('td',undefined,'profile-type');
    type.append(el('span',field.storage_type||'—'));
    if(field.date_parse_ratio!==null&&field.date_parse_ratio!==undefined&&field.date_parse_ratio>0){
      type.append(el('small','日期解析 '+(field.date_parse_ratio*100).toFixed(0)+'%','profile-date-rate'));
    }
    if(field.minimum!==null&&field.minimum!==undefined&&field.maximum!==null&&field.maximum!==undefined){
      const min=Number(field.minimum).toLocaleString('zh-CN',{maximumFractionDigits:4});
      const max=Number(field.maximum).toLocaleString('zh-CN',{maximumFractionDigits:4});
      type.append(el('small','范围 '+min+' – '+max,'profile-range'));
    }
    const nonNullCell=el('td',field.non_null_count===undefined?'—':fmt(field.non_null_count),'profile-number profile-non-null');
    const missingCell=el('td',undefined,'profile-number profile-null-count');
    missingCell.append(el('span',field.null_count===undefined?'—':fmt(field.null_count)));
    if(field.null_ratio!==null&&field.null_ratio!==undefined){
      missingCell.append(el('small',(field.null_ratio*100).toFixed(1)+'% 缺失率','profile-subvalue'));
    }
    const distinct=field.distinct_count===undefined?'—':fmt(field.distinct_count);
    const distinctCell=el('td',undefined,'profile-number');
    distinctCell.append(el('span',distinct));
    if(field.distinct_ratio!==null&&field.distinct_ratio!==undefined){
      distinctCell.append(el('small','唯一率 '+(field.distinct_ratio*100).toFixed(1)+'%','profile-subvalue'));
    }
    const role=el('td');
    const roleSelect=el('select',undefined,'field profile-role');
    roleSelect.setAttribute('aria-label',field.name+' 字段角色');
    for(const [value,label] of Object.entries(semanticRoles)){
      const option=el('option',label);option.value=value;roleSelect.append(option);
    }
    const key=JSON.stringify([tableName,field.name]);
    const draft=profileDrafts.get(key);
    let roleConfirmed=draft?.role!==undefined&&draft?.role!==null
      || semantic.role!==undefined&&semantic.role!==null;
    // Metadata edits must not implicitly turn an auto-applied role into a user-confirmed role.
    let roleEdited=draft?.role!==undefined&&draft?.role!==null;
    let aggregationEdited=draft?.aggregation!==undefined&&draft?.aggregation!==null;
    roleSelect.value=draft?.role||semantic.role||semantic.suggested_role||'unknown';
    role.append(roleSelect);

    const confidence=el('td',undefined,'profile-confidence');
    const status=semantic.status||'unclassified';
    const displayStatus=draft?'draft':status;
    const statusLabels={auto:'自动识别',needs_confirmation:'待确认',confirmed:'已确认',unclassified:'未识别',draft:'待保存'};
    const statusNode=el('span',statusLabels[displayStatus]||'未识别','profile-status '+displayStatus);
    statusNode.title=draft?'当前字段修改尚未保存':((semantic.evidence||[]).join('；')||'暂无可用识别依据');
    const confidenceNode=el('small',Math.round((semantic.confidence||0)*100)+'%');
    confidenceNode.title='规则识别评分，不代表业务语义的统计概率';
    confidence.append(statusNode,confidenceNode);
    let confirmButton=null;
    if(!roleConfirmed&&(status==='needs_confirmation'&&semantic.suggested_role||status==='unclassified')){
      confirmButton=el('button',status==='unclassified'?'确认未分类':'采用建议','profile-confirm');
      confirmButton.type='button';
      confirmButton.addEventListener('click',()=>{
        roleSelect.value=semantic.suggested_role||'unknown';
        roleConfirmed=true;roleEdited=true;
        aggregation.disabled=!roleConfirmed||roleSelect.value!=='measure';
        if(aggregation.disabled)aggregation.value='none';
        else if(semantic.recommended_aggregation)aggregation.value=semantic.recommended_aggregation;
        markDirty();
        confirmButton.textContent='待保存';
        confirmButton.disabled=true;
      });
      confidence.append(confirmButton);
    }

    const unitCell=el('td');
    const unit=el('input',undefined,'field profile-unit');
    unit.type='text';unit.maxLength=32;unit.setAttribute('aria-label',field.name+' 字段单位');unit.value=draft?.unit??semantic.unit??'';
    unit.placeholder=semantic.inferred_unit?'建议 '+semantic.inferred_unit:'—';
    unitCell.append(unit);

    const aggregationCell=el('td');
    const aggregation=el('select',undefined,'field profile-aggregation');
    aggregation.setAttribute('aria-label',field.name+' 聚合方式');
    for(const [value,label] of Object.entries(aggregations)){
      const option=el('option',label);option.value=value;aggregation.append(option);
    }
    aggregation.value=draft?.aggregation??semantic.aggregation??'none';
    aggregation.title=semantic.recommended_aggregation?'系统建议：'+(aggregations[semantic.recommended_aggregation]||semantic.recommended_aggregation):'';
    aggregation.disabled=!roleConfirmed||roleSelect.value!=='measure';
    aggregationCell.append(aggregation);

    const markDirty=()=>{
      const update={table:tableName,column:field.name,unit:unit.value};
      if(roleEdited){
        update.role=roleSelect.value;
        if(roleSelect.value==='measure')update.aggregation=aggregation.value;
      }else if(roleSelect.value==='measure'&&aggregationEdited){
        update.aggregation=aggregation.value;
      }
      profileDrafts.set(key,update);
      const counts=profilePendingCounts(fields,tableName);
      syncProfileDraftSummary(counts.pending,counts.unclassified);
      statusNode.textContent='待保存';
      statusNode.className='profile-status draft';
      statusNode.title='当前字段修改尚未保存';
      if(confirmButton&&roleConfirmed){confirmButton.textContent='待保存';confirmButton.disabled=true;}
    };
    roleSelect.addEventListener('change',()=>{
      roleConfirmed=true;roleEdited=true;
      aggregation.disabled=roleSelect.value!=='measure';
      if(aggregation.disabled)aggregation.value='none';
      markDirty();
    });
    aggregation.addEventListener('change',()=>{aggregationEdited=true;markDirty();});
    unit.addEventListener('input',markDirty);

    row.append(
      name,type,
      nonNullCell,
      missingCell,
      distinctCell,
      role,
      confidence,
      unitCell,
      aggregationCell
    );
    body.append(row);
  }
}
async function loadProfile(id,tableName,ticket){
  try{
    const profile=await api('/api/sources/'+encodeURIComponent(id)+'/profile');
    if(ticket!==serial)return;
    renderProfile(profile,tableName);
  }catch(error){
    if(ticket!==serial)return;
    $('profile-summary').textContent='数据画像读取失败';
    $('profile-metrics').replaceChildren();
    $('profile-fields').querySelector('tbody').replaceChildren();
    $('profile-pending').textContent='';
    $('profile-empty').hidden=false;
    $('profile-empty').textContent=error.message;
  }
}
async function saveProfileSemantics(){
  if(busy||!selected||profileDrafts.size===0)return;
  const sourceId=selected;
  const updates=[...profileDrafts.values()];
  setBusy(true);message('正在保存字段语义…','pending');
  try{
    const profile=await api('/api/sources/'+encodeURIComponent(sourceId)+'/semantics',{
      method:'PUT',headers:{'Content-Type':'application/json'},
      body:JSON.stringify({updates})
    });
    if(selected===sourceId){
      profileDrafts.clear();
      renderProfile(profile,$('source-table').value);
      message('字段语义已保存。','success');
    }
  }catch(error){
    message('字段语义保存失败：'+error.message,'error');
  }finally{
    setBusy(false);
  }
}
async function preview(){
  const id=selected, table=$('source-table').value, ticket=++serial;
  $('source-preview').querySelector('thead').replaceChildren();$('source-preview').querySelector('tbody').replaceChildren();$('source-schema').replaceChildren();
  $('table-row-count').textContent='读取中…';$('preview-empty').hidden=true;
  try{
    const p=await api('/api/sources/'+encodeURIComponent(id)+'/preview?table='+encodeURIComponent(table));
    if(ticket!==serial)return;
    $('table-row-count').textContent=fmt(p.row_count)+' 行 · '+fmt(p.columns.length)+' 列';
    if(detail)renderTableList(detail.tables,table);
    $('source-schema').replaceChildren(...p.columns.map(c=>{
      const chip=el('span',undefined,'schema-chip');chip.title='原始列名：'+c.original_name+(c.primary_key?' · 主键':'');chip.append(el('span',c.name),el('small',(c.declared_type||c.type||'未知类型')+(c.primary_key?' · PK':'')));return chip;
    }));
    const head=el('tr');head.append(...p.columns.map(c=>el('th',c.name)));$('source-preview').querySelector('thead').append(head);
    $('source-preview').querySelector('tbody').replaceChildren(...p.rows.map(r=>{
      const tr=el('tr');tr.append(...r.map(value=>{const td=el('td',value===null?'NULL':String(value),value===null?'null':'');td.title=td.textContent;return td;}));return tr;
    }));
    $('preview-empty').hidden=p.rows.length>0;$('preview-empty').textContent='此表没有记录。';
  }catch(error){if(ticket===serial){$('table-row-count').textContent='读取失败';$('preview-empty').hidden=false;$('preview-empty').textContent=error.message;}}
  await loadProfile(id,table,ticket);
}
$('source-upload').addEventListener('submit',async event=>{
  event.preventDefault();if(busy)return;const file=sourceFile.files[0];if(!file){message('请选择要导入的数据文件。','warning');return;}
  const suffix=file.name.split('.').pop().toLowerCase();
  if(!['csv','xlsx','db','sqlite','sqlite3','zip'].includes(suffix)){message('请选择 CSV、XLSX、SQLite 或数据源备份 ZIP 文件。','warning');return;}
  const restoring=suffix==='zip';
  const maxMiB=restoring?72:['db','sqlite','sqlite3'].includes(suffix)?50:10;
  if(file.size===0||file.size>maxMiB*1024*1024){message('请选择不超过 '+maxMiB+' MiB 的非空文件。','warning');return;}
  if(profileDrafts.size&&!window.confirm('当前有未保存的字段设置，导入新数据源将丢弃这些修改。继续吗？'))return;
  setBusy(true);message(restoring?'正在校验备份并恢复数据源…':'正在导入并识别字段类型…','pending');
  try{
    const q=new URLSearchParams({filename:file.name});if($('source-name').value.trim())q.set('name',$('source-name').value.trim());
    const result=await api('/api/sources/import?'+q,{method:'POST',headers:{'Content-Type':'application/octet-stream'},body:file});
    $('source-upload').reset();syncSourceFileName();profileDrafts.clear();await refresh(result.id);message((restoring?'恢复成功：':'导入成功：')+result.name+'，'+fmt(result.row_count)+' 行数据。','success');
  }catch(error){message((restoring?'恢复失败：':'导入失败：')+error.message,'error');}finally{setBusy(false);}
});
async function update(changes){
  if(busy||!detail)return;const id=detail.id;setBusy(true);message('');
  try{await api('/api/sources/'+encodeURIComponent(id),{method:'PUT',headers:{'Content-Type':'application/json'},body:JSON.stringify(changes)});await refresh(id);message('数据源已更新。','success');}
  catch(error){message('更新失败：'+error.message,'error');}finally{setBusy(false);}
}
$('source-edit').addEventListener('submit',e=>{e.preventDefault();update({name:$('edit-name').value.trim()});});
$('source-archive').addEventListener('click',()=>{if(detail)update({archived:!detail.archived});});

function deleteStat(label,value,detailText=''){
  const item=el('div',undefined,'source-delete-stat');
  item.append(el('span',label),el('strong',value));
  if(detailText)item.append(el('small',detailText));
  return item;
}
async function openDeleteDialog(){
  if(busy||!detail)return;
  const sourceId=detail.id;
  setBusy(true);message('正在检查关联资源…','pending');
  deleteCanProceed=false;
  try{
    const data=await api('/api/sources/'+encodeURIComponent(sourceId)+'/dependencies');
    if(selected!==sourceId)return;
    const refs=data.references||{}, conversations=refs.conversations||{};
    const datasets=refs.evaluation_datasets||{}, reports=refs.evaluation_reports||{};
    const active=data.active||{};
    $('source-delete-source').textContent=(data.source?.name||detail.name)+' · '+(data.source?.filename||detail.filename||'');
    $('source-delete-summary').replaceChildren(
      deleteStat('关联会话',fmt(conversations.conversations||0)+' 个',fmt(conversations.turns||0)+' 轮历史记录'),
      deleteStat('自定义测试集',fmt(datasets.count||0)+' 个',(datasets.names||[]).slice(0,3).join('、')),
      deleteStat('评估报告',fmt(reports.count||0)+' 份'),
      deleteStat('运行中分析',fmt(active.analysis||0)+' 个'),
      deleteStat('运行中评估',fmt(active.evaluation||0)+' 个'),
      deleteStat('其他数据源任务',fmt(Object.entries(active).filter(([key])=>!['analysis','evaluation'].includes(key)).reduce((n,[,v])=>n+Number(v||0),0))+' 个')
    );
    const blocked=Number(data.active_total||0)>0;
    $('source-delete-active').hidden=!blocked;
    $('source-delete-active').textContent=blocked
      ? '当前有任务正在使用此数据源。请等待分析或评估结束后再删除。'
      : '当前没有运行中的任务，可以安全删除。';
    deleteCanProceed=!blocked;
    $('source-delete-confirm').textContent=blocked?'任务运行中，暂不可删除':'永久删除数据源';
    $('source-delete-confirm').disabled=blocked;
    $('source-delete-progress').hidden=true;
    $('source-delete-dialog').showModal();
    $('source-delete-cancel').focus();
  }catch(error){
    message('无法检查数据源关联：'+error.message,'error');
  }finally{
    setBusy(false);
  }
}
async function confirmDeleteSource(){
  if(busy||!detail||!deleteCanProceed)return;
  const sourceId=detail.id, sourceName=detail.name;
  setBusy(true);$('source-delete-confirm').disabled=true;
  const controls=[$('source-delete-cancel'),$('source-delete-close')];
  controls.forEach(button=>button.disabled=true);
  $('source-delete-progress').textContent='正在删除数据源…';
  $('source-delete-progress').hidden=false;
  message('正在永久删除数据源…','pending');
  try{
    await api('/api/sources/'+encodeURIComponent(sourceId),{
      method:'DELETE',headers:{'Content-Type':'application/json'},body:JSON.stringify({confirmed:true})
    });
    $('source-delete-dialog').close();
    deleteCanProceed=false;profileDrafts.clear();profileData=null;
    selected=null;detail=null;serial++;
    try{
      await refresh('');
      message('已永久删除 '+sourceName+'。历史会话、测试集和评估报告已保留。','success');
    }catch(error){
      $('detail-body').hidden=true;$('source-edit').hidden=true;$('source-analyze').hidden=true;
      $('detail-empty').hidden=false;$('detail-empty').textContent='请刷新数据源列表。';
      message('数据源已删除，但列表刷新失败，请手动刷新。','warning');
    }
  }catch(error){
    message('删除失败：'+error.message,'error');
    $('source-delete-active').hidden=false;
    $('source-delete-active').textContent=error.message;
    if(error.message.includes('运行中的任务'))deleteCanProceed=false;
  }finally{
    $('source-delete-progress').hidden=true;
    controls.forEach(button=>button.disabled=false);
    setBusy(false);
    if($('source-delete-dialog').open)$('source-delete-cancel').focus();
  }
}
const exportDialog=$('source-export-dialog');
function closeExport(){if(!busy)exportDialog.close();}
$('source-export').addEventListener('click',()=>{
  if(busy||!detail)return;
  $('source-export-name').textContent=detail.name;
  $('source-export-error').hidden=true;
  $('source-export-progress').hidden=true;
  exportDialog.showModal();
  $('source-export-db').focus();
});
$('source-export-close').addEventListener('click',closeExport);
$('source-export-cancel').addEventListener('click',closeExport);
exportDialog.addEventListener('cancel',event=>{if(busy)event.preventDefault();});
exportDialog.addEventListener('close',()=>{if(!busy)$('source-export').focus();});
exportDialog.addEventListener('click',event=>{if(event.target===exportDialog)closeExport();});
async function downloadSource(fmt){
  if(busy||!detail)return;
  const errorNode=$('source-export-error');errorNode.hidden=true;
  if(fmt==='zip'&&profileDrafts.size){
    errorNode.textContent='请先保存字段语义修改，再创建完整备份。';errorNode.hidden=false;return;
  }
  const id=detail.id;
  const name=detail.name.replace(/[\\/:*?"<>|]/g,'_').slice(0,80)||'source';
  setBusy(true);
  const buttons=[$('source-export-db'),$('source-export-zip'),$('source-export-close'),$('source-export-cancel')];
  buttons.forEach(button=>button.disabled=true);
  const progress=$('source-export-progress');
  progress.textContent=fmt==='zip'?'正在生成备份…':'正在导出数据库…';progress.hidden=false;
  message(fmt==='zip'?'正在生成完整数据源备份…':'正在导出数据库…','pending');
  let objectUrl;
  try{
    const response=await fetch('/api/sources/'+encodeURIComponent(id)+'/export/'+fmt,{cache:'no-store'});
    if(!response.ok){
      const error=await response.json().catch(()=>({}));
      throw new Error(error.detail||'导出请求失败');
    }
    const blob=await response.blob();
    objectUrl=URL.createObjectURL(blob);
    const link=el('a');link.href=objectUrl;link.download=name+(fmt==='zip'?'-backup.zip':'.db');
    document.body.append(link);link.click();link.remove();
    // Give the browser time to start consuming the object URL.
    const url=objectUrl;window.setTimeout(()=>URL.revokeObjectURL(url),1000);objectUrl=null;
    exportDialog.close();message(fmt==='zip'?'备份生成成功，已开始下载。':'数据库导出成功，已开始下载。','success');
  }catch(error){
    errorNode.textContent=error.message;errorNode.hidden=false;message('导出失败：'+error.message,'error');
  }finally{
    if(objectUrl)URL.revokeObjectURL(objectUrl);
    progress.hidden=true;buttons.forEach(button=>button.disabled=false);setBusy(false);
    if(exportDialog.open)$('source-export-cancel').focus();else $('source-export').focus();
  }
}
$('source-export-db').addEventListener('click',()=>downloadSource('db'));
$('source-export-zip').addEventListener('click',()=>downloadSource('zip'));
$('source-delete').addEventListener('click',openDeleteDialog);
$('source-delete-confirm').addEventListener('click',confirmDeleteSource);
$('source-delete-cancel').addEventListener('click',()=>{if(!busy)$('source-delete-dialog').close();});
$('source-delete-close').addEventListener('click',()=>{if(!busy)$('source-delete-dialog').close();});
$('source-delete-dialog').addEventListener('click',event=>{
  if(!busy&&event.target===$('source-delete-dialog'))$('source-delete-dialog').close();
});
$('source-delete-dialog').addEventListener('cancel',event=>{if(busy)event.preventDefault();});
$('source-delete-dialog').addEventListener('close',()=>{deleteCanProceed=false;$('source-delete-confirm').disabled=true;if(!busy&&detail)$('source-delete').focus();});
$('source-table').addEventListener('change',preview);
$('profile-save').addEventListener('click',saveProfileSemantics);
$('source-refresh').addEventListener('click',()=>refresh().catch(e=>message('刷新失败：'+e.message,'error')));
$('source-search').addEventListener('input',renderList);
refresh().catch(e=>message('加载失败：'+e.message,'error'));
