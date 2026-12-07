/* Configure only the local server; secrets are never read back or stored in the browser. */
(() => {
  const dialog = byId('model-settings-dialog');
  const form = byId('model-settings-form');
  const provider = byId('model-provider');
  const base = byId('model-base-url');
  const model = byId('model-id');
  const key = byId('model-api-key');
  const keep = byId('keep-model-key');
  const feedback = byId('model-settings-feedback');
  const toggle = byId('toggle-model-key');
  const defaults = {openai:'https://api.openai.com/v1', anthropic:'https://api.anthropic.com'};
  const path = '/api/model-settings';
  let saved = null;
  let working = false;
  let ready = false;
  let previousProvider = 'openai';
  const controlIds = ['model-provider','model-base-url','model-id','model-api-key','keep-model-key',
                      'toggle-model-key','save-model-settings','test-model-settings'];
  function labelState(config) {
    const name = byId('current-model-name');
    const status = config?.configured ? 'configured' : 'unconfigured';
    name.textContent = config?.configured ? config.model : '配置模型';
    byId('current-model').title = config?.configured ? config.model + ' · 点击修改模型' : '尚未配置模型';
    for (const el of [byId('current-model').querySelector('.model-dot'),byId('settings-nav-status')]) {
      el.classList.remove('configured','unconfigured');
      el.classList.add(status);
    }
  }
  function message(text, style='') {
    feedback.textContent = text;
    feedback.className = 'settings-feedback' + (style ? ' ' + style : '');
    feedback.hidden = !text;
    if (text && dialog.open) feedback.scrollIntoView({block:'nearest'});
  }
  function setWorking(value) {
    working = value;
    controlIds.forEach(id => {byId(id).disabled = value || !ready;});
    byId('close-model-settings').disabled = value;
    byId('reset-model-settings').disabled = value || (ready && saved?.source !== 'local');
  }
  function normalizeForCompare(value) {
    try {
      const url = new URL(value.trim());
      return url.origin + url.pathname.replace(/\/+$/, '');
    } catch (_) { return value.trim().replace(/\/+$/, ''); }
  }
  function sameEndpoint() {
    return saved && provider.value === saved.provider && normalizeForCompare(base.value) === normalizeForCompare(saved.base_url);
  }
  function updateFields() {
    const anthropic = provider.value === 'anthropic';
    base.placeholder = defaults[provider.value];
    byId('base-url-hint').textContent = anthropic ? '填写接口基础地址，不包含 /v1/messages。' : '填写接口基础地址，例如本机路由 http://127.0.0.1:3425/v1，不包含 /chat/completions。';
    const available = Boolean(saved?.has_api_key && sameEndpoint());
    byId('keep-key-row').hidden = !available;
    if (!available) keep.checked = false;
    byId('key-badge').textContent = available ? '已有密钥' : '';
    keep.disabled = working || !ready || Boolean(key.value);
    key.placeholder = available && keep.checked ? '留空保留现有密钥' : '输入 API Key';
    let loopback = false;
    try { loopback = ['localhost','127.0.0.1','[::1]'].includes(new URL(base.value).hostname); } catch (_) {}
    byId('model-key-hint').textContent = !anthropic && loopback ? '本机 OpenAI 兼容服务可以留空；取消沿用即可清除旧密钥。' :
      '远程服务或 Anthropic 协议需要有效的 API Key。更换地址或协议后请重新填写。';
    const insecure = base.value.trim().startsWith('http://') && !loopback;
    if (insecure) byId('model-key-hint').textContent += ' 当前使用非加密 HTTP，请确认网络和服务可信。';
    key.required = (anthropic || !loopback) && !(available && keep.checked);
  }
  function hideKey() {
    key.type = 'password';
    toggle.textContent = '显示';
    toggle.setAttribute('aria-label','显示 API Key');
    toggle.setAttribute('aria-pressed','false');
  }
  function apply(config) {
    saved = config;
    ready = true;
    provider.value = config.provider;
    previousProvider = provider.value;
    base.value = config.base_url;
    model.value = config.model;
    key.value = '';
    keep.checked = config.has_api_key;
    hideKey();
    byId('model-source-badge').textContent = config.source === 'local' ? '本地自定义配置' : '来自 .env';
    byId('model-source-description').textContent = config.configured ? '保存后应用于下一次分析，无需重启。' : '尚未完成配置，请填写模型参数。';
    labelState(config);
    updateFields();
  }
  function body() {
    const useSaved = !key.value && keep.checked && sameEndpoint();
    return {provider:provider.value,base_url:base.value.trim(),model:model.value.trim(),
            api_key:key.value || null,keep_api_key:Boolean(useSaved)};
  }
  async function open() {
    if (dialog.open) return;
    if (typeof setDrawer === 'function') setDrawer(false);
    message('');
    form.reset();
    key.value = '';
    hideKey();
    ready = false;
    saved = null;
    dialog.showModal();
    byId('model-source-badge').textContent = '正在读取配置';
    byId('model-source-description').textContent = '';
    setWorking(true);
    try {
      apply(await request(path,{cache:'no-store'}));
    } catch (error) {
      byId('model-source-badge').textContent = '读取失败';
      message(error.message + ' 可尝试恢复 .env。','error');
    } finally {
      setWorking(false);
      updateFields();
    }
  }
  function close() { if (!working) dialog.close(); }
  byId('open-model-settings').addEventListener('click',open);
  byId('current-model').addEventListener('click',open);
  byId('close-model-settings').addEventListener('click',close);
  dialog.addEventListener('cancel',event => { if (working) event.preventDefault(); });
  dialog.addEventListener('close',() => { key.value = ''; hideKey(); });
  provider.addEventListener('change',() => {
    if (provider.value !== previousProvider) {
      base.value = defaults[provider.value];
      model.value = '';
      key.value = '';
      keep.checked = false;
      previousProvider = provider.value;
      hideKey();
    }
    message('');
    updateFields();
  });
  base.addEventListener('input',() => { message(''); updateFields(); });
  model.addEventListener('input',() => message(''));
  key.addEventListener('input',() => { if (key.value) keep.checked = false; message(''); updateFields(); });
  keep.addEventListener('change',() => { message(''); updateFields(); });
  toggle.addEventListener('click',() => {
    const reveal = key.type === 'password';
    key.type = reveal ? 'text' : 'password';
    toggle.textContent = reveal ? '隐藏' : '显示';
    toggle.setAttribute('aria-label',reveal ? '隐藏 API Key' : '显示 API Key');
    toggle.setAttribute('aria-pressed',String(reveal));
  });
  async function submit(test) {
    if (working || !ready || !form.reportValidity()) return;
    const payload = body();
    message(test ? '正在向模型发送最小工具调用测试…' : '正在保存配置…','pending');
    setWorking(true);
    try {
      const result = await request(path + (test ? '/test' : ''), {
        method:test ? 'POST' : 'PUT',headers:{'Content-Type':'application/json'},body:JSON.stringify(payload)
      });
      if (test) {
        message(result.tool_call_supported ? '连接成功，模型已正确返回工具调用。' :
          '模型已响应，但未验证工具调用能力；该模型可能无法完成 SQL 分析。',result.tool_call_supported ? '' : 'warning');
      } else {
        apply(result);
        message('配置已保存，下一次分析将使用该模型。');
      }
    } catch (error) {
      message(error.message,'error');
    } finally {
      setWorking(false);
      updateFields();
    }
  }
  form.addEventListener('submit',event => {event.preventDefault();submit(false);});
  byId('test-model-settings').addEventListener('click',() => submit(true));
  byId('reset-model-settings').addEventListener('click',async () => {
    if (working || !window.confirm('确定移除界面保存的模型配置，恢复原来的 .env 吗？')) return;
    setWorking(true);
    try {
      apply(await request(path,{method:'DELETE'}));
      message('已恢复 .env 配置。');
    } catch (error) { message(error.message,'error'); }
    finally { setWorking(false); updateFields(); }
  });
  request(path,{cache:'no-store'}).then(labelState).catch(() => labelState(null));
})();
