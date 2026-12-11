import { showFeedback } from '../components/feedback.js?v=2.0.0';
import { request as baseRequest } from '@core/api';
import { ModelCatalogStore } from '@core/model-catalog';
import { showConfirmDialog } from '@components/confirm-dialog';
import { createIcon } from '@components/icons';
import { mountPageShell } from '@components/page-shell';

import { createPageScope, createLeaveGuard } from '../core/spa-page-scope.js?v=2.0.0';

export function mountSettingsPage({ scope = createPageScope(), sharedShell = null } = {}) {
const document = scope.document;
const window = document.defaultView;
const request = (path, options = {}) => scope.run(next => baseRequest(path, next), options.method, options);
const jsonRequest = (path, method, body) => request(path, {method, headers: {'Content-Type': 'application/json'}, body: JSON.stringify(body)});
const fetch = scope.fetch;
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

const catalogStore = sharedShell?.modelCatalogStore || new ModelCatalogStore();

const state = {
  editing: null,
  working: false,
  workingButton: null,
  dirty: false,
  discovered: [],
  selectedDiscovered: new Set(),
  modelRowsKey: '',
  activeTab: 'providers',
  initialized: false,
  createReturnId: null,
  closingCreate: false,
};

const pageShell = sharedShell || mountPageShell({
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
  showFeedback(targetEl,text,tone || 'info');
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

function parseModelIds(value) {
  return [...new Set(value.split(/[\n,，;；]+/).map((x) => x.trim()).filter(Boolean))];
}

function parseModels() { return parseModelIds(modelsInput.value); }

function providerInitial(name) {
  const cleaned = name.trim().replace(/^[^\p{L}\p{N}]+/u, '');
  return Array.from(cleaned || name.trim() || '+')[0].toUpperCase();
}

function setActiveTab(tab) {
  if (state.working) return;
  hideKey();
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
  const dialog = byId('batch-model-editor');
  const button = byId('toggle-batch-models');
  if (open && !dialog.open && !state.working) {
    byId('batch-model-input').value = modelsInput.value;
    byId('batch-model-error').hidden = true;
    updateBatchCount();
    dialog.showModal();
    button.setAttribute('aria-expanded','true');
    byId('batch-model-input').focus();
  } else if (!open && dialog.open) {
    dialog.close();
    button.setAttribute('aria-expanded','false');
    button.focus();
  }
}

function updateBatchCount() {
  const count = parseModelIds(byId('batch-model-input').value).length;
  byId('batch-model-count').textContent = count + ' 个模型';
  byId('apply-batch').disabled = count > 500;
  byId('batch-model-error').hidden = count <= 500;
  byId('batch-model-error').textContent = count > 500 ? '每个供应商最多保存 500 个模型。' : '';
}

function applyBatch() {
  if (state.working) return;
  const ids = parseModelIds(byId('batch-model-input').value);
  if (ids.length > 500) return;
  const next = ids.join('\n');
  if (next !== parseModels().join('\n')) {
    modelsInput.value = next;
    state.dirty = true;
    showEditorMessage('');
    updateFields();
  }
  setBatchEditor(false);
}

function hideKey() {
  apiKeyInput.type = 'password';
  keyToggleBtn.textContent = '显示';
  keyToggleBtn.setAttribute('aria-label', '显示 API Key');
  keyToggleBtn.setAttribute('aria-pressed', 'false');
}

function closeDiscovery() {
  const dialog = byId('discovery-panel');
  if (dialog.open) { dialog.close(); byId('discover-models').focus(); }
  byId('discovery-error').hidden = true;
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
    const modelIcon = createIcon('code'); modelIcon.setAttribute('aria-hidden','true');
    row.append(modelIcon, name);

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
      const position = ids.indexOf(id);
      modelsInput.value = parseModels().filter((value) => value !== id).join('\n');
      state.dirty = true;
      showEditorMessage('');
      updateFields();
      const buttons = list.querySelectorAll('.remove-configured-model');
      (buttons[Math.min(position, buttons.length - 1)] || byId('toggle-batch-models'))?.focus({preventScroll:true});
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
    ? '不含 /v1/messages。'
    : '不含 /chat/completions。';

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
    ? '本地兼容接口可留空。'
    : '远程或 Anthropic 接口需要密钥；更换地址后重新填写。';
  if (baseUrlInput.value.startsWith('http://') && !loopback) {
    byId('model-key-hint').textContent += ' 当前使用非加密 HTTP。';
  }
  apiKeyInput.required = (anthropic || !loopback) && !(available && keepKeyCheckbox.checked);

  byId('model-count').textContent = parseModels().length + ' 个';
  byId('settings-save-status').textContent = state.dirty ? '未保存' : '已保存';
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
  setBatchEditor(false);
  byId('editor-provider-icon').textContent = p ? providerInitial(p.name) : '+';
  byId('provider-active-badge').hidden = !(p && activeProvider()?.id === p.id);
  byId('provider-editor-title').textContent = p?.name || '添加供应商';
  byId('provider-editor-subtitle').textContent = p ? '编辑接口连接与可用模型列表' : '添加一个模型供应商并配置接口';
  byId('delete-provider').hidden = !p;
  byId('provider-actions').hidden = !p;
  byId('provider-actions').open = false;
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
    if (!ok || state.working) return false;
  }
  edit(nextId);
  const scrollRoot = document.querySelector('.page-scroll');
  if (scrollRoot) scrollRoot.scrollTop = 0;
  return true;
}

async function openProviderCreate(trigger) {
  if (!state.initialized || state.working || byId('provider-create-dialog').open) return;
  const previous = state.editing;
  if (!await switchEditingProvider(null, trigger)) return;
  state.createReturnId = previous;
  byId('provider-create-slot').append(byId('settings-editor-pane'));
  byId('cancel-provider-create').hidden = false;
  byId('cancel-provider-create-footer').hidden = false;
  byId('provider-create-dialog').showModal();
  providerNameInput.focus();
}

function finishProviderCreate() {
  const dialog = byId('provider-create-dialog');
  if (!dialog.open) return;
  byId('settings-master-detail').append(byId('settings-editor-pane'));
  byId('cancel-provider-create').hidden = true;
  byId('cancel-provider-create-footer').hidden = true;
  dialog.close();
  state.createReturnId = null;
  if (!state.working) byId('add-provider').focus();
}

async function cancelProviderCreate(trigger) {
  if (state.working || state.closingCreate || !byId('provider-create-dialog').open) return;
  state.closingCreate = true;
  try {
    if (state.dirty && !await showConfirmDialog({title:'放弃未保存的修改？',message:'新供应商配置尚未保存。',confirmText:'放弃修改',danger:true,trigger})) return;
    const previous = state.createReturnId;
    edit(getCatalog().providers.some(p=>p.id===previous) ? previous : activeProvider()?.id || getCatalog().providers[0]?.id || null);
    finishProviderCreate();
  } finally { state.closingCreate = false; }
}

function setWorking(value, action = null) {
  if (state.workingButton) byId(state.workingButton)?.setAttribute('aria-busy','false');
  state.working = Boolean(value);
  state.workingButton = state.working ? action : null;
  if (state.workingButton) byId(state.workingButton)?.setAttribute('aria-busy','true');
  if (scope.active) pageShell.setBusy(state.working);
  for (const id of [
    'provider-name', 'model-provider', 'model-base-url', 'model-id', 'model-api-key',
    'toggle-model-key', 'add-provider', 'delete-provider', 'discover-models',
    'save-model-settings', 'toggle-batch-models', 'default-provider-select',
    'default-model-select', 'activate-default-model', 'settings-tab-providers', 'settings-tab-defaults', 'cancel-provider-create', 'cancel-provider-create-footer', 'close-discovery',
  ]) {
    const control = byId(id);
    if (control) control.disabled = state.working;
  }
  byId('add-provider').disabled = state.working || !state.initialized;
  byId('provider-list').querySelectorAll('button').forEach((b) => { b.disabled = state.working; });
  updateDiscoveryButtons();
  byId('cancel-discovery').disabled = state.working;
  byId('discovery-search').disabled = state.working;
  byId('discovery-list').querySelectorAll('input').forEach((b) => { b.disabled = state.working || b.dataset.configured === 'true'; });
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
  if (!state.initialized || state.working || !form.reportValidity()) return;
  const body = payload();
  if (!body.models.length) {
    showEditorMessage('至少添加一个模型 ID。', 'error');
    setBatchEditor(true);
    return;
  }
  if (body.models.length > 500) { showEditorMessage('每个供应商最多保存 500 个模型。','error'); return; }
  const wasCreating = byId('provider-create-dialog').open;
  const previousIds = new Set(getCatalog().providers.map((p) => p.id));
  setWorking(true, 'save-model-settings');
  showEditorMessage('正在保存供应商…', 'pending');
  try {
    const data = await jsonRequest('/api/model-catalog/provider', 'PUT', body);
    const id = state.editing || data.providers.find((p) => !previousIds.has(p.id))?.id || null;
    applyWriteCatalog(data);
    edit(id);
    if (wasCreating) finishProviderCreate();
    showEditorMessage('供应商已保存。', 'success');
  } catch (error) {
    showEditorMessage(error.message, 'error');
  } finally {
    setWorking(false);
    if (wasCreating && !byId('provider-create-dialog').open) byId('add-provider').focus();
  }
}

function filteredDiscovered() {
  const search = byId('discovery-search').value.toLowerCase().trim();
  const configured = new Set(parseModels());
  const matches = state.discovered.filter(model=>model.toLowerCase().includes(search));
  return [...matches.filter(id=>configured.has(id)),...matches.filter(id=>!configured.has(id))];
}

function updateDiscoveryButtons() {
  const configured = new Set(parseModels());
  const items = filteredDiscovered().filter(id=>!configured.has(id));
  byId('discovery-selection-count').textContent = '已选择 ' + state.selectedDiscovered.size + ' 个模型（共 ' + state.discovered.length + ' 个）';
  byId('select-discovered').disabled = state.working || !items.length;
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
  const configured = new Set(parseModels());
  for (const id of items) {
    const already = configured.has(id);
    const label = el('label', 'discovery-option');
    const check = el('input');
    check.type = 'checkbox';
    check.checked = already || state.selectedDiscovered.has(id);
    check.disabled = state.working || already;
    check.dataset.configured = String(already);
    check.value = id;
    check.setAttribute('aria-label', '导入 ' + id);
    check.addEventListener('change', () => {
      if (check.checked) state.selectedDiscovered.add(id);
      else state.selectedDiscovered.delete(id);
      updateDiscoveryButtons();
    });
    label.append(check, el('span', 'discovery-model-name', id), el('small','discovery-model-status',already?'已添加':''));
    list.append(label);
  }
  updateDiscoveryButtons();
}

// Event bindings
byId('settings-tab-providers').addEventListener('click', () => setActiveTab('providers'));
byId('settings-tab-defaults').addEventListener('click', () => setActiveTab('defaults'));

byId('add-provider').addEventListener('click', (event) => {
  void openProviderCreate(event.currentTarget);
});

byId('toggle-batch-models').addEventListener('click', () => {
  setBatchEditor(true);
});

for (const id of ['close-batch','cancel-batch']) byId(id).addEventListener('click',()=>setBatchEditor(false));
byId('batch-model-editor').addEventListener('cancel',event=>{event.preventDefault();setBatchEditor(false);});
byId('batch-model-input').addEventListener('input',updateBatchCount);
byId('apply-batch').addEventListener('click',applyBatch);
for (const id of ['cancel-provider-create','cancel-provider-create-footer']) byId(id).addEventListener('click',event=>void cancelProviderCreate(event.currentTarget));
byId('provider-create-dialog').addEventListener('cancel',event=>{event.preventDefault();void cancelProviderCreate(byId('cancel-provider-create'));});
document.addEventListener('click',event=>{const menu=byId('provider-actions');if(menu.open&&!menu.contains(event.target))menu.open=false;});
document.addEventListener('keydown',event=>{const menu=byId('provider-actions');if(event.key==='Escape'&&menu.open&&!document.querySelector('dialog[open]')){menu.open=false;menu.querySelector('summary').focus();}});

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
  setWorking(true, 'activate-default-model');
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
    trigger: byId('provider-actions').querySelector('summary'),
  });
  byId('provider-actions').open = false;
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
  if (!state.initialized || state.working || !form.reportValidity()) return;
  const body = payload();
  if (!body.models.length) {
    showEditorMessage('请先添加模型 ID。', 'error');
    return;
  }
  setWorking(true, 'test-model-settings');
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
  if (!state.initialized || state.working || !form.reportValidity()) return;
  setWorking(true, 'discover-models');
  showEditorMessage('正在获取供应商模型列表…', 'pending');
  try {
    const data = await jsonRequest('/api/model-catalog/discover', 'POST', payload());
    state.discovered = [...new Set(data.models || [])];
    state.selectedDiscovered = new Set();
    byId('discovery-search').value = '';
    byId('discovery-provider-label').textContent = providerNameInput.value.trim() || '当前供应商';
    byId('discovery-error').hidden = true;
    renderDiscovery();
    byId('discovery-panel').showModal();
    showEditorMessage('');

  } catch (error) {
    showEditorMessage(error.message, 'error');
  } finally {
    setWorking(false);
    if (byId('discovery-panel').open) byId('discovery-search').focus();
  }
});

byId('discovery-search').addEventListener('input', renderDiscovery);

byId('select-discovered').addEventListener('click', () => {
  const configured = new Set(parseModels());
  const items = filteredDiscovered().filter(id=>!configured.has(id));
  const remove = items.length && items.every((m) => state.selectedDiscovered.has(m));
  for (const id of items) {
    if (remove) state.selectedDiscovered.delete(id);
    else state.selectedDiscovered.add(id);
  }
  for (const check of byId('discovery-list').querySelectorAll('input[type="checkbox"]')) {
    if (check.dataset.configured !== 'true') check.checked = state.selectedDiscovered.has(check.value);
  }
  updateDiscoveryButtons();
});

for (const id of ['cancel-discovery','close-discovery']) byId(id).addEventListener('click',()=>{if(!state.working)closeDiscovery();});
byId('discovery-panel').addEventListener('cancel',event=>{event.preventDefault();if(!state.working)closeDiscovery();});

byId('import-discovered').addEventListener('click', () => {
  if (state.working || !state.selectedDiscovered.size) return;
  const count = state.selectedDiscovered.size;
  const ids = [...new Set([...parseModels(), ...state.selectedDiscovered])];
  if (ids.length > 500) {
    byId('discovery-error').textContent = '每个供应商最多保存 500 个模型。';
    byId('discovery-error').hidden = false;
    return;
  }
  modelsInput.value = ids.join('\n');
  state.dirty = true;
  closeDiscovery();
  updateFields();
  showEditorMessage(`已添加 ${count} 个模型，尚未保存。`, 'info');
});

const unsubscribeCatalog = catalogStore.subscribe(() => {
  if (scope.active) renderCatalogViews();
});

async function initializeSettings() {
  const ok = await catalogStore.load();
  if (scope.destroyed) return;
  if (!state.dirty) {
    edit(ok ? (activeProvider()?.id || getCatalog().providers[0]?.id || null) : null);
  }
  state.initialized = true;
  byId('add-provider').disabled = state.working;
  renderCatalogViews();
  if (!ok && catalogStore.loadError) {
    showEditorMessage('加载模型目录失败：' + catalogStore.loadError, 'error');
  }
}

const ready = initializeSettings();
const guard = createLeaveGuard({
  scope, busy: () => state.working || state.closingCreate, dirty: () => state.dirty,
  confirm: () => showConfirmDialog({title: '离开当前页面？',
    message: '当前供应商配置有未保存的修改，离开页面将丢失这些修改。确定离开吗？',
    confirmText: '放弃修改并离开', danger: true}),
});
return {
  ready, ...guard,
  activate() { scope.activate(); renderCatalogViews(); pageShell.setBusy(state.working); },
  deactivate() { scope.deactivate(); },
  destroy() {
    if (scope.destroyed) return;
    scope.destroy(); unsubscribeCatalog();
    apiKeyInput.value = ''; state.discovered = []; state.selectedDiscovered.clear();
    if (!sharedShell) pageShell.destroy();
  },
};
}
