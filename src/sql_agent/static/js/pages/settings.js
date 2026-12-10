import { jsonRequest, request } from '@core/api';
import { ModelCatalogStore } from '@core/model-catalog';
import { showConfirmDialog } from '@components/confirm-dialog';
import { createIcon } from '@components/icons';
import { mountPageShell } from '@components/page-shell';

const byId = (id) => document.getElementById(id);

function el(tag, className, text) {
  const node = document.createElement(tag);
  if (className) node.className = className;
  if (text !== undefined && text !== null) node.textContent = String(text);
  return node;
}

const DEFAULT_BASE_URLS = {
  openai: 'https://api.openai.com/v1',
  anthropic: 'https://api.anthropic.com',
};

const catalogStore = new ModelCatalogStore();

const state = {
  editing: null,
  working: false,
  dirty: false,
  discovered: [],
  selectedDiscovered: new Set(),
  modelRowsKey: '',
  activeTab: 'providers',
};

const pageShell = mountPageShell({
  activePage: 'settings',
  modelCatalogStore: catalogStore,
  hasUnsavedChanges: () => state.dirty,
  unsavedMessage: '当前供应商配置有未保存的修改，离开页面将丢失这些修改。确定离开吗？',
});

const form = byId('model-settings-form');
const defaultProviderSelect = byId('default-provider-select');
const defaultModelSelect = byId('default-model-select');
const activateDefaultBtn = byId('activate-default-model');
const providerNameInput = byId('provider-name');
const protocolSelect = byId('model-provider');
const baseUrlInput = byId('model-base-url');
const modelsInput = byId('model-id');
const apiKeyInput = byId('model-api-key');
const keepKeyCheckbox = byId('keep-model-key');
const feedbackEl = byId('model-settings-feedback');
const keyToggleBtn = byId('toggle-model-key');

function getCatalog() {
  return catalogStore.catalog || { providers: [], active: null };
}

function activeMatch(provider, model) {
  const active = getCatalog().active;
  return Boolean(active && active.provider_id === provider.id && active.model === model);
}

function activeProvider() {
  const catalog = getCatalog();
  return catalog.providers.find((p) => p.id === catalog.active?.provider_id) || null;
}

function editingProvider() {
  return getCatalog().providers.find((p) => p.id === state.editing) || null;
}

function setFeedback(targetEl, text, tone = '') {
  if (!targetEl) return;
  targetEl.textContent = text || '';
  targetEl.className = 'page-notice' + (tone ? ` is-${tone}` : '');
  targetEl.hidden = !text;
}

function showEditorMessage(text, tone = '') {
  setFeedback(feedbackEl, text, tone);
}

function showDefaultMessage(text, tone = '') {
  setFeedback(byId('default-model-feedback'), text, tone);
}

function normalizedUrl(value) {
  try {
    const u = new URL(value.trim());
    return u.origin + u.pathname.replace(/\/+$/, '');
  } catch (_) {
    return value.trim().replace(/\/+$/, '');
  }
}

function sameEndpoint() {
  const saved = editingProvider();
  return Boolean(
    saved
    && protocolSelect.value === saved.protocol
    && normalizedUrl(baseUrlInput.value) === normalizedUrl(saved.base_url)
  );
}

function parseModels() {
  return [...new Set(modelsInput.value.split(/[\n,，;；]+/).map((x) => x.trim()).filter(Boolean))];
}

function providerInitial(name) {
  const cleaned = name.trim().replace(/^[^\p{L}\p{N}]+/u, '');
  return Array.from(cleaned || name.trim() || '+')[0].toUpperCase();
}

function setActiveTab(tab) {
  state.activeTab = tab === 'defaults' ? 'defaults' : 'providers';
  const isProviders = state.activeTab === 'providers';
  byId('settings-tab-providers').setAttribute('aria-selected', String(isProviders));
  byId('settings-tab-providers').classList.toggle('is-active', isProviders);
  byId('settings-tab-defaults').setAttribute('aria-selected', String(!isProviders));
  byId('settings-tab-defaults').classList.toggle('is-active', !isProviders);
  byId('providers-section').hidden = !isProviders;
  byId('defaults-runtime-panel').hidden = isProviders;
}

function setBatchEditor(open) {
  byId('batch-model-editor').hidden = !open;
  const button = byId('toggle-batch-models');
  button.setAttribute('aria-expanded', String(open));
  button.querySelector('span').textContent = open ? '收起批量编辑' : '批量编辑';
  button.querySelector('use')?.setAttribute(
    'href',
    `/static/icons/sprite.svg?v=2.0.0#${open ? 'icon-close' : 'icon-plus'}`
  );
}

function hideKey() {
  apiKeyInput.type = 'password';
  keyToggleBtn.textContent = '显示';
  keyToggleBtn.setAttribute('aria-label', '显示 API Key');
  keyToggleBtn.setAttribute('aria-pressed', 'false');
}

function closeDiscovery() {
  byId('discovery-panel').hidden = true;
  state.discovered = [];
  state.selectedDiscovered.clear();
  byId('discovery-list').replaceChildren();
}

function renderModelRows() {
  const ids = parseModels();
  const catalog = getCatalog();
  const signature = JSON.stringify([ids, state.editing, catalog.active, state.working]);
  if (signature === state.modelRowsKey) return;
  state.modelRowsKey = signature;

  const list = byId('configured-model-list');
  list.replaceChildren();
  byId('configured-model-empty').hidden = Boolean(ids.length);

  for (const id of ids) {
    const row = el('div', 'configured-model-row');
    const name = el('span', 'configured-model-name', id);
    name.title = id;
    row.append(name);

    if (catalog.active?.provider_id === state.editing && catalog.active?.model === id) {
      row.append(el('span', 'configured-model-active', '当前模型'));
    }

    const remove = el('button', 'remove-configured-model');
    remove.type = 'button';
    remove.title = '移除 ' + id;
    remove.setAttribute('aria-label', '移除模型 ' + id);
    remove.disabled = state.working;
    remove.append(createIcon('close'));
    remove.addEventListener('click', () => {
      if (state.working) return;
      modelsInput.value = parseModels().filter((value) => value !== id).join('\n');
      state.dirty = true;
      if (!parseModels().length) setBatchEditor(true);
      showEditorMessage('');
      updateFields();
    });

    row.append(remove);
    list.append(row);
  }
}

function updateFields() {
  const saved = editingProvider();
  const available = Boolean(saved?.has_api_key && sameEndpoint());
  const anthropic = protocolSelect.value === 'anthropic';

  byId('base-url-hint').textContent = anthropic
    ? '填写基础地址，不包含 /v1/messages。'
    : '填写 API 基础地址，例如 http://127.0.0.1:3425/v1，不包含 /chat/completions。';

  byId('keep-key-row').hidden = !available;
  if (!available) keepKeyCheckbox.checked = false;
  byId('key-badge').hidden = !available;
  keepKeyCheckbox.disabled = state.working || Boolean(apiKeyInput.value);
  apiKeyInput.placeholder = available && keepKeyCheckbox.checked ? '留空保留现有密钥' : '输入 API Key';

  let loopback = false;
  try {
    loopback = ['localhost', '127.0.0.1', '[::1]'].includes(new URL(baseUrlInput.value).hostname);
  } catch (_) {
    /* ignore invalid URL while typing */
  }
  byId('model-key-hint').textContent = !anthropic && loopback
    ? '本机 OpenAI 兼容服务可以留空。'
    : '远程服务或 Anthropic 协议需要 API Key。更换地址后请重新填写。';
  if (baseUrlInput.value.startsWith('http://') && !loopback) {
    byId('model-key-hint').textContent += ' 当前使用非加密 HTTP。';
  }
  apiKeyInput.required = (anthropic || !loopback) && !(available && keepKeyCheckbox.checked);

  byId('model-count').textContent = parseModels().length + ' 个';
  byId('settings-save-status').textContent = state.dirty ? '有未保存的修改' : '保存后即生效，无需重启';
  byId('settings-dirty-dot').classList.toggle('unsaved', state.dirty);
  renderModelRows();
  byId('test-model-settings').disabled = state.working || !parseModels().length;
}

function updateSettingsSummary() {
  const catalog = getCatalog();
  const runtimeEl = byId('settings-runtime-status');
  if (runtimeEl) {
    runtimeEl.textContent = catalogStore.loading ? '连接中' : catalogStore.loadError ? '连接失败' : '已连接';
  }
  const providerTotal = byId('settings-provider-total');
  if (providerTotal) providerTotal.textContent = String(catalog.providers.length);
  const modelTotal = byId('settings-model-total');
  if (modelTotal) {
    modelTotal.textContent = String(catalog.providers.reduce((sum, p) => sum + p.models.length, 0));
  }
  const active = activeProvider();
  const configured = Boolean(active && catalog.active);
  const activeText = configured ? `${active.name} · ${catalog.active.model}` : '未设置';

  const activeModelEl = byId('settings-active-model');
  if (activeModelEl) {
    activeModelEl.textContent = activeText;
    activeModelEl.title = activeText;
  }
  const currentEl = byId('default-model-current');
  if (currentEl) {
    currentEl.textContent = activeText;
    currentEl.classList.toggle('is-set', configured);
  }
}

function renderDefaultModels() {
  const catalog = getCatalog();
  const provider = catalog.providers.find((p) => p.id === defaultProviderSelect.value);
  const previousModel = defaultModelSelect.value;
  defaultModelSelect.replaceChildren();

  if (!provider || !provider.models.length) {
    defaultModelSelect.append(el('option', '', '暂无可用模型'));
    defaultModelSelect.disabled = true;
    activateDefaultBtn.disabled = true;
    return;
  }

  for (const model of provider.models) {
    defaultModelSelect.append(el('option', '', model));
  }
  const preferred = provider.models.includes(previousModel)
    ? previousModel
    : catalog.active?.provider_id === provider.id
      ? catalog.active.model
      : provider.models[0];
  defaultModelSelect.value = provider.models.includes(preferred) ? preferred : provider.models[0];
  defaultModelSelect.disabled = state.working;
  activateDefaultBtn.disabled = state.working || activeMatch(provider, defaultModelSelect.value);
}

function renderDefaultModelControls() {
  const catalog = getCatalog();
  const previous = defaultProviderSelect.value;
  defaultProviderSelect.replaceChildren();

  for (const provider of catalog.providers) {
    const option = el('option', '', provider.name);
    option.value = provider.id;
    defaultProviderSelect.append(option);
  }

  const selected = catalog.providers.some((p) => p.id === previous)
    ? previous
    : catalog.active?.provider_id || catalog.providers[0]?.id || '';
  defaultProviderSelect.value = selected;
  defaultProviderSelect.disabled = state.working || !catalog.providers.length;
  renderDefaultModels();
  updateSettingsSummary();
}

function renderProviders() {
  const catalog = getCatalog();
  const list = byId('provider-list');
  list.replaceChildren();
  byId('provider-empty').hidden = Boolean(catalog.providers.length);
  byId('provider-count').textContent = String(catalog.providers.length);

  for (const p of catalog.providers) {
    const isEditing = p.id === state.editing;
    const button = el('button', 'provider-item' + (isEditing ? ' selected' : ''));
    button.type = 'button';
    button.title = p.name;
    button.setAttribute('aria-label', '编辑供应商：' + p.name);
    button.setAttribute('aria-pressed', String(isEditing));
    button.disabled = state.working;

    const content = el('span', 'provider-item-content');
    content.append(
      el('strong', '', p.name),
      el('small', '', `${p.models.length} 个模型 · ${p.protocol === 'openai' ? 'OpenAI' : 'Anthropic'}`)
    );
    button.append(el('span', 'provider-avatar', providerInitial(p.name)), content);

    if (activeProvider()?.id === p.id) {
      const dot = el('span', 'provider-live-dot');
      dot.title = '当前默认供应商';
      dot.setAttribute('aria-label', '使用中');
      button.append(dot);
    }

    button.addEventListener('click', () => {
      void switchEditingProvider(p.id, button);
    });
    list.append(button);
  }
}

function edit(pid) {
  state.editing = pid;
  const p = editingProvider();
  providerNameInput.value = p?.name || '';
  protocolSelect.value = p?.protocol || 'openai';
  baseUrlInput.value = p?.base_url || DEFAULT_BASE_URLS[protocolSelect.value];
  modelsInput.value = (p?.models || []).join('\n');
  apiKeyInput.value = '';
  keepKeyCheckbox.checked = Boolean(p?.has_api_key);
  hideKey();
  closeDiscovery();
  state.dirty = false;
  setBatchEditor(!p || !p.models.length);
  byId('editor-provider-icon').textContent = p ? providerInitial(p.name) : '+';
  byId('provider-active-badge').hidden = !(p && activeProvider()?.id === p.id);
  byId('provider-editor-title').textContent = p?.name || '添加供应商';
  byId('provider-editor-subtitle').textContent = p ? '编辑接口连接与可用模型列表' : '添加一个模型供应商并配置接口';
  byId('delete-provider').hidden = !p;
  showEditorMessage('');
  renderProviders();
  updateFields();
}

async function switchEditingProvider(nextId, trigger = null) {
  if (state.working) return;
  if (state.dirty) {
    const ok = await showConfirmDialog({
      title: '放弃未保存的修改？',
      message: '当前供应商配置有未保存的修改，切换后将丢失这些修改。确定继续吗？',
      confirmText: '放弃修改',
      danger: true,
      trigger,
    });
    if (!ok || state.working) return;
  }
  edit(nextId);
  const scrollRoot = document.querySelector('.page-scroll');
  if (scrollRoot) scrollRoot.scrollTop = 0;
}

function setWorking(value) {
  state.working = Boolean(value);
  pageShell.setBusy(state.working);
  for (const id of [
    'provider-name', 'model-provider', 'model-base-url', 'model-id', 'model-api-key',
    'toggle-model-key', 'add-provider', 'delete-provider', 'discover-models',
    'save-model-settings', 'toggle-batch-models', 'default-provider-select',
    'default-model-select', 'activate-default-model',
  ]) {
    const control = byId(id);
    if (control) control.disabled = state.working;
  }
  byId('provider-list').querySelectorAll('button').forEach((b) => { b.disabled = state.working; });
  byId('import-discovered').disabled = state.working || !state.selectedDiscovered.size;
  byId('select-discovered').disabled = state.working;
  byId('cancel-discovery').disabled = state.working;
  byId('discovery-search').disabled = state.working;
  byId('discovery-list').querySelectorAll('input').forEach((b) => { b.disabled = state.working; });
  defaultProviderSelect.disabled = state.working || !getCatalog().providers.length;
  updateFields();
  renderDefaultModels();
}

function applyWriteCatalog(data) {
  catalogStore.seq += 1;
  catalogStore.catalog = data || { providers: [], active: null };
  catalogStore.loadError = '';
  catalogStore.loading = false;
  catalogStore.notify();
}

function renderCatalogViews() {
  renderDefaultModelControls();
  renderProviders();
  const badge = byId('provider-active-badge');
  const current = editingProvider();
  if (badge) badge.hidden = !(current && activeProvider()?.id === current.id);
}

function payload() {
  return {
    provider_id: state.editing,
    name: providerNameInput.value.trim(),
    protocol: protocolSelect.value,
    base_url: baseUrlInput.value.trim(),
    models: parseModels(),
    api_key: apiKeyInput.value || null,
    keep_api_key: Boolean(!apiKeyInput.value && keepKeyCheckbox.checked && sameEndpoint()),
  };
}

async function saveProvider() {
  if (state.working || !form.reportValidity()) return;
  const body = payload();
  if (!body.models.length) {
    showEditorMessage('至少添加一个模型 ID。', 'error');
    setBatchEditor(true);
    modelsInput.focus();
    return;
  }
  const previousIds = new Set(getCatalog().providers.map((p) => p.id));
  setWorking(true);
  showEditorMessage('正在保存供应商…', 'pending');
  try {
    const data = await jsonRequest('/api/model-catalog/provider', 'PUT', body);
    const id = state.editing || data.providers.find((p) => !previousIds.has(p.id))?.id || null;
    applyWriteCatalog(data);
    edit(id);
    showEditorMessage('供应商已保存，可以在对话与评估中选用其中的模型。', 'success');
  } catch (error) {
    showEditorMessage(error.message, 'error');
  } finally {
    setWorking(false);
  }
}

function filteredDiscovered() {
  const search = byId('discovery-search').value.toLowerCase().trim();
  return state.discovered.filter((model) => model.toLowerCase().includes(search));
}

function updateDiscoveryButtons() {
  const items = filteredDiscovered();
  byId('import-discovered').textContent = `导入所选模型（${state.selectedDiscovered.size}）`;
  byId('import-discovered').disabled = state.working || !state.selectedDiscovered.size;
  byId('select-discovered').textContent = items.length && items.every((m) => state.selectedDiscovered.has(m))
    ? '取消全选'
    : '全选可见';
}

function renderDiscovery() {
  const list = byId('discovery-list');
  list.replaceChildren();
  const items = filteredDiscovered();
  if (!items.length) {
    list.append(el('p', 'form-hint', '没有匹配的模型。'));
  }
  for (const id of items) {
    const label = el('label', 'discovery-option');
    const check = el('input');
    check.type = 'checkbox';
    check.checked = state.selectedDiscovered.has(id);
    check.disabled = state.working;
    check.setAttribute('aria-label', '导入 ' + id);
    check.addEventListener('change', () => {
      if (check.checked) state.selectedDiscovered.add(id);
      else state.selectedDiscovered.delete(id);
      updateDiscoveryButtons();
    });
    label.append(check, el('span', '', id));
    list.append(label);
  }
  updateDiscoveryButtons();
}

// Event bindings
byId('settings-tab-providers').addEventListener('click', () => setActiveTab('providers'));
byId('settings-tab-defaults').addEventListener('click', () => setActiveTab('defaults'));

byId('add-provider').addEventListener('click', (event) => {
  void switchEditingProvider(null, event.currentTarget);
});

byId('toggle-batch-models').addEventListener('click', () => {
  const open = byId('batch-model-editor').hidden;
  setBatchEditor(open);
  if (open) modelsInput.focus();
});

form.addEventListener('input', (event) => {
  if (event.target.closest('#discovery-panel')) return;
  state.dirty = true;
  showEditorMessage('');
  updateFields();
});

protocolSelect.addEventListener('change', () => {
  baseUrlInput.value = DEFAULT_BASE_URLS[protocolSelect.value];
  apiKeyInput.value = '';
  keepKeyCheckbox.checked = false;
  state.dirty = true;
  hideKey();
  closeDiscovery();
  updateFields();
});

baseUrlInput.addEventListener('input', closeDiscovery);
apiKeyInput.addEventListener('input', () => {
  if (apiKeyInput.value) keepKeyCheckbox.checked = false;
  updateFields();
});
keepKeyCheckbox.addEventListener('change', updateFields);

keyToggleBtn.addEventListener('click', () => {
  const reveal = apiKeyInput.type === 'password';
  apiKeyInput.type = reveal ? 'text' : 'password';
  keyToggleBtn.textContent = reveal ? '隐藏' : '显示';
  keyToggleBtn.setAttribute('aria-label', reveal ? '隐藏 API Key' : '显示 API Key');
  keyToggleBtn.setAttribute('aria-pressed', String(reveal));
});

form.addEventListener('submit', (event) => {
  event.preventDefault();
  void saveProvider();
});

defaultProviderSelect.addEventListener('change', () => {
  showDefaultMessage('');
  renderDefaultModels();
});

defaultModelSelect.addEventListener('change', () => renderDefaultModels());

activateDefaultBtn.addEventListener('click', async () => {
  if (state.working) return;
  const provider = getCatalog().providers.find((p) => p.id === defaultProviderSelect.value);
  const model = defaultModelSelect.value;
  if (!provider || !model) return;
  setWorking(true);
  showDefaultMessage('正在更新默认模型…', 'pending');
  try {
    const data = await jsonRequest('/api/model-catalog/active', 'PUT', {
      provider_id: provider.id,
      model,
    });
    applyWriteCatalog(data);
    showDefaultMessage('默认模型已更新。', 'success');
  } catch (error) {
    showDefaultMessage(error.message, 'error');
  } finally {
    setWorking(false);
  }
});

byId('delete-provider').addEventListener('click', async () => {
  const p = editingProvider();
  if (state.working || !p) return;
  const targetId = p.id;
  const ok = await showConfirmDialog({
    title: '删除供应商',
    message: `确定删除供应商「${p.name}」及其 ${p.models.length} 个模型？历史会话不会删除。`,
    confirmText: '确认删除',
    danger: true,
    trigger: byId('delete-provider'),
  });
  const current = editingProvider();
  if (!ok || state.working || !current || current.id !== targetId) return;
  setWorking(true);
  try {
    const data = await request('/api/model-catalog/provider/' + encodeURIComponent(current.id), {
      method: 'DELETE',
    });
    applyWriteCatalog(data);
    edit(activeProvider()?.id || getCatalog().providers[0]?.id || null);
    showEditorMessage('已删除供应商。', 'success');
  } catch (error) {
    showEditorMessage(error.message, 'error');
  } finally {
    setWorking(false);
  }
});

byId('test-model-settings').addEventListener('click', async () => {
  if (state.working || !form.reportValidity()) return;
  const body = payload();
  if (!body.models.length) {
    showEditorMessage('请先添加模型 ID。', 'error');
    return;
  }
  setWorking(true);
  showEditorMessage(`正在测试 ${body.models[0]} 的连接和工具调用能力…`, 'pending');
  try {
    const result = await jsonRequest('/api/model-catalog/test', 'POST', body);
    showEditorMessage(
      result.tool_call_supported
        ? '连接成功，首个模型正确返回了工具调用。'
        : '模型已响应，但工具调用能力尚未验证。',
      result.tool_call_supported ? 'success' : 'warning'
    );
  } catch (error) {
    showEditorMessage(error.message, 'error');
  } finally {
    setWorking(false);
  }
});

byId('discover-models').addEventListener('click', async () => {
  if (state.working || !form.reportValidity()) return;
  setWorking(true);
  showEditorMessage('正在获取供应商模型列表…', 'pending');
  try {
    const data = await jsonRequest('/api/model-catalog/discover', 'POST', payload());
    state.discovered = data.models || [];
    state.selectedDiscovered = new Set();
    byId('discovery-search').value = '';
    byId('discovery-panel').hidden = false;
    renderDiscovery();
    showEditorMessage(
      state.discovered.length
        ? `获取到 ${state.discovered.length} 个模型，请勾选需要导入的模型。`
        : '没有获取到模型，请手动填写。',
      state.discovered.length ? 'info' : 'warning'
    );
    byId('discovery-panel').scrollIntoView({ block: 'nearest' });
  } catch (error) {
    showEditorMessage(error.message, 'error');
  } finally {
    setWorking(false);
  }
});

byId('discovery-search').addEventListener('input', renderDiscovery);

byId('select-discovered').addEventListener('click', () => {
  const items = filteredDiscovered();
  const remove = items.length && items.every((m) => state.selectedDiscovered.has(m));
  for (const id of items) {
    if (remove) state.selectedDiscovered.delete(id);
    else state.selectedDiscovered.add(id);
  }
  renderDiscovery();
});

byId('cancel-discovery').addEventListener('click', closeDiscovery);

byId('import-discovered').addEventListener('click', () => {
  const count = state.selectedDiscovered.size;
  const ids = [...new Set([...parseModels(), ...state.selectedDiscovered])];
  if (ids.length > 500) {
    showEditorMessage('每个供应商最多保存 500 个模型。', 'error');
    return;
  }
  modelsInput.value = ids.join('\n');
  state.dirty = true;
  closeDiscovery();
  updateFields();
  showEditorMessage(`已添加 ${count} 个选中模型，请点击保存供应商。`, 'info');
});

catalogStore.subscribe(() => {
  renderCatalogViews();
});

async function initializeSettings() {
  const ok = await catalogStore.load();
  if (!state.dirty) {
    edit(ok ? (activeProvider()?.id || getCatalog().providers[0]?.id || null) : null);
  }
  renderCatalogViews();
  if (!ok && catalogStore.loadError) {
    showEditorMessage('加载模型目录失败：' + catalogStore.loadError, 'error');
  }
}

void initializeSettings();
