'use strict';
const $ = id => document.getElementById(id);
const el = (tag, text, cls) => {const n=document.createElement(tag);if(text!==undefined)n.textContent=text;if(cls)n.className=cls;return n;};
const fmt = n => Number(n).toLocaleString('zh-CN');
const types = {demo:'内置',csv:'CSV',xlsx:'XLSX'};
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
let sources=[], selected=null, detail=null, serial=0, busy=false;
const sourceFile=$('source-file');
const sourceFileName=$('source-file-name');
function syncSourceFileName() {
  sourceFileName.textContent=sourceFile.files?.[0]?.name || '未选择文件';
}
sourceFile.addEventListener('change',syncSourceFileName);
async function api(path,options={}) {
  const response=await fetch(path,{cache:'no-store',...options});
  const data=await response.json();
  if(!response.ok)throw new Error(typeof data.detail==='string'?data.detail:'请求失败');
  return data;
}
let messageTimer = null;
function message(text){
  const node=$('source-message');
  if(messageTimer)window.clearTimeout(messageTimer);
  node.textContent=text||'';node.hidden=!text;
  node.classList.remove('success','error','pending');
  if(!text)return;
  const state=/成功|已更新/.test(text)?'success':/失败|不能|请选择|超过/.test(text)?'error':'pending';
  node.classList.add(state);
  if(state==='success')messageTimer=window.setTimeout(()=>{
    if(node.textContent===text){node.hidden=true;node.textContent='';node.classList.remove('success');}
  },3200);
}
function setBusy(value){busy=value;$('source-upload-button').disabled=value;$('source-refresh').disabled=value;for(const button of $('source-edit').querySelectorAll('button'))button.disabled=value;}
function sourceMatches(source, query) {
  return !query || [source.name,source.filename,source.kind].filter(Boolean).join(' ').toLocaleLowerCase().includes(query);
}
function renderSourceItems(target, items) {
  target.replaceChildren(...items.map(s=>{
    const button=el('button',undefined,'source-item');button.type='button';button.title=s.name;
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
    button.type='button';button.textContent=table.name;button.title=table.original_name||table.name;
    if(table.name===active)button.setAttribute('aria-current','true');
    button.addEventListener('click',()=>{$('source-table').value=table.name;preview();});
    return button;
  }));
}
async function refresh(id=selected){
  sources=await api('/api/sources');renderList();
  const source=sources.find(s=>s.id===id)||sources[0];
  if(source)await selectSource(source.id);
}
async function selectSource(id){
  selected=id;detail=null;const ticket=++serial;renderList();
  $('detail-body').hidden=true;$('detail-empty').hidden=false;$('source-analyze').hidden=true;
  $('detail-empty').textContent='正在读取数据源…';
  try{
    const data=await api('/api/sources/'+encodeURIComponent(id));
    if(ticket!==serial)return;
    detail=data;$('detail-title').textContent=data.name;$('detail-subtitle').textContent=data.filename||'内置电商演示数据库';
    $('detail-tables').textContent=fmt(data.table_count);$('detail-rows').textContent=fmt(data.row_count);$('detail-state').textContent=data.archived?'已归档':'可使用';
    const metadata=[
      ['类型',types[data.kind]||String(data.kind||'').toUpperCase()],
      ['文件',data.filename||'内置演示数据'],
      ['导入时间',data.created_at?new Date(data.created_at).toLocaleString('zh-CN'):'—'],
      ['工作表',fmt(data.table_count)],
      ['记录数',fmt(data.row_count)]
    ];
    $('source-meta').replaceChildren(...metadata.map(([label,value])=>{
      const item=el('div',undefined,'source-meta-item');item.append(el('span',label),el('strong',value));return item;
    }));

    $('source-analyze').hidden=data.archived;$('source-analyze').href='/?source='+encodeURIComponent(id)+'#analysis';
    $('source-edit').hidden=id==='demo';$('edit-name').value=data.name;$('source-archive').textContent=data.archived?'恢复':'归档';
    $('source-table').replaceChildren(...data.tables.map(t=>{const opt=el('option',t.name);opt.value=t.name;return opt;}));
    renderTableList(data.tables,data.tables[0]?.name);
    $('detail-body').hidden=false;$('detail-empty').hidden=true;
    await preview();
  }catch(error){if(ticket===serial){$('detail-empty').textContent='读取失败：'+error.message;$('detail-body').hidden=true;$('detail-empty').hidden=false;}}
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
      const chip=el('span',undefined,'schema-chip');chip.title='原始列名：'+c.original_name;chip.append(el('span',c.name),el('small',c.type||'未知类型'));return chip;
    }));
    const head=el('tr');head.append(...p.columns.map(c=>el('th',c.name)));$('source-preview').querySelector('thead').append(head);
    $('source-preview').querySelector('tbody').replaceChildren(...p.rows.map(r=>{
      const tr=el('tr');tr.append(...r.map(value=>{const td=el('td',value===null?'NULL':String(value),value===null?'null':'');td.title=td.textContent;return td;}));return tr;
    }));
    $('preview-empty').hidden=p.rows.length>0;$('preview-empty').textContent='此表没有记录。';
  }catch(error){if(ticket===serial){$('table-row-count').textContent='读取失败';$('preview-empty').hidden=false;$('preview-empty').textContent=error.message;}}
}
$('source-upload').addEventListener('submit',async event=>{
  event.preventDefault();if(busy)return;const file=sourceFile.files[0];if(!file){message('请选择要导入的数据文件。');return;}
  if(file.size===0||file.size>10*1024*1024){message('请选择不超过 10 MiB 的非空文件。');return;}
  setBusy(true);message('正在导入并识别字段类型…');
  try{
    const q=new URLSearchParams({filename:file.name});if($('source-name').value.trim())q.set('name',$('source-name').value.trim());
    const result=await api('/api/sources/import?'+q,{method:'POST',headers:{'Content-Type':'application/octet-stream'},body:file});
    $('source-upload').reset();syncSourceFileName();await refresh(result.id);message('导入成功：'+result.name+'，'+fmt(result.row_count)+' 行数据。');
  }catch(error){message('导入失败：'+error.message);}finally{setBusy(false);}
});
async function update(changes){
  if(busy||!detail)return;const id=detail.id;setBusy(true);message('');
  try{await api('/api/sources/'+encodeURIComponent(id),{method:'PUT',headers:{'Content-Type':'application/json'},body:JSON.stringify(changes)});await refresh(id);message('数据源已更新。');}
  catch(error){message('更新失败：'+error.message);}finally{setBusy(false);}
}
$('source-edit').addEventListener('submit',e=>{e.preventDefault();update({name:$('edit-name').value.trim()});});
$('source-archive').addEventListener('click',()=>{if(detail)update({archived:!detail.archived});});
$('source-table').addEventListener('change',preview);
$('source-refresh').addEventListener('click',()=>refresh().catch(e=>message('刷新失败：'+e.message)));
$('source-search').addEventListener('input',renderList);
refresh().catch(e=>message('加载失败：'+e.message));
