import { jsonRequest, request } from './api.js';

const COLLAPSE_KEY_PREFIX = 'datalens:v2:collapsed:';
const FOLDER_KEY_PREFIX = 'datalens:v2:folder-collapsed:';
const PIN_ORDER_KEY = 'datalens:v2:sidebar-pin-order';
const SECTION_ORDER_KEY = 'datalens:v2:sidebar-section-order';
const DEFAULT_SECTION_ORDER = ['pinned', 'datasets', 'recent'];

function readSectionOrder() {
  try {
    const order = JSON.parse(localStorage.getItem(SECTION_ORDER_KEY));
    if (Array.isArray(order) && order.length === DEFAULT_SECTION_ORDER.length &&
        DEFAULT_SECTION_ORDER.every(key => order.includes(key))) return order;
  } catch (_) {
    /* stored preference is optional */
  }
  return [...DEFAULT_SECTION_ORDER];
}

function readPinOrder() {
  try {
    const keys = JSON.parse(localStorage.getItem(PIN_ORDER_KEY) || '[]');
    return Array.isArray(keys) ? [...new Set(keys.filter(key => typeof key === 'string'))] : [];
  } catch (_) {
    return [];
  }
}

export function readCollapsedState(section, fallback = false) {
  try {
    const val = localStorage.getItem(COLLAPSE_KEY_PREFIX + section);
    if (val === null) return fallback;
    return val === '1';
  } catch (_) {
    return fallback;
  }
}

export function writeCollapsedState(section, collapsed) {
  try {
    localStorage.setItem(COLLAPSE_KEY_PREFIX + section, collapsed ? '1' : '0');
  } catch (_) {
    /* ignore */
  }
}

export function readFolderCollapsed(groupId) {
  try {
    return localStorage.getItem(FOLDER_KEY_PREFIX + groupId) === '1';
  } catch (_) {
    return false;
  }
}

export function writeFolderCollapsed(groupId, collapsed) {
  try {
    localStorage.setItem(FOLDER_KEY_PREFIX + groupId, collapsed ? '1' : '0');
  } catch (_) {
    /* ignore */
  }
}

export class SidebarStore {
  constructor() {
    this.groups = [];
    this.sessions = [];
    this.listReady = false;
    this.loadError = null;
    this._refreshSeq = 0;
    this._filterText = '';
    this.searchFolderCollapsed = new Map();
    this.pinOrder = readPinOrder();
    this.sectionOrder = readSectionOrder();
    this.collapsed = {
      datasets: readCollapsedState('datasets', false),
      pinned: readCollapsedState('pinned', false),
      recent: readCollapsedState('recent', false),
    };
  }

  get filterText() {
    return this._filterText;
  }

  set filterText(value) {
    const next = String(value ?? '');
    this._filterText = next;
    if (!next.trim() && this.searchFolderCollapsed.size > 0) {
      this.searchFolderCollapsed.clear();
    }
  }

  getFolderCollapsed(groupId) {
    return this.filterText.trim()
      ? this.searchFolderCollapsed.get(groupId) ?? false
      : readFolderCollapsed(groupId);
  }

  setFolderCollapsed(groupId, collapsed) {
    const next = Boolean(collapsed);
    if (this._filterText.trim()) {
      this.searchFolderCollapsed.set(groupId, next);
      return next;
    }
    writeFolderCollapsed(groupId, next);
    return next;
  }

  revealFolder(groupId) {
    this.setFolderCollapsed(groupId, false);
    this.setSectionCollapsed(this.pinOrder.includes('folder:' + groupId) ? 'pinned' : 'datasets', false);
  }

  setSectionCollapsed(section, collapsed) {
    this.collapsed[section] = Boolean(collapsed);
    writeCollapsedState(section, this.collapsed[section]);
  }

  toggleSection(section) {
    this.setSectionCollapsed(section, !this.collapsed[section]);
    return this.collapsed[section];
  }

  moveSection(key, targetKey, after) {
    const from = this.sectionOrder.indexOf(key);
    const target = this.sectionOrder.indexOf(targetKey);
    if (from < 0 || target < 0 || from === target) return false;
    const to = target - Number(from < target) + Number(after);
    if (to === from) return false;
    const order = [...this.sectionOrder];
    order.splice(from, 1);
    order.splice(to, 0, key);
    this.sectionOrder = order;
    try { localStorage.setItem(SECTION_ORDER_KEY, JSON.stringify(order)); } catch (_) { /* optional preference */ }
    return true;
  }

  orderedPins(sessions, folders) {
    const entries = [
      ...sessions.filter(session => session.pinned)
        .sort((a, b) => (b.pinned_at || '').localeCompare(a.pinned_at || '') || a.session_id.localeCompare(b.session_id))
        .map(session => ({ key: 'session:' + session.session_id, session })),
      ...folders.map(folder => ({ key: 'folder:' + folder.id, folder }))
        .filter(entry => this.pinOrder.includes(entry.key)),
    ];
    const rank = new Map(this.pinOrder.map((key, index) => [key, index]));
    return entries.sort((a, b) => (rank.get(a.key) ?? -1) - (rank.get(b.key) ?? -1));
  }

  movePin(key, targetKey = null, after = false) {
    if (key === targetKey) return;
    const order = this.orderedPins(this.sessions, this.groups).map(entry => entry.key).filter(item => item !== key);
    const index = order.indexOf(targetKey);
    order.splice(index < 0 ? (after ? order.length : 0) : index + Number(after), 0, key);
    this.savePinOrder(order);
  }

  removePin(key) {
    this.savePinOrder(this.pinOrder.filter(item => item !== key));
  }

  savePinOrder(order) {
    this.pinOrder = order;
    try { localStorage.setItem(PIN_ORDER_KEY, JSON.stringify(order)); } catch (_) { /* optional preference */ }
  }

  async refresh(fetchers = null) {
    const seq = ++this._refreshSeq;
    const fetchSessions = fetchers?.fetchSessions || (() => request('/api/conversations'));
    const fetchGroups = fetchers?.fetchGroups || (() => request('/api/conversation-groups'));
    try {
      const [sessions, groupsPayload] = await Promise.all([fetchSessions(), fetchGroups()]);
      if (seq !== this._refreshSeq) {
        return { stale: true, sessions: this.sessions, groups: this.groups };
      }
      this.sessions = Array.isArray(sessions) ? sessions : [];
      this.groups = Array.isArray(groupsPayload?.items) ? groupsPayload.items : [];
      this.listReady = true;
      this.loadError = null;
      return { stale: false, sessions: this.sessions, groups: this.groups };
    } catch (error) {
      if (seq !== this._refreshSeq) {
        return { stale: true, sessions: this.sessions, groups: this.groups };
      }
      this.listReady = false;
      this.loadError = error?.message || '加载失败';
      throw error;
    }
  }

  async createGroup(name) {
    const res = await jsonRequest('/api/conversation-groups', 'POST', { name });
    return res.group;
  }

  async renameGroup(groupId, name) {
    const res = await jsonRequest('/api/conversation-groups/' + encodeURIComponent(groupId), 'PATCH', { name });
    return res.group;
  }

  async deleteGroup(groupId) {
    return request('/api/conversation-groups/' + encodeURIComponent(groupId), { method: 'DELETE' });
  }

  async updateSessionMeta(sessionId, patch) {
    return jsonRequest('/api/conversations/' + encodeURIComponent(sessionId), 'PATCH', patch);
  }

  getFilteredSessions(sources = []) {
    const q = this.filterText.trim().toLocaleLowerCase();
    if (!q) return this.sessions;
    return this.sessions.filter((s) => {
      const srcName = sources.find((x) => x.id === s.source_id)?.name || s.source_name || '';
      const grpName = s.group_name || '';
      return `${s.title} ${srcName} ${grpName}`.toLocaleLowerCase().includes(q);
    });
  }

  buildView(sources = []) {
    const filtered = this.getFilteredSessions(sources);
    const q = this.filterText.trim().toLocaleLowerCase();

    const datasets = this.groups
      .map((group) => {
        const members = filtered.filter((s) => s.group_id === group.id);
        const matchesGroupName = q && group.name.toLocaleLowerCase().includes(q);
        if (q && !matchesGroupName && members.length === 0) return null;
        return {
          ...group,
          sessions: matchesGroupName && members.length === 0
            ? this.sessions.filter((s) => s.group_id === group.id)
            : members,
          collapsed: this.getFolderCollapsed(group.id),
        };
      })
      .filter(Boolean);

    const pinned = this.orderedPins(filtered, datasets);
    const recent = filtered.filter((session) => !session.pinned);

    return {
      datasets: datasets.filter(folder => !this.pinOrder.includes('folder:' + folder.id)),
      pinned,
      recent,
      collapsed: { ...this.collapsed },
      hasFilter: Boolean(q),
    };
  }
}
