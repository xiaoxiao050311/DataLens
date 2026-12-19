import { snapshotStringify } from './api.js';
import { renderMarkdownAnswer } from './markdown.js';

function makeClientRunId() {
  return 'run-' + Date.now() + '-' + Math.random().toString(36).slice(2, 8);
}

export class EvidenceStore {
  constructor() {
    this.byKey = new Map();
    this.order = [];
    this.activeKey = null;
    this.activeTab = 'results';
    this.activeQueryRawIndex = new Map();
    this.completedBannerKey = null;
  }

  static turnKey(sessionId, turnId) {
    return `turn:${sessionId || 'anon'}:${turnId}`;
  }

  static runKey(runId) {
    return `live:${runId}`;
  }

  clear() {
    this.byKey.clear();
    this.order = [];
    this.activeKey = null;
    this.activeQueryRawIndex.clear();
    this.completedBannerKey = null;
  }

  loadSessionTurns(sessionId, turns) {
    this.clear();
    for (const turn of turns || []) {
      this.upsertSavedTurn(sessionId, turn);
    }
  }

  prependOlderTurns(sessionId, olderTurns) {
    const newKeys = [];
    for (const turn of olderTurns || []) {
      const key = EvidenceStore.turnKey(sessionId, turn.id);
      if (!this.byKey.has(key)) {
        this.byKey.set(key, this._buildSavedRecord(sessionId, turn));
        newKeys.push(key);
      }
    }
    this.order = [...newKeys, ...this.order];
  }

  _buildSavedRecord(sessionId, turn) {
    const scratch = document.createElement('div');
    const parsed = renderMarkdownAnswer(scratch, turn.answer || '', {
      collapseTablesAsAnchors: false,
    });
    const rawQueries = Array.isArray(turn.query_results) ? turn.query_results : [];
    const successfulQueries = rawQueries
      .map((query, rawIndex) => ({ query, rawIndex }))
      .filter(({ query }) => query && query.status === 'success');

    return {
      key: EvidenceStore.turnKey(sessionId, turn.id),
      isLive: false,
      sessionId,
      turnId: turn.id,
      turn,
      question: turn.question || '',
      createdAt: turn.created_at || '',
      rawQueries,
      successfulQueries,
      legacySql: Array.isArray(turn.sql) ? turn.sql : [],
      runStats: turn.run_stats || null,
      aiTables: parsed.aiTables,
    };
  }

  upsertSavedTurn(sessionId, turn) {
    const record = this._buildSavedRecord(sessionId, turn);
    if (!this.byKey.has(record.key)) {
      this.order.push(record.key);
    }
    this.byKey.set(record.key, record);
    return record;
  }

  startLiveRun(question, sessionId = null) {
    const clientId = makeClientRunId();
    const key = EvidenceStore.runKey(clientId);
    const record = {
      key,
      clientId,
      runId: null,
      isLive: true,
      sessionId,
      turnId: null,
      turn: null,
      question,
      createdAt: '',
      rawQueries: [],
      successfulQueries: [],
      legacySql: [],
      runStats: {
        duration_ms: 0,
        model_calls: 0,
        tool_calls: 0,
        usage: null,
        steps: [],
      },
      aiTables: [],
      liveSqls: [],
    };
    this.byKey.set(key, record);
    this.order.push(key);
    return record;
  }

  bindServerRunId(clientKey, runId) {
    const record = this.byKey.get(clientKey);
    if (record) record.runId = runId;
    return record;
  }

  recordLiveEvent(clientKey, event) {
    const record = this.byKey.get(clientKey);
    if (!record || !record.isLive) return;
    record.runStats.steps.push(event);
    if (event.type === 'model_start') record.runStats.model_calls += 1;
    if (event.type === 'tool_start') {
      record.runStats.tool_calls += 1;
      if (event.tool === 'run_sql' && event.sql) {
        record.liveSqls.push({
          sql: event.sql,
          sql_truncated: Boolean(event.sql_truncated),
          status: 'running',
          duration_ms: null,
          row_count: null,
          error_code: null,
        });
      }
    }
    if (event.type === 'tool_end' && event.tool === 'run_sql' && record.liveSqls.length) {
      const last = record.liveSqls[record.liveSqls.length - 1];
      last.status = event.status || 'success';
      last.duration_ms = event.duration_ms ?? null;
      last.row_count = event.row_count ?? null;
      last.rows_truncated = Boolean(event.rows_truncated);
      last.truncation_reason = event.truncation_reason || null;
      last.error_code = event.error_code || null;
    }
  }

  promoteLiveRun(clientKey, sessionId, turn, inspectorOpen) {
    const saved = this._buildSavedRecord(sessionId, turn);
    const replacedExisting = this.byKey.has(saved.key);
    const wasViewingReplaced = replacedExisting && this.activeKey === saved.key;
    if (replacedExisting) {
      this.activeQueryRawIndex.delete(saved.key);
      this.order = this.order.filter((k) => k !== saved.key);
    }

    const idx = this.order.indexOf(clientKey);
    if (idx !== -1) {
      this.order.splice(idx, 1, saved.key);
    } else {
      this.order.push(saved.key);
    }
    this.byKey.delete(clientKey);
    this.byKey.set(saved.key, saved);

    const wasFollowingLive = this.activeKey === clientKey;
    if (wasFollowingLive) {
      this.activeKey = saved.key;
      this.completedBannerKey = null;
    } else if (wasViewingReplaced) {
      this.completedBannerKey = null;
    } else if (inspectorOpen) {
      this.completedBannerKey = saved.key;
    } else {
      this.completedBannerKey = null;
    }
    return {
      saved,
      wasFollowingLive,
      wasViewingReplaced,
      showBanner: Boolean(this.completedBannerKey),
    };
  }

  discardLiveRun(clientKey) {
    this.byKey.delete(clientKey);
    this.order = this.order.filter((k) => k !== clientKey);
    if (this.activeKey === clientKey) {
      this.activeKey = this.order.length ? this.order[this.order.length - 1] : null;
    }
  }

  get(key = this.activeKey) {
    return key ? this.byKey.get(key) || null : null;
  }

  getCurrent() {
    return this.get(this.activeKey);
  }

  getPosition(key = this.activeKey) {
    const idx = this.order.indexOf(key);
    return {
      index: idx,
      total: this.order.length,
      hasPrev: idx > 0,
      hasNext: idx !== -1 && idx < this.order.length - 1,
    };
  }

  selectKey(key, tab = null) {
    if (!this.byKey.has(key)) return null;
    this.activeKey = key;
    if (tab) this.activeTab = tab;
    if (this.completedBannerKey === key) this.completedBannerKey = null;
    return this.byKey.get(key);
  }

  stepTurn(delta) {
    const { index } = this.getPosition();
    if (index === -1) return null;
    const target = this.order[index + delta];
    if (!target) return null;
    return this.selectKey(target);
  }

  getSelectedQueryRawIndex(key) {
    const rec = this.get(key);
    if (!rec || !rec.successfulQueries.length) return null;
    const saved = this.activeQueryRawIndex.get(key);
    if (saved !== undefined && rec.successfulQueries.some((q) => q.rawIndex === saved)) {
      return saved;
    }
    return rec.successfulQueries[0].rawIndex;
  }

  setSelectedQueryRawIndex(key, rawIndex) {
    this.activeQueryRawIndex.set(key, rawIndex);
  }

  syncSavedTurns(sessionId, orderedTurnIds) {
    const validIds = new Set(orderedTurnIds || []);
    const removedKeys = [];
    for (const [key, rec] of [...this.byKey.entries()]) {
      if (rec && !rec.isLive && rec.sessionId === sessionId && !validIds.has(rec.turnId)) {
        this.byKey.delete(key);
        this.activeQueryRawIndex.delete(key);
        removedKeys.push(key);
      }
    }
    const orderedTurnKeys = (orderedTurnIds || []).map((id) => EvidenceStore.turnKey(sessionId, id));
    const existingSet = new Set(orderedTurnKeys);
    this.order = [
      ...orderedTurnKeys,
      ...this.order.filter((k) => !existingSet.has(k) && this.byKey.has(k)),
    ];
    if (this.completedBannerKey && !this.byKey.has(this.completedBannerKey)) {
      this.completedBannerKey = null;
    }
    let activeChanged = false;
    if (this.activeKey && !this.byKey.has(this.activeKey)) {
      this.activeKey = this.order.length ? this.order[this.order.length - 1] : null;
      if (this.completedBannerKey === this.activeKey) {
        this.completedBannerKey = null;
      }
      activeChanged = true;
    }
    return { activeChanged, removedKeys };
  }

  reconcileTurnPages(sessionId, pages) {
    const prevActiveKey = this.activeKey;
    const prevActiveTurn = prevActiveKey ? this.get(prevActiveKey)?.turn || null : null;
    const fetchedMap = new Map();
    for (const page of pages || []) {
      for (const t of page.turns || []) {
        fetchedMap.set(t.id, t);
        this.upsertSavedTurn(sessionId, t);
      }
    }
    const turns = [...fetchedMap.values()].sort((a, b) => a.id - b.id);
    const { activeChanged, removedKeys } = this.syncSavedTurns(
      sessionId,
      turns.map((t) => t.id)
    );
    const nextActiveTurn = this.activeKey ? this.get(this.activeKey)?.turn || null : null;
    const activeReplaced = Boolean(
      !activeChanged && prevActiveTurn && nextActiveTurn && !isSameTurnSnapshot(prevActiveTurn, nextActiveTurn)
    );
    if (activeReplaced && this.activeKey) {
      this.activeQueryRawIndex.delete(this.activeKey);
    }
    return {
      turns,
      activeChanged,
      activeReplaced,
      removedKeys,
      needsInspectorRender: activeChanged || activeReplaced,
    };
  }
}

export function isSameTurnSnapshot(a, b) {
  if (!a || !b) return false;
  return (
    a.id === b.id &&
    (a.created_at ?? null) === (b.created_at ?? null) &&
    (a.question ?? '') === (b.question ?? '') &&
    (a.answer ?? '') === (b.answer ?? '') &&
    (Array.isArray(a.query_results) ? a.query_results.length : 0) ===
      (Array.isArray(b.query_results) ? b.query_results.length : 0) &&
    snapshotStringify(a.sql ?? null) === snapshotStringify(b.sql ?? null) &&
    snapshotStringify(a.query_results ?? null) === snapshotStringify(b.query_results ?? null) &&
    snapshotStringify(a.run_stats ?? null) === snapshotStringify(b.run_stats ?? null)
  );
}

export function needsFullConversationSync({
  localTurns = [],
  localTotal = 0,
  localNextBefore = null,
  serverSyncNeeded = false,
  refreshedPage = null,
}) {
  if (serverSyncNeeded) return true;
  if (!refreshedPage) return false;
  if (refreshedPage.turn_count !== localTotal) return true;
  const serverTurns = refreshedPage.turns || [];
  const serverIds = new Set(serverTurns.map((t) => t.id));
  const localById = new Map(localTurns.map((t) => [t.id, t]));
  if (serverTurns.some((t) => !isSameTurnSnapshot(localById.get(t.id), t))) return true;
  const minServerId = serverTurns.length ? Math.min(...serverTurns.map((t) => t.id)) : Infinity;
  if (localTurns.some((t) => t.id >= minServerId && !serverIds.has(t.id))) return true;
  const coversAllLocal = localTurns.every((t) => t.id >= minServerId);
  if (coversAllLocal && (refreshedPage.next_before_id ?? null) !== (localNextBefore ?? null)) {
    return true;
  }
  return false;
}

export async function fetchAuthoritativeConversationPages({
  refreshedPage,
  localTurns = [],
  newlySavedId = null,
  fetchPage,
  maxExtraPages = null,
}) {
  const priorIds = localTurns.filter((t) => t.id !== newlySavedId).map((t) => t.id);
  const oldestLocalId = priorIds.length ? Math.min(...priorIds) : null;
  const pageCoversOldest = (page) =>
    oldestLocalId === null || (page?.turns || []).some((t) => t.id <= oldestLocalId);

  const pageSize = Math.max(1, (refreshedPage?.turns || []).length || 20);
  const budget = Number.isInteger(maxExtraPages)
    ? maxExtraPages
    : Math.max(50, Math.ceil(localTurns.length / pageSize) * 2 + 20);

  const pages = [refreshedPage];
  let cursor = refreshedPage?.next_before_id ?? null;
  let coveredOldest = pageCoversOldest(refreshedPage);
  let guard = 0;
  while (cursor !== null && !coveredOldest && guard++ < budget) {
    const page = await fetchPage(cursor);
    const nextCursor = page?.next_before_id ?? null;
    if (
      nextCursor !== null &&
      ((typeof nextCursor === 'number' && typeof cursor === 'number' && nextCursor >= cursor) ||
        nextCursor === cursor)
    ) {
      return { pages, cursor, complete: false };
    }
    pages.push(page);
    coveredOldest = pageCoversOldest(page);
    cursor = nextCursor;
  }
  return { pages, cursor, complete: coveredOldest || cursor === null };
}

export async function runPostSubmitSync({
  sessionId,
  newlySavedId = null,
  getState,
  refreshSidebar,
  fetchConversation,
  onSidebarMeta,
  onReconcile,
  onMatched,
  onIncomplete,
  onError,
  maxExtraPages = null,
}) {
  const sidebarTask =
    typeof refreshSidebar === 'function'
      ? Promise.resolve()
          .then(() => refreshSidebar())
          .then((meta) => {
            if (meta && getState().activeSessionId === sessionId && typeof onSidebarMeta === 'function') {
              onSidebarMeta(meta);
            }
          })
          .catch(() => {
            // Sidebar failure must never block authoritative conversation detail sync.
          })
      : Promise.resolve();

  const detailTask = (async () => {
    if (getState().activeSessionId !== sessionId) return;
    try {
      const refreshed = await fetchConversation(sessionId, null);
      if (getState().activeSessionId !== sessionId) return;
      const state = getState();
      if (
        needsFullConversationSync({
          localTurns: state.localTurns,
          localTotal: state.localTotal,
          localNextBefore: state.localNextBefore,
          serverSyncNeeded: state.serverSyncNeeded,
          refreshedPage: refreshed,
        })
      ) {
        const { pages, cursor, complete } = await fetchAuthoritativeConversationPages({
          refreshedPage: refreshed,
          localTurns: state.localTurns,
          newlySavedId,
          maxExtraPages,
          fetchPage: (beforeId) => fetchConversation(sessionId, beforeId),
        });
        if (getState().activeSessionId !== sessionId) return;
        if (!complete) {
          if (typeof onIncomplete === 'function') onIncomplete({ refreshed, pages, cursor });
          return;
        }
        if (typeof onReconcile === 'function') onReconcile(pages, cursor);
      } else if (typeof onMatched === 'function') {
        onMatched(refreshed);
      }
    } catch (err) {
      if (typeof onError === 'function') onError(err);
    }
  })();

  await detailTask;
  await Promise.race([sidebarTask, Promise.resolve()]);
}

export async function runPostDeleteSync({
  sessionId,
  fetchConversation,
  refreshSidebar,
  onApplySession,
}) {
  const sidebarTask =
    typeof refreshSidebar === 'function'
      ? Promise.resolve()
          .then(() => refreshSidebar())
          .catch(() => false)
      : Promise.resolve();

  const detailTask = (async () => {
    try {
      const session = await fetchConversation(sessionId);
      await onApplySession(session);
    } catch (err) {
      if (err?.status === 404) {
        await onApplySession(null);
        return;
      }
      throw err;
    }
  })();

  await detailTask;
  await Promise.race([sidebarTask, Promise.resolve()]);
}
