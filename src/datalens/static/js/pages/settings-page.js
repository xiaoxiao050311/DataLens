import { showFeedback } from '../components/feedback.js?v=2.0.5';
import { request as baseRequest } from '@core/api';
import { showConfirmDialog } from '@components/confirm-dialog';
import { createIcon } from '@components/icons';

import { createLeaveGuard } from '../core/spa-page-scope.js?v=2.0.2';

export function mountSettingsPage({ scope, sharedShell }) {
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

const catalogStore = sharedShell.modelCatalogStore;

const state = {
  editing: null,
  working: false,
  workingButton: null,
  dirty: false,
  discovered: [],
  remoteModels: null,
  selectedDiscovered: new Set(),
  probeResults: new Map(),
  probeProgress: null,
  probeController: null,
  discoveryController: null,
  modelRowsKey: '',
  initialized: false,
  createReturnId: null,
  closingCreate: false,
};

const pageShell = sharedShell;

const form = byId('model-settings-form');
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

function activeProvider() {
  const catalog = getCatalog();
  return catalog.providers.find((p) => p.id === catalog.active?.provider_id) || null;
}

function editingProvider() {
  return getCatalog().providers.find((p) => p.id === state.editing) || null;
}

function setFeedback(targetEl, text, tone = '') {
  const kind = tone || 'info';
  const card=targetEl.closest('dialog[open]')||targetEl.closest('#settings-editor-pane');
  showFeedback(targetEl, text, kind, {floating:false, card});
}

function showEditorMessage(text, tone = '') {
  setFeedback(feedbackEl, text, tone);
}

function showModelDraftChanges(added, removed) {
  showEditorMessage(`新增 ${added} 个，移除 ${removed} 个模型，尚未保存。`, 'info');
}

function showEditorToast(text, tone = 'warning') {
  const card=feedbackEl.closest('dialog[open]')||feedbackEl.closest('#settings-editor-pane');
  showFeedback(feedbackEl, text, tone, {transient:true, floating:false, card});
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

function setBatchEditor(open) {
  const dialog = byId('batch-model-editor');
  const button = byId('toggle-batch-models');
  if (open && state.working) return showEditorToast('当前模型操作正在处理中，请稍候');
  if (open && !dialog.open) {
    showEditorMessage('');
    byId('batch-model-input').value = modelsInput.value;
    showFeedback(byId('batch-model-error'), '');
    byId('batch-model-error').dataset.overLimit = 'false';
    updateBatchCount();
    dialog.showModal();
    button.setAttribute('aria-expanded','true');
    byId('batch-model-input').focus();
  } else if (!open && dialog.open) {
    showFeedback(byId('batch-model-error'), '');
    byId('batch-model-error').dataset.overLimit = 'false';
    dialog.close();
    button.setAttribute('aria-expanded','false');
    button.focus();
  }
}

function updateBatchCount() {
  const count = parseModelIds(byId('batch-model-input').value).length;
  byId('batch-model-count').textContent = count + ' 个模型';
  const error = byId('batch-model-error');
  const overLimit = count > 500;
  if (overLimit && error.dataset.overLimit !== 'true') {
    showFeedback(error, '每个供应商最多保存 500 个模型。', 'error', {transient:true});
  } else if (!overLimit) {
    showFeedback(error, '');
  }
  error.dataset.overLimit = String(overLimit);
}

function applyBatch() {
  if (state.working) return showEditorToast('当前模型操作正在处理中，请稍候');
  const ids = parseModelIds(byId('batch-model-input').value);
  if (ids.length > 500) return showFeedback(byId('batch-model-error'), '每个供应商最多保存 500 个模型', 'error', {transient:true, floating:true});
  const previous = parseModels();
  const next = ids.join('\n');
  if (next === previous.join('\n')) {
    setBatchEditor(false);
    showEditorMessage('模型列表没有变化', 'info');
    return;
  }

  const previousIds = new Set(previous);
  const nextIds = new Set(ids);
  const added = ids.filter(id => !previousIds.has(id)).length;
  const removed = previous.filter(id => !nextIds.has(id)).length;
  modelsInput.value = next;
  state.dirty = true;
  setBatchEditor(false);
  updateFields();
  if (added || removed) showModelDraftChanges(added, removed);
  else showEditorMessage('模型顺序已调整，尚未保存。', 'info');
}

function hideKey() {
  apiKeyInput.type = 'password';
  keyToggleBtn.textContent = '显示';
  keyToggleBtn.setAttribute('aria-label', '显示 API Key');
  keyToggleBtn.setAttribute('aria-pressed', 'false');
}

function syncDiscoveryRequest() {
  const button = byId('discover-models');
  button.disabled = false;
  button.setAttribute('aria-busy', String(state.workingButton === 'discover-models' || Boolean(state.discoveryController)));
}

function cancelDiscoveryRequest() {
  const controller = state.discoveryController;
  state.discoveryController = null;
  controller?.abort();
  syncDiscoveryRequest();
}

function closeDiscovery() {
  state.probeController?.abort();
  cancelDiscoveryRequest();
  const dialog = byId('discovery-panel');
  if (dialog.open) { dialog.close(); byId('discover-models').focus(); }
  showFeedback(byId('discovery-error'), '');
  state.discovered = [];
  state.remoteModels = null;
  state.selectedDiscovered.clear();
  state.probeResults.clear();
  state.probeProgress = null;
  clearProbeNotice();
  byId('discovery-list').replaceChildren();
}

// Display-only grouping. Never rewrite model IDs or the saved model order.
const modelFamilies = [
  ['Anthropic', /^(?:claude)(?:[-_. ]|$)/i],
  ['OpenAI', /^(?:gpt|chatgpt|codex|o[134]|text-embedding|dall-e|sora)(?:[-_. ]|$)/i],
  ['Google', /^(?:gemini|gemma)(?:[-_. ]|$)/i],
  ['DeepSeek', /^deepseek(?:[-_. ]|$)/i],
  ['xAI', /^grok(?:[-_. ]|$)/i],
  ['月之暗面', /^(?:kimi|moonshot)(?:[-_. ]|$)/i],
  ['智谱', /^(?:glm|chatglm)(?:[-_. ]|$)/i],
  ['阿里通义', /^(?:qwen\d*|qwq|qvq)(?:[-_. ]|$)/i],
  ['Meta', /^(?:llama|muse)(?:[-_. ]|\d|$)/i],
  ['Mistral AI', /^(?:mistral|mixtral|codestral|ministral)(?:[-_. ]|$)/i],
  ['NVIDIA', /^nemotron(?:[-_. ]|$)/i],
  ['小米', /^mimo(?:[-_. ]|$)/i],
  ['MiniMax', /^minimax(?:[-_. ]|$)/i],
  ['字节跳动', /^(?:doubao|seed)(?:[-_. ]|$)/i],
  ['百度', /^ernie(?:[-_. :]|$)/i],
  ['阶跃星辰', /^(?:stepfun|step)(?:[-_. :]|$)/i],
  ['商汤', /^sensenova(?:[-_. :]|$)/i],
];
function modelFamily(id) {
  // Gateway aliases may prepend a routing tag, e.g. sn-deepseek-v4-1.
  // Prefer a recognizable leading family; otherwise inspect token boundaries,
  // not arbitrary substrings. Ambiguous aliases remain unclassified.
  const leaf = id.trim().split('/').pop().split(':')[0];
  const direct = modelFamilies.find(([, pattern]) => pattern.test(leaf));
  if (direct) return direct[0];
  const suffixes = [...leaf.matchAll(/[-_.\s]+/g)]
    .map(match => leaf.slice(match.index + match[0].length));
  const matches = modelFamilies.filter(([, pattern]) => suffixes.some(part => pattern.test(part)));
  return matches.length === 1 ? matches[0][0] : '其他';
}

function renderModelRows() {
  const ids = parseModels();
  const signature = JSON.stringify([ids, state.editing, state.working]);
  if (signature === state.modelRowsKey) return;
  state.modelRowsKey = signature;

  const list = byId('configured-model-list');
  list.replaceChildren();
  byId('configured-model-empty').hidden = Boolean(ids.length);

  const groups = new Map([...modelFamilies.map(([name])=>[name,[]]), ['其他',[]]]);
  for (const id of ids) groups.get(modelFamily(id)).push(id);
  const orderedIds = [...groups.values()].flat();
  const groupLists = new Map();
  for (const [family, models] of groups) {
    if (!models.length) continue;
    const section = el('section','configured-model-group');
    section.setAttribute('aria-label',family);
    const heading = el('h4','configured-model-group-title',family);
    const chips = el('div','configured-model-group-chips');
    section.append(heading,chips);
    list.append(section);
    groupLists.set(family,chips);
  }
  for (const id of orderedIds) {
    const row = el('div', 'configured-model-row');
    const name = el('span', 'configured-model-name', id);
    name.title = id;
    row.append(name);

    const remove = el('button', 'remove-configured-model');
    remove.type = 'button';
    remove.title = '移除 ' + id;
    remove.setAttribute('aria-label', '移除模型 ' + id);
    remove.append(createIcon('close'));
    remove.addEventListener('click', () => {
      if (state.working) return showEditorToast('当前模型操作正在处理中，请稍候');
      const position = orderedIds.indexOf(id);
      cancelDiscoveryRequest();
      modelsInput.value = parseModels().filter((value) => value !== id).join('\n');
      state.dirty = true;
      showEditorMessage('');
      updateFields();
      const buttons = list.querySelectorAll('.remove-configured-model');
      (buttons[Math.min(position, buttons.length - 1)] || byId('toggle-batch-models'))?.focus({preventScroll:true});
    });

    row.append(remove);
    groupLists.get(modelFamily(id)).append(row);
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
  byId('settings-save-status').textContent = state.dirty ? '未保存' : state.editing ? '已保存' : '尚未保存';
  byId('settings-dirty-dot').classList.toggle('unsaved', state.dirty || !state.editing);
  renderModelRows();
}

function renderProviders() {
  const catalog = getCatalog();
  const list = byId('provider-list');
  list.replaceChildren();
  byId('provider-empty').hidden = Boolean(catalog.providers.length);

  for (const p of catalog.providers) {
    const isEditing = p.id === state.editing;
    const button = el('button', 'provider-item' + (isEditing ? ' selected' : ''));
    button.type = 'button';
    button.title = p.name;
    button.setAttribute('aria-label', '编辑供应商：' + p.name);
    button.setAttribute('aria-pressed', String(isEditing));
    const content = el('span', 'provider-item-content');
    content.append(
      el('strong', '', p.name),
      el('small', '', `${p.models.length} 个模型 · ${p.protocol === 'openai' ? 'OpenAI' : 'Anthropic'}`)
    );
    button.append(el('span', 'provider-avatar', providerInitial(p.name)), content);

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
  byId('provider-editor-title').textContent = p?.name || '添加供应商';
  byId('provider-editor-subtitle').textContent = p ? '编辑接口连接与已配置模型列表' : '添加一个模型供应商并配置接口';
  byId('delete-provider').hidden = !p;
  byId('provider-actions').hidden = !p;
  byId('provider-actions').open = false;
  showEditorMessage('');
  renderProviders();
  updateFields();
}

async function switchEditingProvider(nextId, trigger = null) {
  if (state.working) return showEditorToast('当前模型操作正在处理中，请稍候');
  if (state.dirty) {
    const ok = await showConfirmDialog({
      title: '放弃未保存的修改？',
      message: '当前供应商配置有未保存的修改，切换后将丢失这些修改。确定继续吗？',
      confirmText: '放弃修改',
      danger: true,
      trigger,
    });
    if (!ok) return false;
    if (state.working) return showEditorToast('当前模型操作正在处理中，请稍候');
  }
  edit(nextId);
  const editorScroll = byId('settings-editor-pane').querySelector('.settings-editor-scroll');
  if (editorScroll) editorScroll.scrollTop = 0;
  byId('configured-model-list').scrollTop = 0;
  return true;
}

async function openProviderCreate(trigger) {
  if (!state.initialized) return showEditorToast('模型配置正在加载，请稍候');
  if (state.working) return showEditorToast('当前模型操作正在处理中，请稍候');
  if (byId('provider-create-dialog').open) return;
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
  if (state.working) return showEditorToast('当前模型操作正在处理中，请稍候');
  if (state.closingCreate || !byId('provider-create-dialog').open) return;
  state.closingCreate = true;
  try {
    if (state.dirty && !await showConfirmDialog({title:'放弃未保存的修改？',message:'新供应商配置尚未保存。',confirmText:'放弃修改',danger:true,trigger})) return;
    const previous = state.createReturnId;
    edit(getCatalog().providers.some(p=>p.id===previous) ? previous : activeProvider()?.id || getCatalog().providers[0]?.id || null);
    finishProviderCreate();
  } finally { state.closingCreate = false; }
}

function setWorking(value, action = null) {
  if (value) cancelDiscoveryRequest();
  if (state.workingButton) byId(state.workingButton)?.setAttribute('aria-busy','false');
  state.working = Boolean(value);
  state.workingButton = state.working ? action : null;
  if (state.workingButton) byId(state.workingButton)?.setAttribute('aria-busy','true');

  for (const id of ['provider-name', 'model-provider', 'model-base-url', 'model-id', 'model-api-key']) {
    const control = byId(id);
    if (control) control.disabled = state.working;
  }
  syncDiscoveryRequest();
  byId('add-provider').disabled = false;
  updateDiscoveryButtons();
  syncDiscoverySelection();
  updateFields();
}

function applyWriteCatalog(data) {
  catalogStore.seq += 1;
  catalogStore.catalog = data || { providers: [], active: null };
  catalogStore.loadError = '';
  catalogStore.loading = false;
  catalogStore.notify();
}

function renderCatalogViews() {
  renderProviders();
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
  if (!state.initialized) return showEditorToast('模型配置正在加载，请稍候');
  if (state.working) return showEditorToast('当前模型操作正在处理中，请稍候');
  if (!form.reportValidity()) return;
  const body = payload();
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
    showEditorMessage('供应商已保存', 'success');
  } catch (error) {
    showEditorToast(error.message, 'error');
  } finally {
    setWorking(false);
    if (wasCreating && !byId('provider-create-dialog').open) byId('add-provider').focus();
  }
}

function filteredDiscovered() {
  const search = byId('discovery-search').value.toLowerCase().trim();
  const configured = new Set(parseModels());
  const onlySelected = byId('discovery-selected-only').checked;
  const matches = state.discovered.filter(model=>model.toLowerCase().includes(search) && (!onlySelected || state.selectedDiscovered.has(model)));
  return [...matches.filter(id=>configured.has(id)),...matches.filter(id=>!configured.has(id))];
}

function discoveryChanges() {
  const configured = parseModels();
  const known = new Set(configured);
  const ids = [...configured.filter(id => state.selectedDiscovered.has(id)), ...state.discovered.filter(id => state.selectedDiscovered.has(id) && !known.has(id))];
  return {ids, added: ids.filter(id => !known.has(id)).length, removed: configured.filter(id => !state.selectedDiscovered.has(id)).length};
}

function clearProbeNotice() {
  showFeedback(byId('discovery-test-notice'), '');
}

function showProbeNotice(message, failed) {
  showFeedback(byId('discovery-test-notice'), message, failed ? 'error' : 'success', {transient:true});
}

function updateDiscoveryButtons() {
  const selected = state.selectedDiscovered.size;
  const {added, removed} = discoveryChanges();
  byId('discovery-selection-count').textContent = state.probeProgress
    ? `测试中 ${state.probeProgress.done}/${state.probeProgress.total}`
    : `已选 ${selected} / 共 ${state.discovered.length}`;
  byId('discovery-change-count').textContent = `新增 ${added} · 移除 ${removed}` + (selected > 500 ? ' · 最多 500 个模型' : '');
  byId('test-discovered').disabled = Boolean(state.probeController?.signal.aborted);
  byId('test-discovered').textContent = state.probeController ? '停止测试' : '测试模型';
}

function renderProbeResult(container, id) {
  const result = state.probeResults.get(id);
  container.replaceChildren();
  container.removeAttribute('title');
  container.removeAttribute('aria-label');
  delete container.dataset.testState;
  if (!result || !['success','failure'].includes(result.state)) return;
  container.dataset.testState = result.state;
  container.title = result.message;
  container.setAttribute('aria-label', result.message);
  container.append(createIcon(result.state === 'success' ? 'check' : 'close'));
}

function refreshProbeRow(id) {
  for (const row of byId('discovery-list').querySelectorAll('.discovery-option')) {
    if (row.dataset.modelId === id) renderProbeResult(row.querySelector('.discovery-test-result'), id);
  }
}

function renderDiscovery() {
  const list = byId('discovery-list');
  list.replaceChildren();
  const items = filteredDiscovered();
  const groups = state.remoteModels === null
    ? [{label:'已配置模型（远程列表未确认）', ids:items, kind:'unconfirmed'}]
    : [
      {label:'供应商返回的模型', ids:items.filter(id=>state.remoteModels.has(id)), kind:'returned'},
      {label:'未返回的模型', ids:items.filter(id=>!state.remoteModels.has(id)), kind:'missing'},
    ];
  list.classList.toggle('is-unconfirmed', state.remoteModels === null);
  for (const group of groups) {
    const section = el('section','discovery-group');
    section.dataset.group = group.kind;
    const heading = el('div','discovery-group-head');
    const total = state.discovered.filter(id=>group.kind === 'unconfirmed' || state.remoteModels.has(id) === (group.kind === 'returned')).length;
    const title = el('h3','',group.label + '（' + total + '）');
    heading.append(title);
    if (group.kind === 'missing') {
      const clear = el('button','btn-secondary compact-btn','全不选此组');
      clear.type = 'button'; clear.id = 'discovery-clear-missing';
      clear.addEventListener('click', () => {
        if (state.working) return showProbeNotice('模型操作正在处理中，请稍候', true);
        if (!state.discovered.some(id => state.remoteModels && !state.remoteModels.has(id) && state.selectedDiscovered.has(id))) {
          return showProbeNotice('没有需要取消的未返回模型', true);
        }
        for (const id of state.discovered) if (!state.remoteModels.has(id)) state.selectedDiscovered.delete(id);
        if (byId('discovery-selected-only').checked) renderDiscovery(); else syncDiscoverySelection();
      });
      heading.append(clear);
    }
    section.append(heading);
    const rows = el('div','discovery-group-scroll');
    rows.tabIndex = 0;
    rows.setAttribute('role','region');
    rows.setAttribute('aria-label',group.label);
    if (!group.ids.length) rows.append(el('p','table-empty-state',total ? '没有匹配的模型' : '暂无模型'));
    for (const id of group.ids) {
      const missing = group.kind === 'missing';
      const row = el('button', 'discovery-option');
      row.type = 'button';
      row.dataset.modelId = id;
      row.dataset.missing = String(missing);
      updateDiscoveryRowSelection(row);
      row.setAttribute('aria-label', '选择模型 ' + id);
      row.addEventListener('click', () => {
        if (state.working) return showProbeNotice('模型测试正在进行，请稍候', true);
        if (state.selectedDiscovered.has(id)) state.selectedDiscovered.delete(id);
        else if (!missing) state.selectedDiscovered.add(id);
        else return showProbeNotice('该模型未由供应商返回，无法选中', true);
        if (byId('discovery-selected-only').checked && !state.selectedDiscovered.has(id)) {
          renderDiscovery();
          byId('discovery-selected-only').focus();
        } else {
          syncDiscoverySelection();
          if (missing) {
            const next = rows.querySelector('.discovery-option:not(:disabled)');
            (next || byId('discovery-search')).focus({preventScroll:true});
          }
        }
      });
      const result = el('span', 'discovery-test-result');
      if (!missing) renderProbeResult(result,id);
      row.append(el('span', 'discovery-model-name', id), result);
      rows.append(row);
    }
    section.append(rows);
    list.append(section);
  }
  updateDiscoveryButtons();
}

// Event bindings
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
  cancelDiscoveryRequest();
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

byId('delete-provider').addEventListener('click', async () => {
  const p = editingProvider();
  if (state.working) return showEditorToast('当前模型操作正在处理中，请稍候');
  if (!p) return showEditorToast('请先选择供应商', 'error');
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
  if (!ok) return;
  if (state.working) return showEditorToast('当前模型操作正在处理中，请稍候');
  if (!current || current.id !== targetId) return showEditorToast('供应商信息已发生变化，请重新选择');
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

byId('test-discovered').addEventListener('click', async () => {
  if (state.probeController) {
    state.probeController.abort();
    updateDiscoveryButtons();
    return;
  }
  if (state.working) return showProbeNotice('当前模型操作正在处理中，请稍候', true);
  const ids = [...state.selectedDiscovered].filter(id=>state.remoteModels?.has(id));
  if (!ids.length) {
    showProbeNotice(state.selectedDiscovered.size ? '请先选择供应商返回的模型' : '请先选择模型', true);
    return;
  }
  const body = payload();
  const controller = new AbortController();
  state.probeController = controller;
  clearProbeNotice();
  state.probeProgress = {done:0,total:ids.length};
  for (const id of ids) {
    state.probeResults.delete(id);
    refreshProbeRow(id);
  }
  setWorking(true, 'test-discovered');
  let next = 0, passed = 0, failed = 0;
  async function worker() {
    while (!controller.signal.aborted && next < ids.length) {
      const id = ids[next++];
      try {
        const result = await request('/api/model-catalog/test', {
          method:'POST', headers:{'Content-Type':'application/json'},
          body:JSON.stringify({...body,models:[id]}),
          signal:AbortSignal.any([controller.signal,AbortSignal.timeout(45000)]),
        });
        if (controller.signal.aborted) break;
        const ok = result?.ok === true;
        if (ok) passed++; else failed++;
        state.probeResults.set(id, {state:ok?'success':'failure',
          message:ok?'测试通过：收到有效回复':'测试未通过：未收到有效回复'});
      } catch (error) {
        if (controller.signal.aborted || scope.destroyed) break;
        failed++;
        state.probeResults.set(id,{state:'failure',message:'测试失败：'+(error.message || '请求失败')});
      }
      if (scope.destroyed) break;
      refreshProbeRow(id);
      state.probeProgress.done++;
      updateDiscoveryButtons();
    }
  }
  try {
    await Promise.all(Array.from({length:Math.min(2,ids.length)},worker));
  } finally {
    state.probeController = null;
    state.probeProgress = null;
    if (!scope.destroyed) {
      setWorking(false);
      showProbeNotice(controller.signal.aborted
        ? `已停止：${passed} 个通过，${failed} 个未通过，${ids.length-passed-failed} 个未测试`
        : `测试完成：${passed} 个通过，${failed} 个未通过`, Boolean(failed));
    }
  }
});

byId('discover-models').addEventListener('click', async () => {
  if (!state.initialized) return showEditorToast('模型配置正在加载，请稍候');
  if (state.working || state.discoveryController) return showEditorToast('模型操作正在处理中，请稍候');
  if (!form.reportValidity()) return;
  const controller = new AbortController();
  const body = JSON.stringify(payload());
  const isCurrent = () => scope.active && !state.working && !state.closingCreate && state.discoveryController === controller && !controller.signal.aborted && JSON.stringify(payload()) === body;
  state.discoveryController = controller;
  syncDiscoveryRequest();
  showEditorMessage('');
  try {
    let discovered = [], discoveryWarning = '';
    state.remoteModels = null;
    try {
      const data = await baseRequest('/api/model-catalog/discover', {method:'POST', headers:{'Content-Type':'application/json'}, body, signal:AbortSignal.any([controller.signal, AbortSignal.timeout(45000)])});
      if (!isCurrent()) return;
      if (!Array.isArray(data.models) || !data.models.every(id=>typeof id === 'string')) throw new Error('供应商模型列表格式无效。');
      discovered = data.models;
      state.remoteModels = new Set(discovered);
    } catch (error) {
      if (!isCurrent()) return;
      if (!parseModels().length) throw error;
      discoveryWarning = '获取远程列表失败，暂不能确认或测试模型：' + error.message;
    }
    if (!isCurrent() || byId('batch-model-editor').open) return;
    const settingsDialog = form.closest('#settings-modal') || byId('settings-modal');
    const createDialog = byId('provider-create-dialog');
    if ([...document.querySelectorAll('dialog[open]')].some(dialog => dialog !== settingsDialog && dialog !== createDialog)) return;
    const configured = parseModels();
    state.discovered = [...new Set([...configured, ...discovered])];
    state.selectedDiscovered = new Set(configured);
    state.probeResults.clear();
    clearProbeNotice();
    byId('discovery-search').value = '';
    byId('discovery-selected-only').checked = false;
    renderDiscovery();
    byId('discovery-panel').showModal();
    showFeedback(byId('discovery-error'), discoveryWarning, 'warning', {transient:true});
    showEditorMessage('');

  } catch (error) {
    if (isCurrent()) showEditorMessage(error.message, 'error');
  } finally {
    if (state.discoveryController === controller) {
      state.discoveryController = null;
      if (!scope.destroyed) {
        syncDiscoveryRequest();
        if (byId('discovery-panel').open) byId('discovery-search').focus();
      }
    }
  }
});

byId('discovery-search').addEventListener('input', renderDiscovery);
byId('discovery-selected-only').addEventListener('change', renderDiscovery);

function updateDiscoveryRowSelection(row) {
  const selected = state.selectedDiscovered.has(row.dataset.modelId);
  row.setAttribute('aria-pressed', String(selected));
  row.disabled = false;
}

function syncDiscoverySelection() {
  for (const row of byId('discovery-list').querySelectorAll('.discovery-option')) {
    updateDiscoveryRowSelection(row);
  }
  updateDiscoveryButtons();
}
byId('select-discovered').addEventListener('click', () => {
  if (state.working) return showProbeNotice('模型操作正在处理中，请稍候', true);
  if (!state.discovered.some(id => state.remoteModels?.has(id) && !state.selectedDiscovered.has(id))) {
    return showProbeNotice('没有可选择的供应商模型', true);
  }
  for (const id of state.discovered) if (state.remoteModels?.has(id)) state.selectedDiscovered.add(id);
  if (byId('discovery-selected-only').checked) renderDiscovery(); else syncDiscoverySelection();
  byId('clear-discovered').focus();
});
byId('clear-discovered').addEventListener('click', () => {
  if (state.working) return showProbeNotice('模型操作正在处理中，请稍候', true);
  if (!state.selectedDiscovered.size) return showProbeNotice('请先选择模型', true);
  state.selectedDiscovered.clear();
  if (byId('discovery-selected-only').checked) renderDiscovery(); else syncDiscoverySelection();
  byId('select-discovered').focus();
});

byId('discovery-only-available').addEventListener('click', () => {
  if (state.working) return showProbeNotice('模型操作正在处理中，请稍候', true);
  const available = state.discovered.filter(id=>state.remoteModels?.has(id) && state.probeResults.get(id)?.state === 'success');
  if (!available.length) return showProbeNotice('请先测试模型', true);
  state.selectedDiscovered = new Set(available);
  if (byId('discovery-selected-only').checked) renderDiscovery(); else syncDiscoverySelection();
});

byId('close-discovery').addEventListener('click', closeDiscovery);
byId('discovery-panel').addEventListener('cancel',event=>{event.preventDefault();closeDiscovery();});

byId('import-discovered').addEventListener('click', () => {
  const {ids, added, removed} = discoveryChanges();
  if (state.working) return showProbeNotice('当前模型操作正在处理中，请稍候', true);
  if (!(added || removed)) return showProbeNotice('没有需要导入的模型', true);
  if (ids.length > 500) {
    showFeedback(byId('discovery-error'), '每个供应商最多保存 500 个模型。', 'error', {transient:true});
    return;
  }
  modelsInput.value = ids.join('\n');
  state.dirty = true;
  closeDiscovery();
  updateFields();
  showModelDraftChanges(added, removed);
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
  byId('add-provider').disabled = false;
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
  activate() { scope.activate(); renderCatalogViews(); },
  deactivate() { scope.deactivate(); },
  destroy() {
    if (scope.destroyed) return;
    state.probeController?.abort();
    cancelDiscoveryRequest();
    clearProbeNotice();
    scope.destroy(); unsubscribeCatalog();
    apiKeyInput.value = ''; state.discovered = []; state.selectedDiscovered.clear();
  },
};
}
