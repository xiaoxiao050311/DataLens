/* Provider-grouped model management and per-message model selection. */
(() => {
  const path = '/api/model-catalog';
  const form = byId('model-settings-form');
  const settingsContent = document.querySelector('.settings-content');
  const settingsScrollRoot = document.querySelector('.settings-main') || settingsContent;
  function resetSettingsScroll() {
    if (!settingsScrollRoot) return;
    settingsScrollRoot.scrollTop = 0;
    settingsScrollRoot.dispatchEvent(new Event('settings:scrollreset'));
  }
  const defaultProviderSelect = byId('default-provider-select');
  const defaultModelSelect = byId('default-model-select');
  const activateDefaultButton = byId('activate-default-model');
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
  let loading = true, loadError = '', editing = null, working = false, dirty = false, modelChoosing = false, catalogSeq = 0, catalogPending = 0;
  let discovered = [], selected = new Set(), modelRowsKey = '';
  window.modelSwitchInProgress = false;
  function syncSwitchLock() { window.modelSwitchInProgress = modelChoosing || catalogPending > 0; }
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
    const locked = Boolean(busy || window.modelSwitchInProgress || catalogPending > 0);
    if (trigger) trigger.disabled = locked;
    const send = byId('send');
    if (send) send.disabled = locked;
    if (menu && trigger) menu.querySelectorAll('.model-menu-item').forEach(b => b.disabled = trigger.disabled);
  }
  window.refreshModelControls = refreshControls;
  function renderMenu() {
    const list = byId('model-menu-list');
    if (!list) return;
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
    const currentName = byId('current-model-name');
    if (currentName) currentName.textContent = configured ? catalog.active.model : '选择模型';
    if (trigger) {
      trigger.title = configured ? provider.name+' · '+catalog.active.model : '配置或选择模型';
      const dot = trigger.querySelector('.model-dot');
      if (dot) dot.className = 'model-dot ' + (configured ? 'configured' : 'unconfigured');
    }
    const statusDot = byId('settings-nav-status');
    if (statusDot) statusDot.className = 'model-dot ' + (configured ? 'configured' : 'unconfigured');
    renderDefaultModelControls();
    if (form) {
      renderProviders();
      const badge = byId('provider-active-badge');
      const current = editingProvider();
      if (badge) badge.hidden = !(current && activeProvider()?.id === current.id);
    }
    renderMenu();
  }
  function applyWriteCatalog(data) {
    catalogSeq += 1;
    applyCatalog(data);
  }
  function updateSettingsSummary() {
    const runtime = byId('settings-runtime-status');
    if (runtime) runtime.textContent = loading ? '连接中' : loadError ? '连接失败' : '已连接';
    const providerTotal = byId('settings-provider-total');
    if (providerTotal) providerTotal.textContent = String(catalog.providers.length);
    const modelTotal = byId('settings-model-total');
    if (modelTotal) modelTotal.textContent = String(catalog.providers.reduce((sum,p)=>sum+p.models.length,0));
    const active = activeProvider();
    const activeText = active && catalog.active ? active.name+' · '+catalog.active.model : '未设置';
    const activeModel = byId('settings-active-model');
    if (activeModel) activeModel.textContent = activeText;
    const current = byId('default-model-current');
    if (current) current.textContent = activeText;
  }
  function renderDefaultModels() {
    if (!defaultProviderSelect || !defaultModelSelect) return;
    const provider = catalog.providers.find(p=>p.id===defaultProviderSelect.value);
    const previousModel = defaultModelSelect.value;
    defaultModelSelect.replaceChildren();
    if (!provider || !provider.models.length) {
      defaultModelSelect.append(el('option',null,'暂无可用模型'));
      defaultModelSelect.disabled = true;
      if (activateDefaultButton) activateDefaultButton.disabled = true;
      return;
    }
    for (const model of provider.models) defaultModelSelect.append(el('option',null,model));
    const preferred = provider.models.includes(previousModel) ? previousModel :
      catalog.active?.provider_id===provider.id ? catalog.active.model : provider.models[0];
    defaultModelSelect.value = provider.models.includes(preferred) ? preferred : provider.models[0];
    defaultModelSelect.disabled = working;
    if (activateDefaultButton)
      activateDefaultButton.disabled = working || activeMatch(provider,defaultModelSelect.value);
  }
  function renderDefaultModelControls() {
    if (!defaultProviderSelect) { updateSettingsSummary(); return; }
    const previous = defaultProviderSelect.value;
    defaultProviderSelect.replaceChildren();
    for (const provider of catalog.providers) {
      const option = el('option',null,provider.name);
      option.value = provider.id;
      defaultProviderSelect.append(option);
    }
    const selected = catalog.providers.some(p=>p.id===previous) ? previous :
      catalog.active?.provider_id || catalog.providers[0]?.id || '';
    defaultProviderSelect.value = selected;
    defaultProviderSelect.disabled = working || !catalog.providers.length;
    renderDefaultModels();
    updateSettingsSummary();
  }
  async function loadCatalog(preserveDirtyForm = false) {
    const seq = ++catalogSeq;
    loading = true;
    catalogPending += 1;
    syncSwitchLock();
    if (!form) catalog = {providers:[], active:null};
    refreshControls();
    renderMenu();
    updateSettingsSummary();
    try {
      const data = await request(path,{cache:'no-store'});
      if (seq !== catalogSeq) return true;
      applyCatalog(data);
      if (form && (!preserveDirtyForm || !dirty)) {
        edit(activeProvider()?.id || catalog.providers[0]?.id || null);
      }
      return true;
    } catch(error) {
      if (seq !== catalogSeq) return false;
      loading = false;
      loadError = error.message;
      if (!form) {
        catalog = {providers:[], active:null};
        const statusDot = byId('settings-nav-status');
        if (statusDot) statusDot.className = 'model-dot';
        const currentName = byId('current-model-name');
        if (currentName) currentName.textContent = '选择模型';
        if (trigger) {
          trigger.title = '配置或选择模型';
          const dot = trigger.querySelector('.model-dot');
          if (dot) dot.className = 'model-dot';
        }
      }
      renderMenu();
      updateSettingsSummary();
      if (form && (!preserveDirtyForm || !dirty)) edit(null);
      return false;
    } finally {
      catalogPending = Math.max(0, catalogPending - 1);
      syncSwitchLock();
      refreshControls();
    }
  }
  function setMenu(open) {
    if (!menu || !trigger) return;
    menu.hidden = !open;
    trigger.setAttribute('aria-expanded',String(open));
    if (open) {
      renderMenu();
      if (loadError) loadCatalog();
    }
  }
  async function choose(p, model) {
    if (!trigger || window.modelSwitchInProgress || trigger.disabled) return;
    if (activeMatch(p,model)) {setMenu(false);return;}
    modelChoosing = true;
    syncSwitchLock();
    refreshControls();
    try {
      applyWriteCatalog(await request(path+'/active',jsonOptions('PUT',{provider_id:p.id,model})));
      setMenu(false);
      byId('question').focus();
    } catch(error) {
      loadError = error.message;
      renderMenu();
    } finally {
      modelChoosing = false;
      syncSwitchLock();
      refreshControls();
    }
  }
  if (trigger && menu) {
    trigger.addEventListener('click',() => setMenu(menu.hidden));
    document.addEventListener('pointerdown',event => {
      if (!menu.hidden && !event.target.closest('.model-picker')) setMenu(false);
    });
    document.addEventListener('keydown',event => {
      if (event.key === 'Escape' && !menu.hidden) { setMenu(false); trigger.focus(); }
    });
  }

  if (!form) {
    loadCatalog();
    window.addEventListener('pageshow', (event) => { if (event.persisted) loadCatalog(true); });
    return;
  }

  function message(text,style='') {
    feedback.textContent = text;
    feedback.className = 'settings-feedback' + (style?' '+style:'');
    feedback.hidden = !text;
  }
  function defaultMessage(text,style='') {
    const node=byId('default-model-feedback');
    if(!node)return;
    node.textContent=text;
    node.className='settings-feedback'+(style?' '+style:'');
    node.hidden=!text;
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
      'toggle-model-key','add-provider','delete-provider','discover-models','save-model-settings','toggle-batch-models',
      'default-provider-select','default-model-select','activate-default-model']) {
      const control=byId(id);
      if(control) control.disabled=value;
    }
    byId('provider-list').querySelectorAll('button').forEach(b=>b.disabled=value);
    byId('import-discovered').disabled=value||!selected.size;
    byId('select-discovered').disabled=value;
    byId('cancel-discovery').disabled=value;
    byId('discovery-search').disabled=value;
    byId('discovery-list').querySelectorAll('input').forEach(b=>b.disabled=value);
    if (defaultProviderSelect) defaultProviderSelect.disabled=value||!catalog.providers.length;
    updateFields();
    renderDefaultModels();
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
      button.addEventListener('click',()=>{if(!working&&canDiscard()){edit(p.id);resetSettingsScroll();}});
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
  }
  function canDiscard() {return !dirty || window.confirm('当前修改还未保存，确定放弃这些修改吗？');}
  byId('add-provider').addEventListener('click',()=>{if(!working&&canDiscard()){edit(null);resetSettingsScroll();}});
  byId('toggle-batch-models').addEventListener('click',()=>{
    const open=byId('batch-model-editor').hidden;
    setBatchEditor(open);
    if(open)models.focus();
  });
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
      applyWriteCatalog(data);
      edit(id);
      message('供应商已保存，可以在聊天框切换其中的模型。');
    }catch(error){message(error.message,'error');}
    finally{setWorking(false);}
  }
  form.addEventListener('submit',event=>{event.preventDefault();save();});
  if (defaultProviderSelect) defaultProviderSelect.addEventListener('change',()=>{defaultMessage('');renderDefaultModels();});
  if (defaultModelSelect) defaultModelSelect.addEventListener('change',()=>renderDefaultModels());
  if (activateDefaultButton) activateDefaultButton.addEventListener('click',async()=>{
    if(working)return;
    const provider=catalog.providers.find(p=>p.id===defaultProviderSelect.value);
    const model=defaultModelSelect.value;
    if(!provider||!model)return;
    setWorking(true);
    defaultMessage('正在更新默认模型…','pending');
    try {
      applyWriteCatalog(await request(path+'/active',jsonOptions('PUT',{provider_id:provider.id,model})));
      defaultMessage('默认模型已更新。','success');
    } catch(error) {
      defaultMessage(error.message,'error');
    } finally {
      setWorking(false);
    }
  });
  byId('delete-provider').addEventListener('click',async()=>{
    const p=editingProvider();
    if(working||!p)return;
    const targetId=p.id;
    const ok = window.showConfirmDialog
      ? await window.showConfirmDialog({
          title:'删除供应商',
          message:'确定删除供应商「'+p.name+'」及其 '+p.models.length+' 个模型？历史会话不会删除。',
          confirmText:'确认删除',
          trigger:byId('delete-provider')
        })
      : window.confirm('确定删除供应商「'+p.name+'」及其 '+p.models.length+' 个模型？历史会话不会删除。');
    const current=editingProvider();
    if(!ok||working||!current||current.id!==targetId)return;
    setWorking(true);
    try{
      applyWriteCatalog(await request(path+'/provider/'+encodeURIComponent(current.id),{method:'DELETE'}));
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
  window.addEventListener('pageshow', (event) => { if (event.persisted && !dirty && !working) loadCatalog(true); });
})();
