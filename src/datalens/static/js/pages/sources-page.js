import { showFeedback } from '../components/feedback.js?v=2.0.5';
import { isExactInteger, request as baseRequest } from '@core/api';
import { showConfirmDialog } from '@components/confirm-dialog';

import { createLeaveGuard } from '../core/spa-page-scope.js?v=2.0.2';

export function mountSourcesPage({ scope, sharedShell }) {
const document = scope.document;
const window = document.defaultView;
const request = (path, options = {}) => scope.run(next => baseRequest(path, next), options.method, options);
const jsonRequest = (path, method, body) => request(path, {method, headers: {'Content-Type': 'application/json'}, body: JSON.stringify(body)});
const fetch = scope.fetch;
const byId = (id) => document.getElementById(id);

function closeSourceActionMenu(trigger) {
  const menu = trigger?.closest?.('.source-actions-menu');
  if (!menu) return trigger;
  const summary = menu.querySelector('summary');
  menu.open = false;
  summary?.focus();
  return summary || trigger;
}

function el(tag, className, text) {
  const node = document.createElement(tag);
  if (className) node.className = className;
  if (text !== undefined && text !== null) node.textContent = String(text);
  return node;
}

const fmt = (n) => Number(n).toLocaleString('zh-CN');
const fmtRange = (n) => isExactInteger(n) ? n.toString() : Number(n).toLocaleString('zh-CN', { maximumFractionDigits: 4 });

const TYPE_LABELS = {
  csv: 'CSV',
  xlsx: 'XLSX',
  db: 'SQLite',
  sqlite: 'SQLite',
  sqlite3: 'SQLite',
};

const SEMANTIC_ROLES = {
  time: '时间维度',
  dimension: '分类维度',
  measure: '数值指标',
  identifier: '标识符',
  status: '状态字段',
  geo: '地理维度',
  text: '文本字段',
  boolean: '布尔字段',
  unknown: '未分类',
};

const AGGREGATIONS = {
  none: '不设置',
  sum: '求和',
  avg: '平均值',
  min: '最小值',
  max: '最大值',
  count: '计数',
  count_distinct: '去重计数',
};


const state = {
  sources: [],
  selected: null,
  detail: null,
  serial: 0,
  refreshSeq: 0,
  busy: false,
  deleteCanProceed: false,
  pendingDeleteTarget: null,
  profileData: null,
  profileSourceId: null,
  profileTable: null,
  activeTab: 'preview',
  libraryFilter: 'active',
  inspector: null,
  droppedFile: null,
};

const profileDrafts = new Map();



const pageWorkspace = document.querySelector('main.sources-main');

function pageWarning(text, tone = 'warning') {
  showFeedback(byId('source-message'), text, tone, {transient:true, floating:true, workspace:pageWorkspace});
}

function message(text, tone = 'info') {
  if (text && tone === 'error') return pageWarning(text, tone);
  showFeedback(byId('source-message'),text,tone);
}

function showBusyNotice() {
  const dialogHosts = [
    ['source-import-dialog', 'source-import-error'],
    ['panel-manage', 'rename-error'],
    ['source-delete-dialog', 'source-delete-active'],
    ['source-export-dialog', 'source-export-error'],
  ];
  const activeHost = dialogHosts.find(([dialogId]) => byId(dialogId).open)?.[1];
  const text = '当前数据源操作正在处理中，请稍候';
  if (!activeHost) return pageWarning(text);
  showFeedback(byId(activeHost), text, 'warning', {transient:true, floating:true});
}

function syncProfileDraftControls() {
  const count = profileDrafts.size;
  const saveBtn = byId('profile-save');
  if (!saveBtn) return;
  saveBtn.textContent = state.savingSemantics ? '正在保存…' : count ? `保存 ${count} 项修改` : '保存字段设置';
  saveBtn.setAttribute('aria-busy', String(Boolean(state.savingSemantics)));
  saveBtn.disabled = Boolean(state.savingSemantics);
  saveBtn.className = count > 0 ? 'btn-primary' : 'btn-secondary';
  saveBtn.closest('.source-draft-controls').hidden = state.activeTab !== 'semantics' && count === 0;
}

function syncProfileDraftSummary(pending = 0, unclassified = 0) {
  const labels = [
    pending ? `${pending} 个待确认` : '',
    unclassified ? `${unclassified} 个未识别` : '',
    profileDrafts.size ? `${profileDrafts.size} 项待保存` : '',
  ].filter(Boolean);
  const pendingEl = byId('profile-pending');
  if (pendingEl) pendingEl.textContent = labels.join(' · ');
  syncProfileDraftControls();
}

function setActiveTab(tab) {
  state.activeTab = ['semantics', 'preview', 'profile'].includes(tab) ? tab : 'preview';
  if (state.activeTab !== 'semantics') closeFieldInspector();
  const tabs = [
    ['semantics', 'sources-tab-semantics', 'panel-semantics'],
    ['preview', 'sources-tab-preview', 'panel-preview'],
    ['profile', 'sources-tab-profile', 'panel-profile'],
  ];
  for (const [key, btnId, panelId] of tabs) {
    const active = state.activeTab === key;
    const btn = byId(btnId);
    const panel = byId(panelId);
    btn?.setAttribute('aria-selected', String(active));
    btn?.classList.toggle('is-active', active);
    if (panel) panel.hidden = !active;
  }
  syncProfileDraftControls();
}

function setBusy(value) {
  state.busy = Boolean(value);
  byId('source-table').disabled = state.busy;
  byId('source-switch').disabled = state.busy;
  byId('edit-name').disabled = state.busy;
  byId('profile-fields').closest('.profile-table-scroll')?.classList.toggle('is-busy', state.busy);
  for (const control of byId('profile-fields').querySelectorAll('input, select, button')) {
    if (control.classList.contains('dl-select-trigger')) continue;
    if (control.classList.contains('field-open')) { control.disabled = false; continue; }
    control.disabled = state.busy ? true : control.dataset.semanticDisabled === '1';
  }
  syncFieldInspector();
  syncProfileDraftControls();
}

function sourceMatches(source, query) {
  return !query || [source.name, source.filename, source.kind]
    .filter(Boolean)
    .join(' ')
    .toLocaleLowerCase()
    .includes(query);
}

function setLibraryFilter(filter) {
  state.libraryFilter = filter;
  byId('library-active').setAttribute('aria-pressed', String(filter === 'active'));
  byId('library-archived').setAttribute('aria-pressed', String(filter === 'archived'));
  renderList();
}

function renderSourceItems(target, items) {
  target.replaceChildren(...items.map((s) => {
    const row = el('div', 'source-library-row');
    const button = el('button', 'source-item');
    button.type = 'button';
    button.title = s.name;
    if (s.id === state.selected) button.setAttribute('aria-current', 'true');
    const label = el('span', 'source-item-text');
    label.append(el('strong', '', s.name), el('small', '', s.filename || '—'));
    button.append(label, el('span', 'source-kind', TYPE_LABELS[s.kind] || s.kind),
      el('span', 'source-list-number', fmt(s.table_count)), el('span', 'source-list-number', fmt(s.row_count)),
      el('span', 'source-list-date', s.created_at ? new Date(s.created_at).toLocaleString('zh-CN') : '—'));
    button.addEventListener('click', () => void selectSource(s.id, button));
    const menu = el('details', 'source-row-menu');
    const summary = el('summary', 'icon-btn', '···');
    summary.setAttribute('aria-label', s.name + ' 更多操作');
    const actions = el('div', 'source-action-list');
    if (!s.archived) {
      const link = el('a', 'btn-secondary', '开始分析 ↗');
      link.href = '/?source=' + encodeURIComponent(s.id) + '#analysis';
      link.addEventListener('click', event => {
        if (state.busy) { event.preventDefault(); showBusyNotice(); }
      });
      actions.append(link);
    }
    for (const [id, labelText] of [['sources-tab-manage','重命名'],['source-export','导出 / 备份'],['source-archive',s.archived?'恢复':'归档'],['source-delete','永久删除']]) {
      const action = el('button', 'btn-secondary' + (id==='source-delete'?' is-danger-text':''), labelText);
      action.type = 'button';
      action.addEventListener('click', async () => {
        if (state.busy) return showBusyNotice();
        await selectSource(s.id, button);
        if (state.selected !== s.id || state.detail?.id !== s.id) return;
        if (state.busy) return showBusyNotice();
        byId('source-actions-menu').open = true;
        byId(id).click();
      });
      actions.append(action);
    }
    menu.append(summary, actions);
    menu.addEventListener('toggle', () => {
      if (!menu.open || !menu.isConnected) return;
      const viewport = summary.ownerDocument.defaultView;
      const anchor = summary.getBoundingClientRect();
      const margin = 8;
      actions.style.maxHeight = Math.max(80, viewport.innerHeight - 2 * margin) + 'px';
      const width = actions.offsetWidth;
      const height = actions.offsetHeight;
      actions.style.left = Math.max(margin, Math.min(anchor.right - width, viewport.innerWidth - width - margin)) + 'px';
      const below = anchor.bottom + 5;
      const above = anchor.top - height - 5;
      actions.style.top = Math.max(margin, Math.min(below + height <= viewport.innerHeight - margin ? below : above, viewport.innerHeight - height - margin)) + 'px';
    });
    row.append(button, menu); return row;
  }));
}

function renderList() {
  const query = byId('source-search').value.trim().toLocaleLowerCase();
  const active = state.sources.filter(s => !s.archived && sourceMatches(s, query));
  const archived = state.sources.filter(s => s.archived && sourceMatches(s, query));
  const totalArchived = state.sources.filter(s => s.archived).length;
  byId('source-active-count').textContent = fmt(state.sources.length - totalArchived);
  byId('source-archived-count').textContent = fmt(totalArchived);
  renderSourceItems(byId('source-list'), active);
  renderSourceItems(byId('source-archived-list'), archived);
  byId('active-source-group').hidden = state.libraryFilter !== 'active';
  byId('archived-source-group').hidden = state.libraryFilter !== 'archived';
  const shown = state.libraryFilter === 'active' ? active : archived;
  const empty = byId('source-empty');
  byId(state.libraryFilter === 'active' ? 'active-source-group' : 'archived-source-group').append(empty);
  empty.hidden = shown.length > 0;
  byId('source-empty').textContent = query ? '没有匹配的数据源。' : state.libraryFilter === 'archived' ? '暂无已归档数据源。' : '暂无数据源';
  const picker = byId('source-switch');
  picker.replaceChildren(...state.sources.map(s => {
    const opt = el('option', '', s.name + (s.archived ? '（已归档）' : ''));
    opt.value = s.id; return opt;
  }));
  picker.value = state.selected || '';
}

function setWorkspaceView(view) {
  byId('sources-workspace').dataset.view = view;
  byId('source-library').hidden = view !== 'library';
  byId('source-detail-pane').hidden = view !== 'detail';
  byId('sources-heading').textContent = view === 'library' ? '数据源' : '数据准备';
}

async function returnToLibrary() {
  if (state.busy) return showBusyNotice();
  if (profileDrafts.size && !await showConfirmDialog({
    title:'放弃未保存的语义修改？', message:'返回数据源列表将丢弃未保存的修改。', confirmText:'放弃修改并返回', danger:true, trigger:byId('source-back'),
  })) return;
  if (state.busy) return showBusyNotice();
  state.serial += 1; state.selected = null; state.detail = null;
  state.profileData = null; state.profileSourceId = null; state.profileTable = null;
  profileDrafts.clear(); closeFieldInspector(); syncProfileDraftControls();
  setWorkspaceView('library'); renderList(); byId('source-search').focus();
}

const fieldInspector = byId('field-inspector');
const fieldWorkspace = fieldInspector.parentElement;
const fieldDrawer = byId('field-inspector-drawer');
const fieldClose = byId('field-inspector-close');

function closeFieldInspector({restoreFocus = false} = {}) {
  const row = state.inspector?.row;
  state.inspector = null;
  row?.classList.remove('field-selected');
  if (fieldDrawer.open) fieldDrawer.close();
  fieldInspector.hidden = true;
  fieldWorkspace.append(fieldInspector);
  byId('field-inspector-content').replaceChildren();
  if (restoreFocus) {
    const trigger = row?.querySelector('.field-open');
    if (!trigger?.isConnected) return;
    trigger.focus({preventScroll:true});
    // The docked panel leaves the table usable. Reveal the original button
    // within that table only if it was scrolled out of view while editing.
    const scroller = trigger.closest('.profile-table-scroll');
    if (!scroller) return;
    const box = trigger.getBoundingClientRect();
    const area = scroller.getBoundingClientRect();
    const head = scroller.querySelector('thead');
    const top = area.top + (head?.getBoundingClientRect().height || 0);
    const right = area.left + scroller.clientWidth;
    const bottom = area.top + scroller.clientHeight;
    const x = (box.left + box.right) / 2;
    const y = (box.top + box.bottom) / 2;
    if (y < top) scroller.scrollTop += box.top - top - 2;
    else if (y > bottom) scroller.scrollTop += box.bottom - bottom + 2;
    if (x < area.left) scroller.scrollLeft += box.left - area.left - 2;
    else if (x > right) scroller.scrollLeft += box.right - right + 2;
  }
}

function positionFieldInspector({focus = false} = {}) {
  if (!state.inspector || !fieldWorkspace.clientWidth) return;
  // Account for available width even when the navigation sidebar is expanded.
  const inDrawer = fieldWorkspace.clientWidth < 780;
  if (inDrawer !== fieldDrawer.open) {
    const active = document.activeElement;
    const restore = fieldInspector.contains(active) ? active : fieldClose;
    if (inDrawer) {
      fieldDrawer.append(fieldInspector);
      fieldDrawer.showModal();
    } else {
      fieldDrawer.close();
      fieldWorkspace.append(fieldInspector);
    }
    restore.focus({preventScroll:true});
  } else if (focus) {
    fieldClose.focus({preventScroll:true});
  }
}

const fieldInspectorResize = new window.ResizeObserver(() => positionFieldInspector());
fieldInspectorResize.observe(fieldWorkspace);

function syncFieldInspector() {
  if (!state.inspector) return;
  const { row, copies, status } = state.inspector;
  if (!row.isConnected) { closeFieldInspector(); return; }
  for (const [original, copy] of copies) {
    if (copy.value !== original.value) copy.value = original.value;
    copy.disabled = original.disabled || state.busy;
  }
  status.textContent = row.querySelector('.profile-status').textContent + ' · ' + row.querySelector('.profile-confidence-line small').textContent;
}

function openFieldInspector(row, field) {
  if (!row.isConnected) return;
  closeFieldInspector();
  const content = byId('field-inspector-content');
  const heading = el('h2','',field.name);
  const type = el('p','form-hint',field.storage_type || '—');
  const status = el('p','field-inspector-status');
  content.replaceChildren(heading,type,status);
  const copies = [];
  for (const [selector, labelText] of [['.profile-role','字段角色'],['.profile-unit','单位'],['.profile-aggregation','聚合方式']]) {
    const original = row.querySelector(selector);
    const copy = original.cloneNode(true);
    const wrapper = el('label','field-editor-control');
    wrapper.append(el('span','',labelText),copy);
    copy.value = original.value;
    copy.addEventListener(selector === '.profile-unit' ? 'input' : 'change', () => {
      if (state.busy || !row.isConnected) return;
      original.value = copy.value;
      original.dispatchEvent(new Event(selector === '.profile-unit' ? 'input' : 'change', {bubbles:true}));
      syncFieldInspector();
    });
    content.append(wrapper); copies.push([original,copy]);
  }
  const evidence = field.semantic?.evidence || [];
  if (evidence.length) {
    content.append(el('h3','','规则识别依据'));
    const list = el('ul','field-evidence');
    evidence.forEach(value => list.append(el('li','',value)));
    content.append(list);
  }
  const quality = el('dl','field-quality-details');
  for (const [labelText,value] of [['非空',field.non_null_count],['空值',field.null_count],['唯一值',field.distinct_count]]) {
    if (value !== undefined && value !== null) quality.append(el('dt','',labelText),el('dd','',fmt(value)));
  }
  content.append(quality);
  state.inspector = {row,copies,status};
  row.classList.add('field-selected');
  fieldInspector.hidden = false;
  syncFieldInspector();
  positionFieldInspector({focus:true});
}

function profileMetric(label, value, detail) {
  const item = el('div', 'profile-metric');
  const description = el('dd', 'profile-metric-value');
  description.append(el('strong', 'profile-metric-amount', value));
  if (detail) {
    item.title = detail;
    description.append(el('span', 'sr-only', ' · ' + detail));
  }
  item.append(el('dt', 'profile-metric-label', label), description);
  return item;
}

function profilePendingCounts(fields, tableName) {
  let pending = 0;
  let unclassified = 0;
  for (const field of fields) {
    const draft = profileDrafts.get(JSON.stringify([tableName, field.name]));
    const roleDraft = draft?.role !== undefined && draft?.role !== null;
    if (roleDraft) continue;
    if (field.semantic?.status === 'needs_confirmation') pending += 1;
    if (field.semantic?.status === 'unclassified') unclassified += 1;
  }
  return { pending, unclassified };
}

function renderProfile(profile, tableName) {
  state.profileData = profile;
  state.profileSourceId = state.selected;
  state.profileTable = tableName;
  syncProfileDraftControls();

  const table = (profile.tables || []).find((item) => item.name === tableName);
  closeFieldInspector();
  const body = byId('profile-fields').querySelector('tbody');
  const qualityBody = byId('quality-fields').querySelector('tbody');
  body.replaceChildren(); qualityBody.replaceChildren();
  byId('profile-quality-status').textContent = '';

  if (!table) {
    byId('profile-summary').textContent = '当前数据表暂无可用画像。';
    byId('profile-quality-status').textContent = '当前数据表暂无可用画像。';
    byId('profile-metrics').replaceChildren();
    syncProfileDraftSummary();
    byId('profile-empty').hidden = false;
    byId('profile-empty').textContent = '当前数据表没有可分析字段。';
    return;
  }

  const fields = table.columns || [];
  const { pending, unclassified } = profilePendingCounts(fields, tableName);
  const confirmed = fields.filter((field) => field.semantic?.status === 'confirmed').length;
  byId('profile-summary').textContent = `${fmt(table.row_count)} 行 · ${fields.length} 个字段 · ${confirmed} 个已确认`;
  syncProfileDraftSummary(pending, unclassified);

  const nullPercent = table.null_ratio === null || table.null_ratio === undefined
    ? '—'
    : `${(table.null_ratio * 100).toFixed(1)}%`;
  const completePercent = table.null_ratio === null || table.null_ratio === undefined
    ? '—'
    : `${((1 - table.null_ratio) * 100).toFixed(1)}%`;

  byId('profile-metrics').replaceChildren(
    profileMetric('记录数', fmt(table.row_count)),
    profileMetric('字段数', fmt(table.column_count)),
    profileMetric('空值单元格', fmt(table.null_cells), `缺失比例 ${nullPercent}`),
    profileMetric('完整率', completePercent, '按字段单元格计算')
  );

  byId('profile-empty').hidden = fields.length > 0;
  if (!fields.length) byId('profile-quality-status').textContent = '当前数据表没有可分析字段。';
  if (!fields.length) return;

  for (const field of fields) {
    const semantic = field.semantic || {};
    const row = el('tr');

    const nameCell = el('td', 'profile-field-name');
    const nameText = el('strong', '', field.name);
    nameText.title = field.original_name || field.name;
    nameCell.append(nameText);
    if (field.original_name && field.original_name !== field.name) {
      const origEl = el('small', 'profile-original-name', `原始名：${field.original_name}`);
      origEl.title = field.original_name;
      nameCell.append(origEl);
    }

    const typeCell = el('td', 'profile-type');
    typeCell.append(el('span', '', field.storage_type || '—'));
    if (field.date_parse_ratio !== null && field.date_parse_ratio !== undefined && field.date_parse_ratio > 0) {
      typeCell.append(el('small', 'profile-date-rate', `日期解析 ${(field.date_parse_ratio * 100).toFixed(0)}%`));
    }
    if (field.minimum !== null && field.minimum !== undefined && field.maximum !== null && field.maximum !== undefined) {
      const min = fmtRange(field.minimum);
      const max = fmtRange(field.maximum);
      typeCell.append(el('small', 'profile-range', `${min} – ${max}`));
    }

    const nonNullCell = el(
      'td',
      'profile-number profile-non-null',
      field.non_null_count === undefined ? '—' : fmt(field.non_null_count)
    );

    const missingCell = el('td', 'profile-number profile-null-count');
    missingCell.append(el('span', '', field.null_count === undefined ? '—' : fmt(field.null_count)));
    if (field.null_ratio !== null && field.null_ratio !== undefined) {
      missingCell.append(el('small', 'profile-subvalue', `${(field.null_ratio * 100).toFixed(1)}% 缺失率`));
    }

    const distinct = field.distinct_count === undefined ? '—' : fmt(field.distinct_count);
    const distinctCell = el('td', 'profile-number');
    distinctCell.append(el('span', '', distinct));
    if (field.distinct_ratio !== null && field.distinct_ratio !== undefined) {
      distinctCell.append(el('small', 'profile-subvalue', `唯一率 ${(field.distinct_ratio * 100).toFixed(1)}%`));
    }

    const qualityRow = el('tr');
    qualityRow.append(...[nameCell,typeCell,nonNullCell,missingCell,distinctCell].map(cell=>cell.cloneNode(true)));
    qualityBody.append(qualityRow);
    const roleCell = el('td');
    const roleSelect = el('select', 'profile-role');
    roleSelect.setAttribute('aria-label', `${field.name} 字段角色`);
    for (const [value, label] of Object.entries(SEMANTIC_ROLES)) {
      const option = el('option', '', label);
      option.value = value;
      roleSelect.append(option);
    }

    const draftKey = JSON.stringify([tableName, field.name]);
    const draft = profileDrafts.get(draftKey);
    let roleConfirmed = (draft?.role !== undefined && draft?.role !== null)
      || (semantic.role !== undefined && semantic.role !== null);
    let roleEdited = draft?.role !== undefined && draft?.role !== null;
    let aggregationEdited = draft?.aggregation !== undefined && draft?.aggregation !== null;
    roleSelect.value = draft?.role || semantic.role || semantic.suggested_role || 'unknown';
    roleCell.append(roleSelect);

    const confidenceCell = el('td', 'profile-confidence');
    const status = semantic.status || 'unclassified';
    const displayStatus = draft ? 'draft' : status;
    const statusLabels = {
      auto: '自动识别',
      needs_confirmation: '待确认',
      confirmed: '已确认',
      unclassified: '未识别',
      draft: '待保存',
    };
    const confLine = el('div', 'profile-confidence-line');
    const statusNode = el('span', `profile-status ${displayStatus}`, statusLabels[displayStatus] || '未识别');
    statusNode.title = draft
      ? '当前字段修改尚未保存'
      : ((semantic.evidence || []).join('；') || '暂无可用识别依据');
    const confidenceNode = el('small', '', `${Math.round((semantic.confidence || 0) * 100)}%`);
    confidenceNode.title = '规则识别评分，不代表业务语义的统计概率';
    confLine.append(statusNode, confidenceNode);
    confidenceCell.append(confLine);

    let confirmButton = null;
    if (!roleConfirmed && ((status === 'needs_confirmation' && semantic.suggested_role) || status === 'unclassified')) {
      confirmButton = el('button', 'profile-confirm', status === 'unclassified' ? '确认未分类' : '采用建议');
      confirmButton.type = 'button';
      confirmButton.addEventListener('click', () => {
        if (state.busy || state.profileSourceId !== state.selected || state.profileTable !== tableName) return;
        roleSelect.value = semantic.suggested_role || 'unknown';
        roleConfirmed = true;
        roleEdited = true;
        const aggDisabled = !roleConfirmed || roleSelect.value !== 'measure';
        aggregation.disabled = aggDisabled;
        aggregation.dataset.semanticDisabled = aggDisabled ? '1' : '0';
        if (aggregation.disabled) aggregation.value = 'none';
        else if (semantic.recommended_aggregation) aggregation.value = semantic.recommended_aggregation;
        markDirty();
        confirmButton.textContent = '待保存';
        confirmButton.disabled = true;
        confirmButton.dataset.semanticDisabled = '1';
      });
      confidenceCell.append(confirmButton);
    }

    const unitCell = el('td');
    const unit = el('input', 'profile-unit');
    unit.type = 'text';
    unit.maxLength = 32;
    unit.setAttribute('aria-label', `${field.name} 字段单位`);
    unit.value = draft?.unit ?? semantic.unit ?? '';
    unit.placeholder = semantic.inferred_unit ? `建议 ${semantic.inferred_unit}` : '—';
    unit.disabled = state.busy;
    unitCell.append(unit);

    const aggregationCell = el('td');
    const aggregation = el('select', 'profile-aggregation');
    aggregation.setAttribute('aria-label', `${field.name} 聚合方式`);
    for (const [value, label] of Object.entries(AGGREGATIONS)) {
      const option = el('option', '', label);
      option.value = value;
      aggregation.append(option);
    }
    aggregation.value = draft?.aggregation ?? semantic.aggregation ?? 'none';
    aggregation.title = semantic.recommended_aggregation
      ? `系统建议：${AGGREGATIONS[semantic.recommended_aggregation] || semantic.recommended_aggregation}`
      : '';
    const aggDisabledInit = !roleConfirmed || roleSelect.value !== 'measure';
    aggregation.dataset.semanticDisabled = aggDisabledInit ? '1' : '0';
    aggregation.disabled = state.busy || aggDisabledInit;
    aggregationCell.append(aggregation);

    const markDirty = () => {
      if (state.busy || state.profileSourceId !== state.selected || state.profileTable !== tableName) return;
      const update = { table: tableName, column: field.name, unit: unit.value };
      if (roleEdited) {
        update.role = roleSelect.value;
        if (roleSelect.value === 'measure') update.aggregation = aggregation.value;
      } else if (roleSelect.value === 'measure' && aggregationEdited) {
        update.aggregation = aggregation.value;
      }
      profileDrafts.set(draftKey, update);
      const counts = profilePendingCounts(fields, tableName);
      syncProfileDraftSummary(counts.pending, counts.unclassified);
      statusNode.textContent = '待保存';
      statusNode.className = 'profile-status draft';
      statusNode.title = '当前字段修改尚未保存';
      syncFieldInspector();
      if (confirmButton && roleConfirmed) {
        confirmButton.textContent = '待保存';
        confirmButton.disabled = true;
        confirmButton.dataset.semanticDisabled = '1';
      }
    };

    roleSelect.disabled = state.busy;
    roleSelect.addEventListener('change', () => {
      if (state.busy || state.profileSourceId !== state.selected || state.profileTable !== tableName) return;
      roleConfirmed = true;
      roleEdited = true;
      const aggDisabled = roleSelect.value !== 'measure';
      aggregation.disabled = aggDisabled;
      aggregation.dataset.semanticDisabled = aggDisabled ? '1' : '0';
      if (aggregation.disabled) aggregation.value = 'none';
      markDirty();
    });
    aggregation.addEventListener('change', () => {
      if (state.busy || state.profileSourceId !== state.selected || state.profileTable !== tableName) return;
      aggregationEdited = true;
      markDirty();
    });
    unit.addEventListener('input', markDirty);

    const detailCell = el('td');
    const detailButton = el('button','field-open icon-btn','›');
    detailButton.type = 'button'; detailButton.setAttribute('aria-label', field.name+' 字段详情');
    detailButton.addEventListener('click',()=>openFieldInspector(row,field));
    detailCell.append(detailButton);
    row.append(
      nameCell,
      typeCell,
      nonNullCell,
      missingCell,
      distinctCell,
      roleCell,
      confidenceCell,
      unitCell,
      aggregationCell, detailCell
    );
    body.append(row);
  }
}

async function loadProfile(id, tableName, ticket) {
  try {
    const profile = await request('/api/sources/' + encodeURIComponent(id) + '/profile');
    if (ticket !== state.serial) return;
    renderProfile(profile, tableName);
  } catch (error) {
    if (ticket !== state.serial) return;
    byId('profile-summary').textContent = '数据画像读取失败';
    byId('profile-quality-status').textContent = error.message;
    byId('profile-metrics').replaceChildren();
    byId('profile-fields').querySelector('tbody').replaceChildren();
    syncProfileDraftSummary();
    byId('profile-empty').hidden = false;
    byId('profile-empty').textContent = error.message;
  }
}

async function preview() {
  closeFieldInspector();
  byId('quality-fields').querySelector('tbody').replaceChildren();
  byId('profile-quality-status').textContent = '正在读取画像…';
  const id = state.selected;
  const table = byId('source-table').value;
  const ticket = ++state.serial;
  for (const id of ['panel-preview','panel-profile','panel-semantics']) byId(id).setAttribute('aria-busy','true');

  state.profileData = null;
  state.profileSourceId = null;
  state.profileTable = null;
  byId('profile-fields').querySelector('tbody').replaceChildren();
  byId('profile-metrics').replaceChildren();
  byId('profile-summary').textContent = '正在分析字段特征…';
  syncProfileDraftSummary();
  byId('profile-empty').hidden = true;
  byId('source-preview').querySelector('thead').replaceChildren();
  byId('source-preview').querySelector('tbody').replaceChildren();
  byId('source-schema').replaceChildren();
  byId('table-row-count').textContent = '读取中…';
  byId('preview-empty').hidden = true;

  try {
    const p = await request(`/api/sources/${encodeURIComponent(id)}/preview?table=${encodeURIComponent(table)}`);
    if (ticket !== state.serial) return;
    byId('table-row-count').textContent = `${fmt(p.row_count)} 行 · ${fmt(p.columns.length)} 列`;

    byId('source-schema').replaceChildren(
      ...p.columns.map((c) => {
        const chip = el('span', 'schema-chip');
        chip.title = `原始列名：${c.original_name}${c.primary_key ? ' · 主键' : ''}`;
        chip.append(
          el('span', '', c.name),
          el('small', '', (c.declared_type || c.type || '未知类型') + (c.primary_key ? ' · PK' : ''))
        );
        return chip;
      })
    );

    const headRow = el('tr');
    headRow.append(...p.columns.map(c => { const th = el('th',''); th.append(el('span','',c.name),el('small','preview-column-type',c.declared_type || c.type || '未知类型')); return th; }));
    byId('source-preview').querySelector('thead').append(headRow);
    byId('source-preview').querySelector('tbody').replaceChildren(
      ...p.rows.map((r) => {
        const tr = el('tr');
        tr.append(
          ...r.map((value) => {
            const td = el('td', value === null ? 'cell-null' : '', value === null ? 'NULL' : String(value));
            td.title = td.textContent;
            return td;
          })
        );
        return tr;
      })
    );
    byId('preview-empty').hidden = p.rows.length > 0;
    byId('preview-empty').textContent = '此表没有记录。';
  } catch (error) {
    if (ticket === state.serial) {
      byId('table-row-count').textContent = '读取失败';
      byId('preview-empty').hidden = false;
      byId('preview-empty').textContent = error.message;
    }
  }
  if (ticket === state.serial) {
    byId('panel-preview').setAttribute('aria-busy','false');
    try { await loadProfile(id, table, ticket); }
    finally {
      if (ticket === state.serial) for (const panelId of ['panel-profile','panel-semantics']) byId(panelId).setAttribute('aria-busy','false');
    }
  }
}

async function selectSource(id, trigger = null, allowBusy = false) {
  if (!id) return;
  if (state.busy && !allowBusy) {
    showBusyNotice();
    byId('source-switch').value = state.selected || '';
    return;
  }
  const previousTable = state.selected === id ? byId('source-table').value : null;
  if (state.selected !== id && profileDrafts.size > 0) {
    const proceed = await showConfirmDialog({
      title: '放弃未保存的语义修改？',
      message: '当前数据源有未保存的字段语义修改，切换数据源将丢弃这些修改。仍要切换吗？',
      confirmText: '放弃修改并切换',
      danger: true,
      trigger,
    });
    if (!proceed) { byId('source-switch').value = state.selected || ''; return; }
    if (state.busy && !allowBusy) {
      showBusyNotice();
      byId('source-switch').value = state.selected || '';
      return;
    }
  }

  if (state.selected !== id) {
    profileDrafts.clear();
    setActiveTab('preview');
    state.profileData = null;
    state.profileSourceId = null;
    state.profileTable = null;
  }
  closeFieldInspector();
  byId('source-actions-menu').open = false;
  setWorkspaceView('detail');
  state.selected = id;
  state.detail = null;
  const ticket = ++state.serial;
  renderList();

  byId('profile-fields').querySelector('tbody').replaceChildren();
  byId('profile-metrics').replaceChildren();
  byId('profile-summary').textContent = '正在分析字段特征…';
  byId('profile-pending').textContent = '';
  byId('profile-empty').hidden = true;
  byId('source-schema').replaceChildren();
  byId('source-preview').querySelector('thead').replaceChildren();
  byId('source-preview').querySelector('tbody').replaceChildren();
  syncProfileDraftControls();

  byId('detail-body').hidden = true;
  byId('detail-empty').hidden = false;
  byId('source-analyze').hidden = true;
  byId('detail-empty-title').textContent = '正在读取数据源…';
  byId('detail-empty-desc').textContent = '';
  byId('detail-empty').setAttribute('aria-busy','true');

  try {
    const data = await request('/api/sources/' + encodeURIComponent(id));
    if (ticket !== state.serial) return;
    state.detail = data;

    byId('detail-title').textContent = data.name;
    byId('detail-title').title = data.name;
    byId('detail-subtitle').textContent = data.filename || '—';
    const stateBadge = byId('detail-state');
    stateBadge.textContent = data.archived ? '已归档' : '可使用';
    stateBadge.className = 'status-badge ' + (data.archived ? 'is-warning' : 'is-success');

    byId('detail-tables').textContent = fmt(data.table_count);
    byId('detail-rows').textContent = fmt(data.row_count);

    const metadata = [
      ['类型', TYPE_LABELS[data.kind] || String(data.kind || '').toUpperCase()],
      ['导入时间', data.created_at ? new Date(data.created_at).toLocaleString('zh-CN') : '—'],
    ];
    byId('source-meta').replaceChildren(
      ...metadata.map(([label, value]) => {
        const item = el('span', 'source-meta-item');
        item.append(el('span', '', label), el('strong', '', value));
        return item;
      })
    );

    byId('source-analyze').hidden = data.archived;
    byId('source-analyze').href = '/?source=' + encodeURIComponent(id) + '#analysis';
    byId('source-edit').hidden = false;
    byId('edit-name').value = data.name;
    const archiveText = data.archived ? '恢复' : '归档';
    byId('source-archive').textContent = archiveText;


    byId('source-table').replaceChildren(
      ...data.tables.map((t) => {
        const opt = el('option', '', t.name);
        opt.value = t.name;
        return opt;
      })
    );
    if (previousTable && data.tables.some(t => t.name === previousTable)) {
      byId('source-table').value = previousTable;
    }
    byId('detail-body').hidden = false;
    byId('detail-empty').hidden = true;
    byId('detail-empty').setAttribute('aria-busy','false');
    await preview();
  } catch (error) {
    if (ticket === state.serial) {
      byId('detail-empty-title').textContent = '数据源读取失败';
      byId('detail-empty-desc').textContent = error.message;
      byId('detail-body').hidden = true;
      byId('detail-empty').hidden = false;
      byId('detail-empty').setAttribute('aria-busy','false');
    }
  }
}

async function refresh(id = state.selected) {
  const initialSelected = state.selected;
  const seq = ++state.refreshSeq;
  const nextSources = await request('/api/sources');
  if (seq !== state.refreshSeq) return;
  state.sources = nextSources;
  renderList();
  const wantedId = state.selected !== initialSelected ? state.selected : id;
  const source = state.sources.find((s) => s.id === wantedId);
  if (source) {
    await selectSource(source.id, null, true);
  } else {
    setWorkspaceView('library');
    state.selected = null;
    state.detail = null;
    state.serial += 1;
    state.profileData = null;
    state.profileSourceId = null;
    state.profileTable = null;
    profileDrafts.clear();
    closeFieldInspector();
    byId('detail-title').textContent = '数据详情';
    byId('detail-title').removeAttribute('title');
    byId('detail-body').hidden = true;
    byId('detail-empty').hidden = false;
    byId('source-analyze').hidden = true;
    byId('detail-empty-title').textContent = '选择一个数据源';
    byId('detail-empty-desc').textContent = '暂无选中的数据源。';
    syncProfileDraftControls();
    renderList();
  }
}

async function saveProfileSemantics() {
  const feedback = (text, tone, transient = false) =>
    showFeedback(byId('profile-save-feedback'), text, tone, {
      transient, floating:false, card:byId('panel-semantics').querySelector('.field-workspace'),
    });
  if (state.busy) {
    showBusyNotice();
    return;
  }
  if (!state.selected || state.profileSourceId !== state.selected || state.profileTable !== byId('source-table').value) {
    feedback('请先选择数据表', 'warning', true);
    return;
  }
  if (profileDrafts.size === 0) {
    feedback('没有待保存的字段设置', 'warning', true);
    return;
  }
  const sourceId = state.selected;
  const snapshot = [...profileDrafts.entries()];
  const updates = snapshot.map(([, v]) => v);
  state.savingSemantics = true;
  setBusy(true);
  feedback('正在保存字段语义…', 'pending');
  try {
    const profile = await jsonRequest(`/api/sources/${encodeURIComponent(sourceId)}/semantics`, 'PUT', { updates });
    if (state.selected === sourceId) {
      for (const [k, v] of snapshot) {
        if (profileDrafts.get(k) === v) profileDrafts.delete(k);
      }
      renderProfile(profile, byId('source-table').value);
      feedback('字段语义已保存', 'success', true);
    }
  } catch (error) {
    feedback('字段语义保存失败：' + error.message, 'error');
  } finally {
    state.savingSemantics = false;
    setBusy(false);
  }
}

// Import Modal Logic
const importDialog = byId('source-import-dialog');
const sourceFileInput = byId('source-file');
const sourceFileName = byId('source-file-name');
const importDropzone = byId('source-dropzone');

function getActiveImportFile() {
  return state.droppedFile || sourceFileInput.files?.[0] || null;
}

function syncImportFileDisplay() {
  const file = getActiveImportFile();
  sourceFileName.textContent = file?.name || '未选择文件';
  const restoring = Boolean(file?.name.toLowerCase().endsWith('.zip'));
  byId('source-upload-button').textContent = restoring ? '恢复备份' : '导入数据';
  byId('source-name').placeholder = restoring ? '默认使用备份中的名称' : '默认使用文件名';
}

function setImportDialogError(text) {
  showFeedback(byId('source-import-error'), text, 'error', {transient:true});
}

function hideImportDraftConfirm() {
  const bar = byId('source-import-draft-confirm');
  if (bar) bar.hidden = true;
}

function openImportDialog() {
  if (state.busy) return showBusyNotice();
  state.droppedFile = null;
  byId('source-upload').reset();
  syncImportFileDisplay();
  setImportDialogError('');
  hideImportDraftConfirm();
  byId('source-import-progress').hidden = true;
  importDialog.showModal();
  sourceFileInput.focus();
}

function closeImportDialog(discard = true) {
  if (state.busy) return showBusyNotice();
  hideImportDraftConfirm();
  if (discard) {
    state.droppedFile = null;
    byId('source-upload').reset();
    syncImportFileDisplay();
    setImportDialogError('');
  }
  if (importDialog.open) importDialog.close();
}

sourceFileInput.addEventListener('change', () => {
  state.droppedFile = null;
  syncImportFileDisplay();
  setImportDialogError('');
  hideImportDraftConfirm();
});

importDropzone.addEventListener('dragover', (event) => {
  event.preventDefault();
  importDropzone.classList.add('is-dragover');
});

importDropzone.addEventListener('dragleave', () => {
  importDropzone.classList.remove('is-dragover');
});

importDropzone.addEventListener('drop', (event) => {
  event.preventDefault();
  importDropzone.classList.remove('is-dragover');
  const file = event.dataTransfer?.files?.[0];
  if (file) {
    state.droppedFile = file;
    syncImportFileDisplay();
    setImportDialogError('');
    hideImportDraftConfirm();
  }
});

byId('open-import-dialog').addEventListener('click', openImportDialog);
byId('source-import-close').addEventListener('click', () => closeImportDialog(true));
byId('source-import-cancel').addEventListener('click', () => closeImportDialog(true));
byId('source-import-draft-cancel').addEventListener('click', () => {
  hideImportDraftConfirm();
  byId('source-upload-button')?.focus();
});
byId('source-import-draft-proceed').addEventListener('click', () => {
  void runImportSubmit(true);
});
importDialog.addEventListener('cancel', (event) => {
  if (state.busy) {
    event.preventDefault();
    showBusyNotice();
    return;
  }
  closeImportDialog(true);
});
importDialog.addEventListener('click', (event) => {
  if (event.target === importDialog) closeImportDialog(true);
});
importDialog.addEventListener('close', () => {
  hideImportDraftConfirm();
  setImportDialogError('');
  if (!state.busy) byId('open-import-dialog')?.focus();
});

async function runImportSubmit(confirmDiscardDrafts = false) {
  if (state.busy) return showBusyNotice();
  const file = getActiveImportFile();
  if (!file) {
    setImportDialogError('请选择要导入的数据文件。');
    return;
  }
  const suffix = file.name.split('.').pop().toLowerCase();
  if (!['csv', 'xlsx', 'db', 'sqlite', 'sqlite3', 'zip'].includes(suffix)) {
    setImportDialogError('请选择 CSV、XLSX、SQLite 或数据源备份 ZIP 文件。');
    return;
  }
  const restoring = suffix === 'zip';
  const maxMiB = restoring ? 72 : ['db', 'sqlite', 'sqlite3'].includes(suffix) ? 50 : 10;
  if (file.size === 0 || file.size > maxMiB * 1024 * 1024) {
    setImportDialogError(`请选择不超过 ${maxMiB} MiB 的非空文件。`);
    return;
  }

  if (profileDrafts.size > 0 && !confirmDiscardDrafts) {
    setImportDialogError('');
    byId('source-import-draft-confirm').hidden = false;
    byId('source-import-draft-cancel')?.focus();
    return;
  }

  hideImportDraftConfirm();
  setImportDialogError('');
  const progress = byId('source-import-progress');
  progress.textContent = restoring ? '正在校验备份并恢复数据源…' : '正在导入并识别字段类型…';
  progress.hidden = false;
  const uploadButton = byId('source-upload-button');
  uploadButton.setAttribute('aria-busy','true');
  setBusy(true);

  let importedResult = null;
  try {
    const q = new URLSearchParams({ filename: file.name });
    const customName = byId('source-name').value.trim();
    if (customName) q.set('name', customName);

    importedResult = await request('/api/sources/import?' + q.toString(), {
      method: 'POST',
      headers: { 'Content-Type': 'application/octet-stream' },
      body: file,
    });

    state.droppedFile = null;
    byId('source-upload').reset();
    syncImportFileDisplay();
    progress.hidden = true;
    profileDrafts.clear();
    state.profileData = null;
    state.profileSourceId = null;
    state.profileTable = null;
    byId('profile-fields').querySelector('tbody').replaceChildren();
    byId('profile-metrics').replaceChildren();
    byId('profile-summary').textContent = '导入完成，正在刷新数据源列表…';
    byId('profile-pending').textContent = '';
    byId('profile-empty').hidden = true;
    syncProfileDraftControls();
    if (importDialog.open) importDialog.close();
  } catch (error) {
    progress.hidden = true;
    uploadButton.setAttribute('aria-busy','false');
    setImportDialogError((restoring ? '恢复失败：' : '导入失败：') + error.message);
    setBusy(false);
    return;
  }

  try {
    await refresh(importedResult.id);
    message(
      `${restoring ? '恢复成功：' : '导入成功：'}${importedResult.name}，${fmt(importedResult.row_count)} 行数据。`,
      'success'
    );
  } catch (refreshError) {
    message(
      `${restoring ? '恢复成功：' : '导入成功：'}${importedResult.name}，但列表刷新失败：${refreshError.message}`,
      'warning'
    );
  } finally {
    uploadButton.setAttribute('aria-busy','false');
    setBusy(false);
    if (!importDialog.open && document.activeElement === document.body) byId('open-import-dialog')?.focus({preventScroll:true});
  }
}

byId('source-upload').addEventListener('submit', (event) => {
  event.preventDefault();
  void runImportSubmit(false);
});

// Update / Archive / Rename
async function updateSource(changes) {
  if (state.busy) { showBusyNotice(); return false; }
  if (!state.detail) {
    pageWarning('请先选择数据源');
    return false;
  }
  showFeedback(byId('rename-error'), '');
  const id = state.detail.id;
  setBusy(true);
  message('');
  let updated = null;
  try {
    updated = await jsonRequest('/api/sources/' + encodeURIComponent(id), 'PUT', changes);
  } catch (error) {
    if (byId('panel-manage').open) {
      showFeedback(byId('rename-error'), error.message, 'error', {transient:true});
    } else {
      message('更新失败：' + error.message, 'error');
    }
    setBusy(false);
    return false;
  }

  const nextName = updated?.name ?? changes.name ?? state.detail.name;
  const nextArchived = updated?.archived ?? (changes.archived !== undefined ? Boolean(changes.archived) : state.detail.archived);
  state.detail = { ...state.detail, name: nextName, archived: nextArchived };
  state.sources = state.sources.map((s) => (s.id === id ? { ...s, name: nextName, archived: nextArchived } : s));
  byId('detail-title').textContent = nextName;
  byId('detail-title').title = nextName;
  const stateBadge = byId('detail-state');
  stateBadge.textContent = nextArchived ? '已归档' : '可使用';
  stateBadge.className = 'status-badge ' + (nextArchived ? 'is-warning' : 'is-success');
  byId('source-analyze').hidden = nextArchived;
  byId('edit-name').value = nextName;
  const archiveText = nextArchived ? '恢复' : '归档';
  byId('source-archive').textContent = archiveText;

  renderList();

  try {
    await refresh(id);
    message('数据源已更新。', 'success');
  } catch (refreshError) {
    message('数据源更改已保存，但刷新列表失败：' + refreshError.message, 'warning');
  } finally {
    setBusy(false);
  }
  return true;
}

byId('source-edit').addEventListener('submit', (event) => {
  event.preventDefault();
  void updateSource({ name: byId('edit-name').value.trim() }).then(ok => { if (ok && byId('panel-manage').open) byId('panel-manage').close(); });
});

const handleArchiveToggle = () => {
  if (state.detail) void updateSource({ archived: !state.detail.archived });
};
byId('source-archive').addEventListener('click', (event) => {
  closeSourceActionMenu(event.currentTarget);
  handleArchiveToggle();
});


// Delete Dialog
function deleteStat(label, value, detailText = '') {
  const item = el('div', 'source-delete-stat');
  item.append(el('span', '', label), el('strong', '', value));
  if (detailText) item.append(el('small', '', detailText));
  return item;
}

async function openDeleteDialog(trigger = byId('source-delete')) {
  if (state.busy) return showBusyNotice();
  if (!state.detail) {
    pageWarning('请先选择数据源');
    return;
  }
  const sourceId = state.detail.id;
  const sourceNameSnapshot = state.detail.name;
  setBusy(true);
  message('正在检查关联资源…', 'pending');
  state.deleteCanProceed = false;
  state.pendingDeleteTarget = null;

  try {
    const data = await request(`/api/sources/${encodeURIComponent(sourceId)}/dependencies`);
    if (state.selected !== sourceId) return;

    const refs = data.references || {};
    const conversations = refs.conversations || {};
    const datasets = refs.evaluation_datasets || {};
    const reports = refs.evaluation_reports || {};
    const active = data.active || {};

    byId('source-delete-source').textContent =
      `${data.source?.name || state.detail.name} · ${data.source?.filename || state.detail.filename || ''}`;

    const otherActiveCount = Object.entries(active)
      .filter(([key]) => !['analysis', 'evaluation'].includes(key))
      .reduce((n, [, v]) => n + Number(v || 0), 0);

    byId('source-delete-summary').replaceChildren(
      deleteStat('关联会话', `${fmt(conversations.conversations || 0)} 个`, `${fmt(conversations.turns || 0)} 轮历史记录`),
      deleteStat('自定义测试集', `${fmt(datasets.count || 0)} 个`, (datasets.names || []).slice(0, 3).join('、')),
      deleteStat('评估报告', `${fmt(reports.count || 0)} 份`),
      deleteStat('运行中分析', `${fmt(active.analysis || 0)} 个`),
      deleteStat('运行中评估', `${fmt(active.evaluation || 0)} 个`),
      deleteStat('其他数据源任务', `${fmt(otherActiveCount)} 个`)
    );

    const blocked = Number(data.active_total || 0) > 0;
    const activeAlert = byId('source-delete-active');
    activeAlert.hidden = false;
    activeAlert.className = 'page-notice ' + (blocked ? 'is-warning' : 'is-success');
    activeAlert.textContent = blocked
      ? '当前有任务正在使用此数据源。请等待分析或评估结束后再删除。'
      : '当前没有运行中的任务，可以安全删除。';

    state.deleteCanProceed = !blocked;
    state.pendingDeleteTarget = blocked ? null : { id: sourceId, name: data.source?.name || sourceNameSnapshot };
    byId('source-delete-confirm').textContent = '永久删除数据源';
    byId('source-delete-confirm').disabled = false;
    byId('source-delete-progress').hidden = true;
    byId('source-delete-dialog').showModal();
    byId('source-delete-cancel').focus();
    message('');
  } catch (error) {
    message('无法检查数据源关联：' + error.message, 'error');
  } finally {
    setBusy(false);
  }
}

async function confirmDeleteSource() {
  const target = state.pendingDeleteTarget;
  if (state.busy) {
    showBusyNotice();
    return;
  }
  if (!target || !state.deleteCanProceed) {
    showFeedback(byId('source-message'), '当前有任务正在使用此数据源，请等待任务结束后再删除', 'warning', {transient:true, floating:true, card:byId('source-delete-dialog')});
    return;
  }
  if (state.selected !== target.id || state.detail?.id !== target.id) {
    byId('source-delete-dialog').close();
    message('当前选中数据源已变化，已取消删除操作。', 'warning');
    return;
  }
  const sourceId = target.id;
  const sourceName = target.name;
  setBusy(true);
  byId('source-delete-confirm').disabled = true;
  const controls = [byId('source-delete-cancel'), byId('source-delete-close')];
  controls.forEach((btn) => { btn.disabled = true; });
  byId('source-delete-progress').textContent = '正在删除数据源…';
  byId('source-delete-progress').hidden = false;
  message('正在永久删除数据源…', 'pending');

  try {
    await jsonRequest('/api/sources/' + encodeURIComponent(sourceId), 'DELETE', { confirmed: true });
    byId('source-delete-dialog').close();
    state.deleteCanProceed = false;
    state.pendingDeleteTarget = null;
    profileDrafts.clear();
    state.profileData = null;
    state.profileSourceId = null;
    state.selected = null;
    state.detail = null;
    state.serial += 1;
    setWorkspaceView('library');

    try {
      await refresh('');
      message(`已永久删除 ${sourceName}。历史会话、测试集和评估报告已保留。`, 'success');
    } catch (_) {
      byId('detail-body').hidden = true;
      byId('source-edit').hidden = true;
      byId('source-analyze').hidden = true;
      byId('detail-empty').hidden = false;
      byId('detail-empty-title').textContent = '请刷新数据源列表';
      byId('detail-empty-desc').textContent = '数据源已删除，但列表刷新失败。';
      message('数据源已删除，但列表刷新失败，请手动刷新。', 'warning');
    }
  } catch (error) {
    const activeEl = byId('source-delete-active');
    showFeedback(activeEl, error.message, 'error', {transient:true});
    if (error.message.includes('运行中的任务')) state.deleteCanProceed = false;
  } finally {
    byId('source-delete-progress').hidden = true;
    controls.forEach((btn) => { btn.disabled = false; });
    setBusy(false);
    if (byId('source-delete-dialog').open) byId('source-delete-cancel').focus();
  }
}

// Export Dialog
const exportDialog = byId('source-export-dialog');
let lastExportTrigger = byId('source-export');

function openExportDialog(trigger) {
  if (state.busy) return showBusyNotice();
  if (!state.detail) {
    pageWarning('请先选择数据源');
    return;
  }
  lastExportTrigger = closeSourceActionMenu(trigger || byId('source-export'));
  byId('source-export-name').textContent = state.detail.name;
  showFeedback(byId('source-export-error'), '');
  byId('source-export-progress').hidden = true;
  exportDialog.showModal();
  byId('source-export-db').focus();
}

function closeExportDialog() {
  if (exportDialog.open) exportDialog.close();
}

byId('source-export').addEventListener('click', (e) => openExportDialog(e.currentTarget));

byId('source-export-close').addEventListener('click', closeExportDialog);
byId('source-export-cancel').addEventListener('click', closeExportDialog);
exportDialog.addEventListener('close', () => {
  showFeedback(byId('source-export-error'), '');
  if (!state.busy) lastExportTrigger?.focus();
});
exportDialog.addEventListener('click', (event) => {
  if (event.target === exportDialog) closeExportDialog();
});

async function downloadSource(fmtExt) {
  if (state.busy) return showBusyNotice();
  if (!state.detail) {
    pageWarning('请先选择数据源');
    return;
  }
  const errorNode = byId('source-export-error');
  showFeedback(errorNode, '');
  if (fmtExt === 'zip' && profileDrafts.size) {
    showFeedback(errorNode, '请先保存字段语义修改，再创建完整备份。', 'error', {transient:true});
    return;
  }
  const id = state.detail.id;
  const name = state.detail.name.replace(/[\\/:*?"<>|]/g, '_').slice(0, 80) || 'source';
  setBusy(true);
  const buttons = [
    byId('source-export-db'),
    byId('source-export-zip'),
  ];
  buttons.forEach((btn) => { btn.disabled = true; });
  const progress = byId('source-export-progress');
  progress.textContent = fmtExt === 'zip' ? '正在生成备份…' : '正在导出数据库…';
  progress.hidden = false;
  message(fmtExt === 'zip' ? '正在生成完整数据源备份…' : '正在导出数据库…', 'pending');

  let objectUrl = null;
  try {
    const response = await fetch(`/api/sources/${encodeURIComponent(id)}/export/${fmtExt}`, { cache: 'no-store' });
    if (!response.ok) {
      const err = await response.json().catch(() => ({}));
      throw new Error(err.detail || '导出请求失败');
    }
    const blob = await response.blob();
    objectUrl = URL.createObjectURL(blob);
    const link = el('a');
    link.href = objectUrl;
    link.download = name + (fmtExt === 'zip' ? '-backup.zip' : '.db');
    document.body.append(link);
    link.click();
    link.remove();
    const urlToRevoke = objectUrl;
    window.setTimeout(() => URL.revokeObjectURL(urlToRevoke), 1000);
    objectUrl = null;
    exportDialog.close();
    message(fmtExt === 'zip' ? '备份生成成功，已开始下载。' : '数据库导出成功，已开始下载。', 'success');
  } catch (error) {
    if (exportDialog.open) {
      showFeedback(errorNode, error.message, 'error', {transient:true});
    } else {
      pageWarning(error.message, 'error');
    }
  } finally {
    if (objectUrl) URL.revokeObjectURL(objectUrl);
    progress.hidden = true;
    buttons.forEach((btn) => { btn.disabled = false; });
    setBusy(false);
    if (exportDialog.open) byId('source-export-cancel').focus();
    else lastExportTrigger?.focus();
  }
}

byId('source-export-db').addEventListener('click', () => void downloadSource('db'));
byId('source-export-zip').addEventListener('click', () => void downloadSource('zip'));

let lastDeleteTrigger = byId('source-delete');
byId('source-delete').addEventListener('click', (e) => {
  lastDeleteTrigger = closeSourceActionMenu(e.currentTarget);
  void openDeleteDialog(lastDeleteTrigger);
});

byId('source-delete-confirm').addEventListener('click', () => void confirmDeleteSource());
byId('source-delete-cancel').addEventListener('click', () => {
  if (state.busy) return showBusyNotice();
  byId('source-delete-dialog').close();
});
byId('source-delete-close').addEventListener('click', () => {
  if (state.busy) return showBusyNotice();
  byId('source-delete-dialog').close();
});
byId('source-delete-dialog').addEventListener('click', (event) => {
  if (event.target !== byId('source-delete-dialog')) return;
  if (state.busy) return showBusyNotice();
  byId('source-delete-dialog').close();
});
byId('source-delete-dialog').addEventListener('cancel', (event) => {
  if (state.busy) { event.preventDefault(); showBusyNotice(); }
});
byId('source-delete-dialog').addEventListener('close', () => {
  showFeedback(byId('source-delete-active'), '');
  state.deleteCanProceed = false;
  state.pendingDeleteTarget = null;
  byId('source-delete-confirm').disabled = true;
  if (!state.busy && state.detail) lastDeleteTrigger?.focus();
});

byId('sources-tab-semantics').addEventListener('click', () => setActiveTab('semantics'));
byId('sources-tab-preview').addEventListener('click', () => setActiveTab('preview'));
byId('sources-tab-profile').addEventListener('click', () => setActiveTab('profile'));
let lastManageTrigger = byId('sources-tab-manage');
byId('sources-tab-manage').addEventListener('click', (event) => {
  if (state.busy) return showBusyNotice();
  if (!state.detail) {
    pageWarning('请先选择数据源');
    return;
  }
  lastManageTrigger = closeSourceActionMenu(event.currentTarget);
  byId('edit-name').value = state.detail.name;
  showFeedback(byId('rename-error'), '');
  byId('panel-manage').showModal();
});
byId('panel-manage').addEventListener('close', () => {
  showFeedback(byId('rename-error'), '');
  lastManageTrigger?.focus();
});
byId('rename-close').addEventListener('click', () => {
  if (state.busy) return showBusyNotice();
  byId('panel-manage').close();
});
byId('panel-manage').addEventListener('cancel', event => {
  if (state.busy) { event.preventDefault(); showBusyNotice(); }
});
fieldClose.addEventListener('click', () => closeFieldInspector({restoreFocus:true}));
fieldDrawer.addEventListener('cancel', event => {
  event.preventDefault();
  closeFieldInspector({restoreFocus:true});
});
fieldInspector.addEventListener('keydown', event => {
  if (event.key === 'Escape' && !fieldDrawer.open) {
    event.preventDefault(); event.stopPropagation();
    closeFieldInspector({restoreFocus:true});
  }
});
byId('source-back').addEventListener('click', () => void returnToLibrary());
byId('source-switch').addEventListener('change', () => {
  void selectSource(byId('source-switch').value, byId('source-switch'));
});
byId('library-active').addEventListener('click', () => setLibraryFilter('active'));
byId('library-archived').addEventListener('click', () => setLibraryFilter('archived'));
document.addEventListener('click', event => {
  if (event.target.closest('dialog')) return;
  for (const menu of document.querySelectorAll('.source-row-menu[open], #source-actions-menu[open]')) {
    if (!menu.contains(event.target) && !document.querySelector('dialog[open]')) menu.open = false;
  }
});
document.addEventListener('keydown', event => {
  if (event.key !== 'Escape' || document.querySelector('dialog[open]')) return;
  for (const menu of document.querySelectorAll('.source-row-menu[open], #source-actions-menu[open]')) {
    menu.open = false; menu.querySelector('summary')?.focus();
  }
});

byId('source-table').addEventListener('change', () => void preview());
byId('profile-save').addEventListener('click', () => void saveProfileSemantics());
byId('source-analyze').addEventListener('click', event => {
  if (state.busy) { event.preventDefault(); showBusyNotice(); }
});
async function refreshWithLock(errorPrefix) {
  if (state.busy) return showBusyNotice();
  setBusy(true);
  try { await refresh(); }
  catch (error) { message(errorPrefix + error.message, 'error'); }
  finally { setBusy(false); }
}
byId('source-search').addEventListener('input', renderList);
// Fixed-position row menus escape the scroll clip; close when their anchor moves.
const closeLibraryMenus = () => {
  for (const menu of document.querySelectorAll('.source-row-menu[open]')) menu.open = false;
};
for (const id of ['active-source-group','archived-source-group']) {
  byId(id).addEventListener('scroll', closeLibraryMenus, {passive:true});
}
document.querySelector('.page-scroll')?.addEventListener('scroll', closeLibraryMenus, {passive:true});

setActiveTab('preview');
const ready = refreshWithLock('加载失败：');
const guard = createLeaveGuard({
  scope, busy: () => state.busy, dirty: () => profileDrafts.size > 0,
  confirm: () => showConfirmDialog({title: '离开当前页面？',
    message: '当前数据源有未保存的字段语义修改，离开页面将丢失这些修改。确定离开吗？',
    confirmText: '放弃修改并离开', danger: true}),
});
return {
  ready, ...guard,
  activate() { scope.activate(); },
  deactivate() { scope.deactivate(); },
  destroy() {
    if (scope.destroyed) return;
    fieldInspectorResize.disconnect();
    closeFieldInspector();
    scope.destroy(); state.serial++; state.refreshSeq++;
    profileDrafts.clear(); state.droppedFile = null;
  },
};
}
