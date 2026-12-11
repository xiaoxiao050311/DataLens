import { jsonRequest, request } from './api.js';

const COLLAPSE_KEY_PREFIX = 'datalens:v2:collapsed:';
const FOLDER_KEY_PREFIX = 'datalens:v2:folder-collapsed:';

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

  setFolderCollapsed(groupId, collapsed) {
    const next = Boolean(collapsed);
    if (this._filterText.trim()) {
      this.searchFolderCollapsed.set(groupId, next);
      return next;
    }
    writeFolderCollapsed(groupId, next);
    return next;
  }

  setSectionCollapsed(section, collapsed) {
    this.collapsed[section] = Boolean(collapsed);
    writeCollapsedState(section, this.collapsed[section]);
  }

  toggleSection(section) {
    this.setSectionCollapsed(section, !this.collapsed[section]);
    return this.collapsed[section];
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
          collapsed: q ? (this.searchFolderCollapsed.get(group.id) ?? false) : readFolderCollapsed(group.id),
        };
      })
      .filter(Boolean);

    const pinned = filtered
      .filter((s) => Boolean(s.pinned))
      .sort((a, b) => {
        const pa = a.pinned_at || '';
        const pb = b.pinned_at || '';
        if (pa !== pb) return pb.localeCompare(pa);
        return String(a.session_id).localeCompare(String(b.session_id));
      });

    const recent = filtered.filter((session) => !session.pinned);

    return {
      datasets,
      pinned,
      recent,
      collapsed: { ...this.collapsed },
      hasFilter: Boolean(q),
    };
  }
}
