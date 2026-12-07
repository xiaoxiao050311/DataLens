/* Provider-grouped model management and per-message model selection. */
(() => {
  const path = '/api/model-catalog';
  const dialog = byId('model-settings-dialog');
  const form = byId('model-settings-form');
  const providerName = byId('provider-name');
  const protocol = byId('model-provider');
  const base = byId('model-base-url');
  const models = byId('model-id');
  const key = byId('model-api-key');
  const keep = byId('keep-model-key');
  const feedback = byId('model-settings-feedback');
  const toggle = byId('toggle-model-key');
  const menu = byId('model-menu');
  const trigger = byId('current-model');
  const defaults = {openai:'https://api.openai.com/v1', anthropic:'https://api.anthropic.com'};
  let catalog = {providers:[],active:null};
  let loading = true, loadError = '', editing = null, working = false, dirty = false;
  let discovered = [], selected = new Set(), modelRowsKey = '';
  window.modelSwitchInProgress = false;
  window.getSelectedModel = () => catalog.active ? {model_provider_id:catalog.active.provider_id,model_id:catalog.active.model} : {};
  const el = (tag, cls, text) => {
    const result = document.createElement(tag);
    if (cls) result.className = cls;
    if (text !== undefined) result.textContent = text;
    return result;
  };
  const jsonOptions = (method, data) => ({method, headers:{'Content-Type':'application/json'}, body:JSON.stringify(data)});
  function activeMatch(p, model) { return catalog.active?.provider_id === p.id && catalog.active?.model === model; }
  function activeProvider() { return catalog.providers.find(p => p.id === catalog.active?.provider_id); }
  function editingProvider() { return catalog.providers.find(p => p.id === editing); }
  function refreshControls() {
    const busy = typeof chatState !== 'undefined' && chatState.busy;
    trigger.disabled = Boolean(busy || window.modelSwitchInProgress);
    if (window.modelSwitchInProgress) byId('send').disabled = true;
    else byId('send').disabled = Boolean(busy);
    menu.querySelectorAll('.model-menu-item').forEach(b => b.disabled = trigger.disabled);
  }
  window.refreshModelControls = refreshControls;
  function renderMenu() {
    const list = byId('model-menu-list');
    list.replaceChildren();
    if (loading || loadError || !catalog.providers.length) {
      list.append(el('p','model-menu-empty' + (loadError ? ' model-menu-error' : ''),
        loading ? '正在加载模型…' : loadError || '尚未添加模型，请先配置供应商。'));
    }
    for (const p of catalog.providers) {
      const group = el('section','model-menu-group');
      const heading = el('h3','model-group-name',p.name);
      heading.title = p.name;
      group.append(heading);
      for (const model of p.models) {
        const selected = activeMatch(p,model);
        const button = el('button','model-menu-item'+(selected?' selected':''));
        button.type = 'button';
        button.title = p.name + ' · ' + model;
        button.setAttribute('aria-label', p.name+'：'+model);
        button.setAttribute('aria-pressed',String(selected));
        button.append(el('span','model-menu-label',model));
        if (selected) button.append(el('span','model-check','✓'));
        button.addEventListener('click',() => choose(p,model));
        group.append(button);
      }
      list.append(group);
    }
    refreshControls();
  }
  function applyCatalog(data) {
    catalog = data;
    loadError = '';
    loading = false;
    const provider = activeProvider();
    const configured = Boolean(provider && catalog.active);
    byId('current-model-name').textContent = configured ? catalog.active.model : '选择模型';
    trigger.title = configured ? provider.name+' · '+catalog.active.model : '配置或选择模型';
    trigger.querySelector('.model-dot').className = 'model-dot ' + (configured ? 'configured' : 'unconfigured');
    byId('settings-nav-status').className = 'model-dot ' + (configured ? 'configured' : 'unconfigured');
    renderMenu();
  }
  async function loadCatalog() {
    loading = true;
    renderMenu();
    try { applyCatalog(await request(path,{cache:'no-store'})); return true; }
    catch(error) { loading = false; loadError = error.message; renderMenu(); return false; }
  }
  function setMenu(open) {
    menu.hidden = !open;
    trigger.setAttribute('aria-expanded',String(open));
    if (open) {
      renderMenu();
      if (loadError) loadCatalog();
    }
  }
  async function choose(p, model) {
    if (window.modelSwitchInProgress || trigger.disabled) return;
    if (activeMatch(p,model)) {setMenu(false);return;}
    window.modelSwitchInProgress = true;
    refreshControls();
    try {
      applyCatalog(await request(path+'/active',jsonOptions('PUT',{provider_id:p.id,model})));
      setMenu(false);
      byId('question').focus();
    } catch(error) {
      loadError = error.message;
      renderMenu();
    } finally {
      window.modelSwitchInProgress = false;
      refreshControls();
    }
  }
  trigger.addEventListener('click',() => setMenu(menu.hidden));
  document.addEventListener('pointerdown',event => {
    if (!menu.hidden && !event.target.closest('.model-picker')) setMenu(false);
  });
  document.addEventListener('keydown',event => {
    if (event.key === 'Escape' && !menu.hidden) { setMenu(false); trigger.focus(); }
  });

  function message(text,style='') {
    feedback.textContent = text;
    feedback.className = 'settings-feedback' + (style?' '+style:'');
    feedback.hidden = !text;

  }
  function normalized(value) {
    try {const u=new URL(value.trim());return u.origin+u.pathname.replace(/\/+$/,'');}
    catch (_) {return value.trim().replace(/\/+$/,'');}
  }
  function sameEndpoint() {
    const saved = editingProvider();
    return Boolean(saved && protocol.value===saved.protocol && normalized(base.value)===normalized(saved.base_url));
  }
  function parseModels() {
    return [...new Set(models.value.split(/[\n,，;；]+/).map(x=>x.trim()).filter(Boolean))];
  }
  function providerInitial(name) {
    const cleaned = name.trim().replace(/^[^\p{L}\p{N}]+/u,'');
    return Array.from(cleaned || name.trim() || '+')[0].toUpperCase();
  }
  function setBatchEditor(open) {
    byId('batch-model-editor').hidden = !open;
    const button = byId('toggle-batch-models');
    button.setAttribute('aria-expanded',String(open));
    button.querySelector('span').textContent = open ? '收起批量编辑' : '批量编辑';
    button.querySelector('use').setAttribute('href',open ? '#icon-close' : '#icon-plus');
  }
  function renderModelRows() {
    const ids = parseModels();
    const signature = JSON.stringify([ids,editing,catalog.active,working]);
    if (signature === modelRowsKey) return;
    modelRowsKey = signature;
    const list = byId('configured-model-list');
    list.replaceChildren();
    byId('configured-model-empty').hidden = Boolean(ids.length);
    for (const id of ids) {
      const row = el('div','configured-model-row');
      const svg = document.createElementNS('http://www.w3.org/2000/svg','svg');
      svg.setAttribute('class','ui-icon');
      svg.setAttribute('aria-hidden','true');
      const use = document.createElementNS('http://www.w3.org/2000/svg','use');
      use.setAttribute('href','#icon-chat');
      svg.append(use);
      const name = el('span','configured-model-name',id);
      name.title = id;
      row.append(svg,name);
      if (catalog.active?.provider_id === editing && catalog.active?.model === id)
        row.append(el('span','configured-model-active','当前模型'));
      const remove = el('button','remove-configured-model');
      remove.type = 'button';
      remove.title = '移除 '+id;
      remove.setAttribute('aria-label','移除模型 '+id);
      remove.disabled = working;
      const cross = svg.cloneNode(true);
      cross.querySelector('use').setAttribute('href','#icon-close');
      remove.append(cross);
      remove.addEventListener('click',() => {
        if (working) return;
        models.value = parseModels().filter(value=>value!==id).join('\n');
        dirty = true;
        if (!parseModels().length) setBatchEditor(true);
        message('');
        updateFields();
      });
      row.append(remove);
      list.append(row);
    }
  }
  function updateFields() {
    const saved = editingProvider();
    const available = Boolean(saved?.has_api_key && sameEndpoint());
    const anthropic = protocol.value==='anthropic';
    byId('base-url-hint').textContent = anthropic ? '填写基础地址，不包含 /v1/messages。' :
      '填写 API 基础地址，例如 http://127.0.0.1:3425/v1，不包含 /chat/completions。';
    byId('keep-key-row').hidden = !available;
    if (!available) keep.checked=false;
    byId('key-badge').textContent=available?'已有密钥':'';
    keep.disabled=working||Boolean(key.value);
    key.placeholder=available&&keep.checked?'留空保留现有密钥':'输入 API Key';
    let loopback=false;
    try {loopback=['localhost','127.0.0.1','[::1]'].includes(new URL(base.value).hostname);} catch (_) {}
    byId('model-key-hint').textContent=!anthropic&&loopback?
      '本机 OpenAI 兼容服务可以留空。':'远程服务或 Anthropic 协议需要 API Key。更换地址后请重新填写。';
    if (base.value.startsWith('http://')&&!loopback) byId('model-key-hint').textContent+=' 当前使用非加密 HTTP。';
    key.required=(anthropic||!loopback)&&!(available&&keep.checked);
    byId('model-count').textContent=parseModels().length+' 个';
    byId('settings-save-status').textContent=dirty?'有未保存的修改':'保存后即生效，无需重启';
    byId('settings-dirty-dot').classList.toggle('unsaved',dirty);
    renderModelRows();
    byId('test-model-settings').disabled=working||!parseModels().length;
  }
  function hideKey() {
    key.type='password';
    toggle.textContent='显示';
    toggle.setAttribute('aria-label','显示 API Key');
    toggle.setAttribute('aria-pressed','false');
  }
  function setWorking(value) {
    working=value;
    for(const id of ['provider-name','model-provider','model-base-url','model-id','model-api-key',
      'toggle-model-key','add-provider','close-model-settings','delete-provider','discover-models','save-model-settings','toggle-batch-models'])
      byId(id).disabled=value;
    byId('provider-list').querySelectorAll('button').forEach(b=>b.disabled=value);
    byId('import-discovered').disabled=value||!selected.size;
    byId('select-discovered').disabled=value;
    byId('cancel-discovery').disabled=value;
    byId('discovery-search').disabled=value;
    byId('discovery-list').querySelectorAll('input').forEach(b=>b.disabled=value);
    updateFields();
  }
  function closeDiscovery() {
    byId('discovery-panel').hidden=true;
    discovered=[];
    selected.clear();
    byId('discovery-list').replaceChildren();
  }
  function renderProviders() {
    const list=byId('provider-list');
    list.replaceChildren();
    byId('provider-empty').hidden=Boolean(catalog.providers.length);
    byId('provider-count').textContent=String(catalog.providers.length);
    for(const p of catalog.providers) {
      const button=el('button','provider-item'+(p.id===editing?' selected':''));
      button.type='button';
      button.title=p.name;
      button.setAttribute('aria-label','编辑供应商：'+p.name);
      button.setAttribute('aria-pressed',String(p.id===editing));
      const content=el('span','provider-item-content');
      content.append(el('strong',null,p.name),el('small',null,p.models.length+' 个模型 · '+(p.protocol==='openai'?'OpenAI':'Anthropic')));
      button.append(el('span','provider-avatar',providerInitial(p.name)),content);
      if(activeProvider()?.id===p.id){
        const dot=el('span','provider-live-dot');
        dot.title='当前聊天使用的供应商';
        dot.setAttribute('aria-label','使用中');
        button.append(dot);
      }
      button.disabled=working;
      button.addEventListener('click',()=>{if(!working&&canDiscard()) edit(p.id);});
      list.append(button);
    }
  }
  function edit(pid) {
    editing=pid;
    const p=editingProvider();
    providerName.value=p?.name||'';
    protocol.value=p?.protocol||'openai';
    base.value=p?.base_url||defaults[protocol.value];
    models.value=(p?.models||[]).join('\n');
    key.value='';
    keep.checked=Boolean(p?.has_api_key);
    hideKey();
    closeDiscovery();
    dirty=false;
    setBatchEditor(!p || !p.models.length);
    byId('editor-provider-icon').textContent=p?providerInitial(p.name):'+';
    byId('provider-active-badge').hidden=!(p&&activeProvider()?.id===p.id);
    byId('provider-editor-title').textContent=p?.name||'添加供应商';
    byId('provider-editor-subtitle').textContent=p?'编辑接口与模型列表':'添加一个供应商，再批量导入模型。';
    byId('delete-provider').hidden=!p;
    message('');
    renderProviders();
    updateFields();
    dialog.querySelector('.settings-content').scrollTop=0;
  }
  function canDiscard() {return !dirty || window.confirm('当前修改还未保存，确定放弃这些修改吗？');}
  async function open() {
    if(dialog.open)return;
    setMenu(false);
    if(typeof setDrawer==='function')setDrawer(false);
    dialog.showModal();
    edit(null);
    setWorking(true);
    const ok=await loadCatalog();
    edit(activeProvider()?.id||catalog.providers[0]?.id||null);
    if(!ok)message(loadError,'error');
    setWorking(false);
  }
  byId('open-model-settings').addEventListener('click',open);
  if (window.location.hash === '#settings') open();
  byId('manage-models').addEventListener('click',open);
  byId('add-provider').addEventListener('click',()=>{if(!working&&canDiscard())edit(null);});
  byId('toggle-batch-models').addEventListener('click',()=>{
    const open=byId('batch-model-editor').hidden;
    setBatchEditor(open);
    if(open)models.focus();
  });
  byId('close-model-settings').addEventListener('click',()=>{if(!working&&canDiscard())dialog.close();});
  dialog.addEventListener('cancel',event=>{if(working||!canDiscard())event.preventDefault();});
  dialog.addEventListener('close',()=>{key.value='';hideKey();dirty=false;});
  form.addEventListener('input',event=>{if(event.target.closest('#discovery-panel'))return;dirty=true;message('');updateFields();});
  protocol.addEventListener('change',()=>{
    base.value=defaults[protocol.value];
    key.value='';keep.checked=false;
    hideKey();closeDiscovery();updateFields();
  });
  base.addEventListener('input',closeDiscovery);
  key.addEventListener('input',()=>{if(key.value)keep.checked=false;updateFields();});
  keep.addEventListener('change',updateFields);
  toggle.addEventListener('click',()=>{
    const reveal=key.type==='password';
    key.type=reveal?'text':'password';
    toggle.textContent=reveal?'隐藏':'显示';
    toggle.setAttribute('aria-label',reveal?'隐藏 API Key':'显示 API Key');
    toggle.setAttribute('aria-pressed',String(reveal));
  });
  function payload() {
    return {provider_id:editing,name:providerName.value.trim(),protocol:protocol.value,base_url:base.value.trim(),
      models:parseModels(),api_key:key.value||null,keep_api_key:Boolean(!key.value&&keep.checked&&sameEndpoint())};
  }
  async function save() {
    if(working||!form.reportValidity())return;
    const body=payload();
    if(!body.models.length){message('至少添加一个模型 ID。','error');setBatchEditor(true);models.focus();return;}
    const previous=new Set(catalog.providers.map(p=>p.id));
    setWorking(true);message('正在保存供应商…','pending');
    try{
      const data=await request(path+'/provider',jsonOptions('PUT',body));
      const id=editing||data.providers.find(p=>!previous.has(p.id))?.id;
      applyCatalog(data);
      edit(id);
      message('供应商已保存，可以在聊天框切换其中的模型。');
    }catch(error){message(error.message,'error');}
    finally{setWorking(false);}
  }
  form.addEventListener('submit',event=>{event.preventDefault();save();});
  byId('delete-provider').addEventListener('click',async()=>{
    const p=editingProvider();
    if(working||!p||!window.confirm('确定删除供应商「'+p.name+'」及其 '+p.models.length+' 个模型？历史会话不会删除。'))return;
    setWorking(true);
    try{
      applyCatalog(await request(path+'/provider/'+encodeURIComponent(p.id),{method:'DELETE'}));
      edit(activeProvider()?.id||catalog.providers[0]?.id||null);
      message('已删除供应商。');
    }catch(error){message(error.message,'error');}
    finally{setWorking(false);}
  });
  byId('test-model-settings').addEventListener('click',async()=>{
    if(working||!form.reportValidity())return;
    const body=payload();
    if(!body.models.length){message('请先添加模型 ID。','error');return;}
    setWorking(true);message('正在测试 '+body.models[0]+' 的连接和工具调用能力…','pending');
    try{
      const result=await request(path+'/test',jsonOptions('POST',body));
      message(result.tool_call_supported?'连接成功，首个模型正确返回了工具调用。':'模型已响应，但工具调用能力尚未验证。',result.tool_call_supported?'':'warning');
    }catch(error){message(error.message,'error');}
    finally{setWorking(false);}
  });
  function filtered() {
    const search=byId('discovery-search').value.toLowerCase().trim();
    return discovered.filter(model=>model.toLowerCase().includes(search));
  }
  function renderDiscovery() {
    const list=byId('discovery-list');
    list.replaceChildren();
    const items=filtered();
    if(!items.length)list.append(el('p','model-menu-empty','没有匹配的模型。'));
    for(const id of items) {
      const label=el('label');
      const check=el('input');
      check.type='checkbox';check.checked=selected.has(id);check.disabled=working;
      check.setAttribute('aria-label','导入 '+id);
      check.addEventListener('change',()=>{if(check.checked)selected.add(id);else selected.delete(id);updateImport();});
      label.append(check,el('span',null,id));list.append(label);
    }
    updateImport();
  }
  function updateImport(){
    byId('import-discovered').textContent='导入所选模型（'+selected.size+'）';
    byId('import-discovered').disabled=working||!selected.size;
    byId('select-discovered').textContent=filtered().length&&filtered().every(m=>selected.has(m))?'取消全选':'全选可见';
  }
  byId('discover-models').addEventListener('click',async()=>{
    if(working||!form.reportValidity())return;
    setWorking(true);message('正在获取供应商模型列表…','pending');
    try{
      const data=await request(path+'/discover',jsonOptions('POST',payload()));
      discovered=data.models||[];
      selected=new Set();
      byId('discovery-search').value='';
      byId('discovery-panel').hidden=false;
      renderDiscovery();
      message(discovered.length?'获取到 '+discovered.length+' 个模型，请勾选需要导入的模型。':'没有获取到模型，请手动填写。',discovered.length?'':'warning');
      byId('discovery-panel').scrollIntoView({block:'nearest'});
    }catch(error){message(error.message,'error');}
    finally{setWorking(false);}
  });
  byId('discovery-search').addEventListener('input',renderDiscovery);
  byId('select-discovered').addEventListener('click',()=>{
    const items=filtered();
    const remove=items.length&&items.every(m=>selected.has(m));
    for(const id of items){if(remove)selected.delete(id);else selected.add(id);}
    renderDiscovery();
  });
  byId('cancel-discovery').addEventListener('click',closeDiscovery);
  byId('import-discovered').addEventListener('click',()=>{
    const count=selected.size;
    const ids=[...new Set([...parseModels(),...selected])];
    if(ids.length>500){message('每个供应商最多保存 500 个模型。','error');return;}
    models.value=ids.join('\n');
    dirty=true;closeDiscovery();updateFields();
    message('已添加 '+count+' 个选中模型，请点击保存供应商。');
  });
  loadCatalog();
})();
