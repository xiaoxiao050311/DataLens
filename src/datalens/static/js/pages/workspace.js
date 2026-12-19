import { showFeedback } from '../components/feedback.js?v=2.0.5';
import { jsonRequest, request } from '@core/api';
import { cancelStreamRun, recoverStreamRun, streamQuery } from '@core/sse';
import {
  computeLayout,
  readSidebarPreference,
  readSidebarWidth,
  writeSidebarPreference,
} from '@core/layout-state';
import {
  EvidenceStore,
  runPostDeleteSync,
  runPostSubmitSync,
} from '@core/evidence-store';
import { ModelCatalogStore } from '@core/model-catalog';
import { SidebarStore } from '@core/sidebar-store';
import { createIcon, createFolderIcon } from '@components/icons';
import { showAnalysisScopeDialog, showConfirmDialog, showPromptDialog, showSelectDialog } from '@components/confirm-dialog';
import { openSchemaModal } from '@components/schema-popover';
import { bindComposerPicker, ModelPicker } from '@components/model-picker';
import { SidebarView } from '@components/sidebar';
import { createPendingTurn, liveStageLabel, renderCompletedTurn } from '@components/turn-view';
import { InspectorPanel } from '@components/inspector-panel';

const ACTIVE_SESSION_STORAGE_KEY = 'sales-studio-active-session';
const INSPECTOR_WIDTH_STORAGE_KEY = 'datalens:v2:inspector-width';

function readInspectorWidth() {
  try {
    const raw = localStorage.getItem(INSPECTOR_WIDTH_STORAGE_KEY);
    if (!raw) return null;
    const val = Number(raw);
    return Number.isFinite(val) && val >= 420 ? val : null;
  } catch (_) {
    return null;
  }
}

function writeInspectorWidth(width) {
  try {
    localStorage.setItem(INSPECTOR_WIDTH_STORAGE_KEY, String(Math.round(width)));
  } catch (_) {
    /* ignore */
  }
}

function isNearBottom(panel, threshold = 48) {
  if (!panel || typeof panel.clientHeight !== 'number') return true;
  return panel.scrollHeight - panel.clientHeight - (panel.scrollTop || 0) <= threshold;
}

export class WorkspaceApp {
  constructor({ main = document.getElementById('analysis'), sharedShell = null } = {}) {
    this.main = main;
    this.sharedShell = sharedShell;
    this.visible = true;
    this.savedScroll = 0;
    this.pendingBottom = false;
    this.shell = document.getElementById('app-shell');
    this.sources = [];
    this.active = null;
    this.turns = [];
    this.total = 0;
    this.nextBefore = null;
    this.sourceId = '';
    this.fieldUnits = {};
    this.unitsSeq = 0;
    this.busy = false;
    this.sidebarMutationBusy = false;
    this.pendingSessionSelection = null;
    this.activeRun = null;
    this.runs = new Map();
    this.serverSyncNeeded = false;

    this.manualCollapsed = readSidebarPreference();
    this.desiredSidebarWidth = readSidebarWidth();
    this.drawerOpen = false;
    this.inspectorOpen = false;
    this.desiredInspectorWidth = readInspectorWidth();
    this.lastSheetTrigger = null;
    this.initialRestoreDone = false;
    this.actionNoticeText = '';
    this.sidebarNoticeText = '';
    this._topbarMenuEl = null;
    this._topbarMenuCleanup = null;

    this.evidenceStore = new EvidenceStore();
    this.modelCatalogStore = sharedShell?.modelCatalogStore || new ModelCatalogStore();
    this.sidebarStore = sharedShell?.sidebarStore || new SidebarStore();

    this.sidebar = sharedShell?.workspaceSidebar || new SidebarView(this.byId('sidebar'), {
      store: this.sidebarStore,
      onToggleCollapse: () => this.toggleSidebarCollapse(),
      onCloseDrawer: () => this.setDrawer(false, false),
      onNewSession: () => this.selectSession(null),
      onNewSessionInGroup: (group) => this.selectSession(null, group.id),
      onSelectSession: (id) => this.selectSession(id),
      onRetry: () => this.retrySidebarLoad(),
      onCreateGroup: (trigger, session) => this.handleCreateGroup(trigger, session),
      onRenameGroup: (grp, trigger) => this.handleRenameGroup(grp, trigger),
      onDeleteGroup: (grp, trigger) => this.handleDeleteGroup(grp, trigger),
      onTogglePin: (session) => this.handleTogglePin(session),
      onUpdateSession: (...args) => this.handleSidebarSessionUpdate(...args),
      onRenameSession: (session, trigger) => this.handleRenameSession(session, trigger),
      onDeleteSession: (session, trigger) => this.handleDeleteSession(session, trigger),
    });

    this.inspector = new InspectorPanel(
      this.byId('inspector-panel'),
      this.byId('inspector-resizer'),
      this.byId('inspector-backdrop'),
      {
        store: this.evidenceStore,
        onClose: () => this.closeInspector(true),
        onResize: (desired) => this.resizeInspector(desired),
        onResizeEnd: () => this.finishInspectorResize(),
        onError: (msg) => this.setQueryMessage(msg),
      }
    );

    this.modelPicker = new ModelPicker({
      trigger: this.byId('current-model'),
      menu: this.byId('model-menu'),
      list: this.byId('model-menu-list'),
      nameEl: this.byId('current-model-name'),
      store: this.modelCatalogStore,
      isChatBusy: () => this.busy,
      onFocusComposer: () => this.byId('question')?.focus(),
      onError: (msg) => this.setQueryMessage(msg),
    });

    this.modelCatalogStore.subscribe(() => this.syncInteractiveControls());
    this.modelPicker.render();
    this._bindEvents();
    this.syncLayout();
  }

  byId(id) {
    if (['app-shell', 'sidebar', 'sidebar-overlay'].includes(id)) return document.getElementById(id);
    return this.main?.querySelector('#' + CSS.escape(id)) || null;
  }

  scrollBottom(force = false) {
    if (!this.visible) { if (force) this.pendingBottom = true; return; }
    const panel = this.byId('chat-scroll');
    if (panel && (force || isNearBottom(panel))) panel.scrollTop = panel.scrollHeight;
  }

  suspend() {
    if (!this.visible) return;
    const panel = this.byId('chat-scroll');
    this.savedScroll = panel?.scrollTop || 0;
    this.pendingBottom = isNearBottom(panel, 120);
    this.setSourcePickerOpen(false);
    this.modelPicker.setOpen(false);
    this.closeTopbarSessionMenu();
    this.inspector._closeExportMenu();
    this.inspector.stopResize?.();
    this.chatSizeObserver?.disconnect();
    this.inspector.chartResizeObserver?.disconnect();
    this.drawerOpen = false;
    this.visible = false;
  }

  resume() {
    if (this.visible) return;
    this.visible = true;
    this.manualCollapsed = readSidebarPreference();
    this.desiredSidebarWidth = readSidebarWidth();
    this.drawerOpen = false;
    this.syncLayout();
    const panel = this.byId('chat-scroll');
    if (panel) {
      this.chatSizeObserver?.observe(panel);
      const inner = panel.querySelector('.chat-inner');
      if (inner) this.chatSizeObserver?.observe(inner);
      if (this.pendingBottom) panel.scrollTop = panel.scrollHeight;
      else panel.scrollTop = this.savedScroll;
    }
    this.pendingBottom = false;
    this.inspector.chartResizeObserver?.observe(this.inspector.panel);
    this.resizeComposer();
    if (this.inspectorOpen) this.inspector.render();
    this.syncInteractiveControls();
  }

  async refreshOnReturn() {
    if (this.busy || this.activeRun) { this.refreshWhenIdle = true; return; }
    this.refreshWhenIdle = false;
    this.setBusy(true);
    try {
      this.sources = await request('/api/sources');
      const sidebarReady = await this.refreshSidebarLists();
      if (sidebarReady && this.active && !this.sidebarStore.sessions.some(s => s.session_id === this.active.session_id)) {
        await this.applySession(null, 'bottom', {preserveDraft: true});
      } else {
        this.renderHeader();
        if (this.active?.source_deleted) this.setQueryMessage('原数据源已永久删除。历史会话仍可查看和导出，但不能继续分析。');
        await this.loadSourceUnits(this.sourceId, Boolean(this.active?.source_deleted));
        if (this.visible && this.inspectorOpen) this.inspector.render();
      }
    } catch (error) { this.showNotice('刷新数据源或会话失败：' + error.message); }
    finally { this.setBusy(false); }
  }

  _bindEvents() {
    const sourceTrigger = this.byId('chat-source');
    this.setSourcePickerOpen = bindComposerPicker(sourceTrigger, this.byId('source-menu'));
    window.addEventListener('resize', () => { this.syncLayout(); this.resizeComposer(); });

    this.byId('open-sidebar')?.addEventListener('click', () => this.setDrawer(true, true));
    if (!this.sharedShell) this.byId('sidebar-overlay')?.addEventListener('click', () => this.setDrawer(false, true));

    this.byId('toggle-inspector-btn')?.addEventListener('click', (event) => {
      if (this.inspectorOpen) {
        this.closeInspector(true);
      } else {
        const currentKey = this.evidenceStore.activeKey || this.evidenceStore.order[this.evidenceStore.order.length - 1];
        this.openInspector(currentKey, this.evidenceStore.activeTab, { trigger: event.currentTarget });
      }
    });

    this.byId('chat-title-btn')?.addEventListener('click', (event) => {
      if (!this.active) return;
      this.openSessionActionsMenu(event.currentTarget);
    });

    this.byId('source-menu-schema').addEventListener('click', () => {
      const source = this.sources.find((item) => item.id === this.sourceId);
      if (!source || sourceTrigger.disabled) return;
      this.setSourcePickerOpen(false);
      openSchemaModal(source.id, source.name, sourceTrigger);
    });

    this.byId('load-earlier')?.addEventListener('click', () => this.loadEarlier());
    this.byId('query-form')?.addEventListener('submit', (e) => this.submitQuestion(e));
    this.byId('stop-answer')?.addEventListener('click', () => this.stopGeneration());
    const chatScroll = this.byId('chat-scroll');
    const jump = this.byId('jump-latest');
    chatScroll?.addEventListener('scroll', () => this.syncJumpLatest(), {passive:true});
    jump?.addEventListener('click', () => {
      chatScroll?.focus({preventScroll:true});
      this.scrollBottom(true);
      this.syncJumpLatest();
    });
    if (typeof ResizeObserver === 'function' && chatScroll) {
      this.chatSizeObserver = new ResizeObserver(() => { this.syncComposerGutter(); this.syncJumpLatest(); });
      this.chatSizeObserver.observe(chatScroll);
      const inner = chatScroll.querySelector('.chat-inner');
      if (inner) this.chatSizeObserver.observe(inner);
    }

    const input = this.byId('question');
    input?.addEventListener('input', () => this.resizeComposer());
    input?.addEventListener('keydown', (event) => {
      if (event.key === 'Enter' && !event.shiftKey && !event.isComposing && event.keyCode !== 229) {
        event.preventDefault();
        if (!this.byId('send')?.disabled) this.byId('query-form').requestSubmit();
      }
    });

    document.addEventListener('keydown', (event) => {
      if (!this.visible || event.key !== 'Escape' || event.defaultPrevented || document.querySelector('dialog[open]')) return;
      if (this.drawerOpen) {
        this.setDrawer(false, true);
      } else if (this.inspectorOpen && this.shell.dataset.inspectorMode === 'sheet') {
        this.closeInspector(true);
      }
    });

    window.addEventListener('pageshow', (event) => {
      if (event.persisted && !this.sharedShell) this.modelCatalogStore.load();
    });
  }

  _renderNotice() {
    const text = [this.actionNoticeText, this.sidebarNoticeText].filter(Boolean).join('；');
    const notice = this.byId('notice');
    if (!notice) return;
    showFeedback(notice,text,'warning',{floating:true,dismissible:Boolean(text),onDismiss:()=>{this.actionNoticeText='';this.sidebarNoticeText='';}});
  }

  showNotice(text) {
    this.actionNoticeText = text || '';
    this._renderNotice();
  }

  showActionToast(text, card = null) {
    showFeedback(this.byId('notice'),text,'warning',{
      transient:true,floating:true,card,workspace:card?null:this.main,
      onDismiss:()=>{if(this.actionNoticeText||this.sidebarNoticeText)this._renderNotice();},
    });
  }

  setSidebarNotice(text) {
    this.sidebarNoticeText = text || '';
    this._renderNotice();
  }

  setQueryMessage(text) {
    const el = this.byId('query-message');
    if (!el) return;
    showFeedback(el,text,'error');
  }

  rememberSession() {
    try {
      if (this.active) localStorage.setItem(ACTIVE_SESSION_STORAGE_KEY, this.active.session_id);
      else localStorage.removeItem(ACTIVE_SESSION_STORAGE_KEY);
    } catch (_) {
      /* ignore */
    }
  }

  syncJumpLatest() {
    const jump = this.byId('jump-latest');
    if (!jump) return;
    if (!this.visible) return;
    const hidden = isNearBottom(this.byId('chat-scroll'), 120);
    if (this.visible && hidden && document.activeElement === jump) {
      const panel = this.byId('chat-scroll');
      panel?.focus({preventScroll:true});
    }
    jump.hidden = hidden;
  }

  syncSendAvailability() {
    const input = this.byId('question');
    const send = this.byId('send');
    if (send) send.disabled = Boolean(input?.disabled || this.busy || this.activeRun || this.modelCatalogStore.isBusy());
  }

  syncComposerGutter() {
    if (!this.visible) return;
    const scroll = this.byId('chat-scroll');
    const composer = this.main.querySelector('.composer-area');
    if (!scroll || !composer) return;
    const gutter = CSS.supports('scrollbar-gutter', 'stable both-edges') ? Math.max(0, (scroll.offsetWidth - scroll.clientWidth) / 2) : 0;
    const value = `${gutter}px`;
    if (composer.style.getPropertyValue('--chat-scroll-gutter') !== value) composer.style.setProperty('--chat-scroll-gutter', value);
  }

  resizeComposer() {
    if (!this.visible) { this.syncSendAvailability(); return; }
    this.syncComposerGutter();
    const input = this.byId('question');
    if (!input) return;
    input.style.height = 'auto';
    const height = input.scrollHeight;
    const maxHeight = Math.min(150, window.innerHeight <= 420 ? Math.min(100, window.innerHeight * .25) : 150);
    input.style.height = Math.min(height, maxHeight) + 'px';
    input.style.overflowY = height > maxHeight ? 'auto' : 'hidden';
    this.syncSendAvailability();
    this.syncJumpLatest();
  }

  syncLayout() {
    if (!this.visible) return;
    const layout = computeLayout({
      viewportWidth: window.innerWidth,
      inspectorOpen: this.inspectorOpen,
      manualCollapsed: this.manualCollapsed,
      desiredInspectorWidth: this.desiredInspectorWidth,
      desiredSidebarWidth: this.desiredSidebarWidth,
    });

    if (!layout.isMobile) {
      this.drawerOpen = false;
    }

    this.shell.style.setProperty('--sidebar-width', this.desiredSidebarWidth + 'px');
    this.shell.dataset.sidebarEffective = layout.sidebarEffective;
    this.shell.dataset.inspectorMode = layout.inspectorMode;
    this.shell.dataset.inspectorOpen = String(this.inspectorOpen);
    this.shell.dataset.drawerOpen = String(this.drawerOpen);

    const backdrop = this.byId('sidebar-overlay');
    if (backdrop) backdrop.hidden = !this.drawerOpen;
    this.byId('open-sidebar')?.setAttribute('aria-expanded', String(this.drawerOpen));
    this.byId('toggle-inspector-btn')?.classList.toggle('is-active', this.inspectorOpen);
    this.byId('toggle-inspector-btn')?.setAttribute('aria-expanded', String(this.inspectorOpen));
    this.byId('toggle-inspector-btn')?.setAttribute('aria-controls', 'inspector-panel');
    this.sidebar.syncCollapseState(layout.sidebarEffective, this.drawerOpen);

    this.inspector.setVisible(this.inspectorOpen, {
      mode: layout.inspectorMode,
      width: layout.inspectorWidth,
      maxWidth: layout.inspectorMode === 'docked' ? computeLayout({viewportWidth:window.innerWidth,inspectorOpen:true,manualCollapsed:this.manualCollapsed,desiredSidebarWidth:this.desiredSidebarWidth,desiredInspectorWidth:window.innerWidth}).inspectorWidth : layout.inspectorWidth,
    });
  }

  toggleSidebarCollapse() {
    if (window.innerWidth <= 768) {
      this.setDrawer(!this.drawerOpen, true);
      return;
    }
    const expanding = this.shell.dataset.sidebarEffective === 'collapsed';
    this.manualCollapsed = !expanding;
    writeSidebarPreference(this.manualCollapsed);
    this.syncLayout();
    if (expanding && this.inspectorOpen && this.shell.dataset.sidebarEffective === 'collapsed') {
      this.closeInspector();
    }
  }

  setDrawer(open, returnFocus = false) {
    if (open && window.innerWidth <= 768 && this.inspectorOpen) {
      // Mutual exclusion: close inspector sheet when opening drawer
      this.inspectorOpen = false;
    }
    this.drawerOpen = Boolean(open);
    this.syncLayout();
    if (open) {
      this.sidebar.collapseBtn?.focus({preventScroll:true});
    } else if (returnFocus) {
      this.byId('open-sidebar')?.focus();
    }
  }

  async openHistoricalEvidence(sessionId, turnId, queryNumber, trigger) {
    if (!sessionId || this.active?.session_id !== sessionId) return;
    const store = this.evidenceStore;
    const intent = {};
    this.pendingHistoricalEvidence = intent;
    const stillHere = () => this.pendingHistoricalEvidence === intent &&
      this.evidenceStore === store && this.active?.session_id === sessionId;
    try {
      const turn = await request('/api/conversations/' + encodeURIComponent(sessionId) + '/turns/' + turnId);
      if (!stillHere()) return;
      const queryRawIndex = queryNumber - 1;
      if (turn.id !== turnId || turn.session_id !== sessionId ||
          turn.query_results?.[queryRawIndex]?.status !== 'success') throw new Error('Missing saved query');
      const key = EvidenceStore.turnKey(sessionId, turnId);
      if (!store.get(key)) store.prependOlderTurns(sessionId, [turn]);
      else store.upsertSavedTurn(sessionId, turn);
      this.openInspector(key, 'results', { queryRawIndex, trigger });
    } catch (error) {
      if (stillHere()) this.setQueryMessage(error?.status === 404 ?
        '原查询已删除，无法查看' : '暂时无法读取原查询');
    } finally {
      if (this.pendingHistoricalEvidence === intent) this.pendingHistoricalEvidence = null;
    }
  }

  openInspector(key, tab = 'results', options = {}) {
    this.pendingHistoricalEvidence = null;
    const { queryRawIndex } = options;
    if (queryRawIndex !== undefined) {
      const record = this.evidenceStore.get(key);
      if (!record?.successfulQueries.some(({ rawIndex }) => rawIndex === queryRawIndex)) return;
      this.evidenceStore.setSelectedQueryRawIndex(key, queryRawIndex);
    }
    if (options.trigger) this.lastSheetTrigger = options.trigger;
    if (window.innerWidth <= 768 && this.drawerOpen) {
      this.drawerOpen = false;
    }
    if (key) {
      this.evidenceStore.selectKey(key, tab);
    } else if (tab) {
      this.evidenceStore.activeTab = tab;
    }
    if (options.aiTableIndex) {
      this.inspector.scrollToAiTable(options.aiTableIndex);
    }
    this.inspectorOpen = true;
    this.syncLayout();
    this.inspector.render();
    if (queryRawIndex !== undefined) this.inspector.body.scrollTop = 0;
    if (this.shell.dataset.inspectorMode === 'sheet') {
      this.inspector.focusCloseButton();
    } else if (queryRawIndex !== undefined) {
      this.inspector.tabButtons.results.focus({ preventScroll: true });
    }
    if (options.focusContext) {
      const details = this.inspector.body.querySelector('.model-context');
      if (details) {
        details.open = true;
        details.querySelector('summary')?.focus({ preventScroll: true });
        details.scrollIntoView({ block: 'nearest' });
      }
    }
  }

  closeInspector(restoreFocus = false) {
    this.pendingHistoricalEvidence = null;
    const wasSheet = this.shell.dataset.inspectorMode === 'sheet';
    this.inspectorOpen = false;
    this.syncLayout();
    if (restoreFocus && (wasSheet || this.lastSheetTrigger)) {
      const target = this.lastSheetTrigger?.isConnected ? this.lastSheetTrigger : this.byId('toggle-inspector-btn');
      target?.focus({preventScroll:true});
    }
  }

  resizeInspector(desiredWidth) {
    if (!this.inspectorOpen || this.shell.dataset.inspectorMode !== 'docked') return;
    const maximum = computeLayout({viewportWidth:window.innerWidth,inspectorOpen:true,manualCollapsed:this.manualCollapsed,desiredSidebarWidth:this.desiredSidebarWidth,desiredInspectorWidth:window.innerWidth}).inspectorWidth;
    this.desiredInspectorWidth = Math.round(Math.max(420, Math.min(maximum, desiredWidth)));
    this.syncLayout();
  }

  finishInspectorResize() {
    if (this.desiredInspectorWidth !== null) writeInspectorWidth(this.desiredInspectorWidth);
    if (this.inspectorOpen && this.evidenceStore.activeTab === 'charts') {
      this.inspector.lastObservedWidth = Math.round(this.inspector.panel.clientWidth);
      this.inspector.render();
    }
  }

  get hasActiveRuns() {
    return [...this.runs.values()].some(run => run.status === 'running');
  }

  findRun(id) {
    if (!id) return null;
    return [...this.runs.values()].find(run => id === run.key || id === run.sessionId || id === run.resultSessionId) || null;
  }

  isSessionRunning(id) {
    return Boolean(id && [...this.runs.values()].some(run => run.status === 'running' && (id === run.sessionId || id === run.resultSessionId)));
  }

  isGroupRunning(id) {
    return Boolean(id && [...this.runs.values()].some(run => run.status === 'running' && run.groupId === id));
  }

  syncSidebarState() {
    this.sidebar.setState({
      busy: this.busy,
      mutationBusy: this.sidebarMutationBusy,
      activeSessionId: this.active?.session_id || this.activeRun?.key || null,
      sources: this.sources,
      runningSessions: [...this.runs.values()].map(run => ({
        key:run.key, sessionId:run.resultSessionId || run.sessionId,
        title:run.title, status:run.status, groupId:run.groupId,
      })),
    });
  }

  // A live request owns its transcript and evidence, even while another chat is selected.
  parkRun() {
    const run = this.activeRun;
    if (!run) return null;
    this.inspector._closeExportMenu();
    run.snapshot = {
      active:this.active, turns:this.turns, total:this.total, nextBefore:this.nextBefore,
      sourceId:this.sourceId, groupId:this.newSessionGroupId,
      fieldUnits:this.fieldUnits, serverSyncNeeded:this.serverSyncNeeded,
      inspectorOpen:this.inspectorOpen, nodes:[...this.byId('messages').children],
      scroll:this.byId('chat-scroll').scrollTop,
      pinned:isNearBottom(this.byId('chat-scroll'),120),
    };
    this.activeRun = null;
    this.evidenceStore = new EvidenceStore();
    this.inspector.store = this.evidenceStore;
    this.inspectorOpen = false;
    this.byId('messages').replaceChildren();
    this.syncLayout();
    return run;
  }

  restoreRun(run) {
    const snap = run.snapshot;
    if (!snap) return;
    this.activeRun = run.status === 'running' ? run : null;
    this.active = snap.active;
    this.turns = snap.turns;
    this.total = snap.total;
    this.nextBefore = snap.nextBefore;
    this.sourceId = snap.sourceId;
    this.newSessionGroupId = snap.groupId;
    this.fieldUnits = snap.fieldUnits;
    this.serverSyncNeeded = snap.serverSyncNeeded || Boolean(run.outcomeUnknown);
    this.inspectorOpen = snap.inspectorOpen;
    this.evidenceStore = run.store;
    this.inspector.store = run.store;
    ++this.unitsSeq;
    this.inspector.setFieldUnits(this.fieldUnits);
    this.byId('messages').replaceChildren(...snap.nodes);
    this.byId('chat-empty').hidden = this.turns.length > 0 || Boolean(this.activeRun);
    this.byId('question').value = run.status === 'failed' && !run.outcomeUnknown ? run.question : '';
    this.setQueryMessage(run.errorDetail || '');
    if (run.status === 'failed') this.runs.delete(run.key);
    run.snapshot = null;
    this.rememberSession();
    this.renderHeader();
    this.syncLayout();
    this.resizeComposer();
    if (this.inspectorOpen) this.inspector.render();
    if (snap.pinned) this.scrollBottom(true);
    else this.byId('chat-scroll').scrollTop = snap.scroll;
    this.syncJumpLatest();
  }

  syncInteractiveControls() {
    const generating = Boolean(this.activeRun);
    const selected = this.sources.find((s) => s.id === this.sourceId);
    const sourceUsable = this.active ? Boolean(selected) : Boolean(selected && !selected.archived);
    const q = this.byId('question');
    const sourceTrigger = this.byId('chat-source');
    const loadEarlierBtn = this.byId('load-earlier');
    const titleBtn = this.byId('chat-title-btn');

    if (q) q.disabled = this.busy || generating || Boolean(this.active?.source_id && !sourceUsable);
    this.byId('send').hidden = generating;
    this.byId('stop-answer').hidden = !generating;
    if (generating) {
      this.setStopState(this.activeRun.stopping);
      if (this.activeRun.finalizing) this.byId('stop-answer').disabled = true;
    }
    this.syncSendAvailability();
    if (sourceTrigger) {
      sourceTrigger.disabled = this.busy || generating || Boolean(this.active) || !sourceUsable;
      if (sourceTrigger.disabled && !this.byId('source-menu').hidden) this.setSourcePickerOpen(false);
    }
    if (loadEarlierBtn) loadEarlierBtn.disabled = this.busy && !generating;
    if (titleBtn) titleBtn.disabled = (this.busy && !generating) || !this.active;
    this.main.querySelectorAll('.turn-action, [data-prompt]').forEach((el) => {
      el.disabled = this.busy && !generating;
    });
    this.main.querySelectorAll('#analysis-scope-bar button').forEach((el) => {
      el.disabled = this.busy || generating;
    });
    this.modelPicker.syncDisabled();
    this.syncSidebarState();
  }

  setBusy(busy) {
    this.busy = Boolean(busy);
    if (this.busy) {
      this.closeTopbarSessionMenu();
    }
    this.syncInteractiveControls();
    if (!this.busy) this.flushPendingSessionSelection();
  }

  setSidebarMutationBusy(busy) {
    this.sidebarMutationBusy = Boolean(busy);
    this.syncSidebarState();
    if (!this.sidebarMutationBusy) this.flushPendingSessionSelection();
  }

  flushPendingSessionSelection() {
    if (this.busy || this.sidebarMutationBusy || !this.pendingSessionSelection) return;
    queueMicrotask(() => {
      if (this.busy || this.sidebarMutationBusy || !this.pendingSessionSelection) return;
      const pending = this.pendingSessionSelection;
      this.pendingSessionSelection = null;
      void this.selectSession(pending.id, pending.groupId, pending.options);
    });
  }

  async loadSourceUnits(sourceId = this.sourceId, sourceDeleted = false) {
    const seq = ++this.unitsSeq;
    this.fieldUnits = {};
    this.inspector.setFieldUnits({});
    if (!sourceId || sourceDeleted) return;

    try {
      const profile = await request('/api/sources/' + encodeURIComponent(sourceId) + '/profile?cached_only=true');
      if (seq !== this.unitsSeq) return;
      const fields = new Map();
      for (const table of profile?.tables || []) {
        for (const column of table.columns || []) {
          if (!column || typeof column.name !== 'string' || !column.name) continue;
          const entry = fields.get(column.name) || { count: 0, confirmed: 0, units: new Set() };
          entry.count += 1;
          const semantic = column.semantic || {};
          if (semantic.status === 'confirmed' && semantic.role === 'measure'
            && typeof semantic.unit === 'string' && semantic.unit.trim()) {
            entry.confirmed += 1;
            entry.units.add(semantic.unit.trim());
          }
          fields.set(column.name, entry);
        }
      }
      const units = {};
      for (const [name, entry] of fields) {
        if (entry.count === entry.confirmed && entry.units.size === 1) {
          units[name] = entry.units.values().next().value;
        }
      }
      this.fieldUnits = units;
      this.inspector.setFieldUnits(units);
    } catch (_) {
      if (seq !== this.unitsSeq) return;
      this.fieldUnits = {};
      this.inspector.setFieldUnits({});
    }
  }

  async selectSource(sourceId) {
    if (this.active || this.busy || this.activeRun) return;
    this.setSourcePickerOpen(false);
    if (this.sourceId !== sourceId) {
      this.sourceId = sourceId;
      this.setBusy(true);
      try {
        await this.loadSourceUnits(sourceId);
      } finally {
        this.setBusy(false);
        this.renderHeader();
      }
    }
    this.byId('question').focus();
  }

  renderSourceControls() {
    let current = this.sources.find((s) => s.id === this.sourceId);
    if (!this.active && (!current || current.archived)) {
      current = this.sources.find((s) => !s.archived) || null;
      this.sourceId = current?.id || '';
    }

    const sourceUsable = this.active ? Boolean(current) : Boolean(current && !current.archived);
    const bound = Boolean(this.active?.source_id);
    const sourceName = current?.name || this.active?.source_name || '原数据源';
    const sourceStatus = this.active?.source_deleted ? '（已永久删除）' : current?.archived || (!current && bound) ? '（已归档）' : '';
    this.byId('chat-source-name').textContent = current || bound ? sourceName + sourceStatus : '未选择数据源';
    this.byId('chat-source').title = bound ? '此会话已绑定数据源，切换请新建会话' : '查询数据时可在新会话选择数据源';
    this.byId('chat-source-chevron').hidden = Boolean(this.active) || !sourceUsable;

    const options = this.active ? [] : this.sources.filter((source) => !source.archived).map((source) => {
      const selected = source.id === this.sourceId;
      const option = document.createElement('button');
      option.type = 'button';
      option.className = 'composer-picker-item' + (selected ? ' selected' : '');
      option.title = source.name;
      option.setAttribute('aria-pressed', String(selected));
      const label = document.createElement('span');
      label.className = 'composer-picker-label';
      label.textContent = source.name;
      option.append(label);
      if (selected) option.append(createIcon('check'));
      option.addEventListener('click', () => this.selectSource(source.id));
      return option;
    });
    this.byId('source-menu-list').replaceChildren(...options);

    this.byId('chat-import-cta').hidden = sourceUsable;

    const desc = this.byId('chat-empty-description');
    const input = this.byId('question');
    desc.hidden = sourceUsable;
    if (sourceUsable) {
      desc.textContent = '';
      input.placeholder = '向当前数据源提问…';
    } else if (bound) {
      desc.textContent = this.active.source_deleted
        ? '原数据源已删除。历史内容仍可查看和导出，请新建会话继续分析。'
        : '原数据源不可用。请导入数据并新建会话。';
      input.placeholder = this.active.source_deleted ? '原数据源已永久删除' : '当前会话的数据源不可用';
    } else {
      desc.textContent = '可以直接聊天；查数前需导入并选择数据源。';
      input.placeholder = '输入消息…';
    }
  }

  renderHeader() {
    this.renderSourceControls();
    this.byId('chat-title-btn').hidden = !this.active;
    this.byId('chat-title').textContent = this.active?.title || '新建会话';
    this.byId('earlier-wrap').hidden = this.nextBefore === null;
    this.syncInteractiveControls();
    this.renderAnalysisScope();
  }

  renderAnalysisScope() {
    const bar = this.byId('analysis-scope-bar');
    if (!bar) return;
    const session = this.active;
    const scope = session?.analysis_scope;
    const keepOpen = bar.dataset.scopeId === scope?.id && Boolean(bar.querySelector('details[open]'));
    bar.hidden = !scope || Boolean(session?.source_deleted);
    bar.replaceChildren();
    bar.dataset.scopeId = scope?.id || '';
    if (bar.hidden) return;

    const details = document.createElement('details');
    details.open = keepOpen;
    const summary = document.createElement('summary');
    summary.textContent = '当前分析口径 · ' + scope.topic;
    details.append(summary);
    const items = document.createElement('ul');
    for (const rule of scope.rules) {
      const item = document.createElement('li');
      item.textContent = rule;
      items.append(item);
    }
    details.append(items);
    const origin = document.createElement('p');
    const originTurn = this.turns.find((turn) => turn.id === scope.source_turn_id);
    origin.textContent = scope.source_turn_id
      ? '来源：' + (originTurn?.question || '已确认的历史问答')
      : '来源：手动确认';
    details.append(origin);

    for (const [label, handler] of [
      ['修改', (trigger) => this.editAnalysisScope(null, trigger)],
      ['取消沿用', (trigger) => this.clearAnalysisScope(trigger)],
    ]) {
      const button = document.createElement('button');
      button.type = 'button';
      button.className = 'turn-context-btn';
      button.textContent = label;
      button.disabled = Boolean(this.activeRun || this.busy);
      button.addEventListener('click', () => handler(button));
      details.append(button);
    }
    bar.append(details);
  }

  async editAnalysisScope(origin, trigger) {
    const session = this.active;
    if (!session?.source_id || session.source_deleted || this.busy || this.activeRun) return;
    const current = session.analysis_scope;
    const value = await showAnalysisScopeDialog({
      current, sourceText: origin ? origin.question.slice(0, 160) : '', trigger,
    });
    if (!value || this.active?.session_id !== session.session_id || this.activeRun) return;
    try {
      const result = await request('/api/conversations/' + encodeURIComponent(session.session_id) + '/analysis-scope', {
        method: 'PUT', headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ ...value, expected_id: current?.id || null, source_turn_id: origin?.id || null }),
      });
      if (this.active?.session_id !== session.session_id) return;
      this.active.analysis_scope = result.analysis_scope;
      this.renderAnalysisScope();
      const details = this.byId('analysis-scope-bar').querySelector('details');
      if (details) {
        details.open = true;
        details.querySelector('summary')?.focus();
      }
      this.showActionToast('已设置本次分析口径',this.byId('query-form'));
    } catch (error) {
      this.showActionToast(error.message,this.byId('query-form'));
    }
  }

  async clearAnalysisScope(trigger) {
    const session = this.active;
    const scope = session?.analysis_scope;
    if (!scope || this.busy || this.activeRun) return;
    const ok = await showConfirmDialog({
      title: '取消沿用分析口径', message: '已保存的问答不变；这组口径不再自动用于后续提问。',
      confirmText: '取消沿用', trigger,
    });
    if (!ok || this.active?.session_id !== session.session_id || this.activeRun) return;
    try {
      await request('/api/conversations/' + encodeURIComponent(session.session_id) + '/analysis-scope?expected_id=' +
        encodeURIComponent(scope.id), { method: 'DELETE' });
      if (this.active?.session_id !== session.session_id) return;
      this.active.analysis_scope = null;
      this.renderAnalysisScope();
      this.byId('question').focus();
      this.showActionToast('已取消沿用',this.byId('query-form'));
    } catch (error) {
      this.showActionToast(error.message,this.byId('query-form'));
    }
  }

  renderTranscript() {
    this.byId('chat-empty').hidden = this.turns.length > 0;
    const nodes = this.turns.map((turn) => {
      const rec = this.evidenceStore.upsertSavedTurn(this.active?.session_id, turn);
      return renderCompletedTurn(turn, {
        sessionId: this.active?.session_id,
        evidenceRecord: rec,
        busy: this.busy,
        onOpenInspector: (key, tab, extra) => this.openInspector(key, tab, extra),
        onOpenHistoricalEvidence: (turnId, number, trigger) => this.openHistoricalEvidence(turn.session_id, turnId, number, trigger),
        onDeleteTurn: (turnId, sid, trigger) => this.deleteTurn(turnId, sid, trigger),
        onResumeSummary: (turnId, sid, trigger) => this.resumeSummary(turnId, sid, trigger),
        onCopyError: (msg) => this.setQueryMessage(msg),
      });
    });
    this.byId('messages').replaceChildren(...nodes);
    this.renderHeader();
  }

  reconcileSessionTurns(pages, cursor = null) {
    const latest = pages?.[0];
    if (!latest || this.active?.session_id !== latest.session_id) return;
    const pinnedBefore = this.visible ? isNearBottom(this.byId('chat-scroll')) : this.pendingBottom;
    const { turns, needsInspectorRender } = this.evidenceStore.reconcileTurnPages(latest.session_id, pages);
    this.turns = turns;
    this.nextBefore = cursor;

    this.serverSyncNeeded = false;
    this.total = latest.turn_count;
    this.active.title = latest.title;
    this.active.analysis_scope = latest.analysis_scope;

    this.renderTranscript();
    if (this.inspectorOpen) {
      if (needsInspectorRender) {
        this.inspector.render();
      } else {
        this.inspector.refreshChrome();
      }
    }
    if (pinnedBefore) this.scrollBottom(true);
  }

  async applySession(session, scrollBehavior = 'bottom', options = {}) {
    this.closeTopbarSessionMenu();
    this.active = session;
    this.newSessionGroupId = session ? null : options.groupId ?? null;
    if (session) {
      this.sourceId = session.source_id || '';
    } else if (!this.sources.some((s) => s.id === this.sourceId && !s.archived)) {
      this.sourceId = this.sources.find((s) => !s.archived)?.id || '';
    }

    await this.loadSourceUnits(this.sourceId, Boolean(session?.source_deleted));
    this.turns = session?.turns || [];
    this.total = session?.turn_count || 0;
    this.nextBefore = session?.next_before_id ?? null;
    this.serverSyncNeeded = false;

    this.evidenceStore.loadSessionTurns(session?.session_id, this.turns);
    if (this.evidenceStore.order.length) {
      this.evidenceStore.selectKey(this.evidenceStore.order[this.evidenceStore.order.length - 1]);
    } else if (this.inspectorOpen) {
      this.inspectorOpen = false;
    }

    if (!options?.preserveDraft) {
      this.byId('question').value = '';
      this.resizeComposer();
    }
    this.setQueryMessage(
      session && session.source_deleted
        ? '原数据源已永久删除。历史会话仍可查看和导出，但不能继续分析。'
        : session?.source_id && !this.sources.some((s) => s.id === session.source_id)
          ? '此会话绑定的数据源已停用或不可用。历史内容仍可查看；请导入自己的数据并新建会话。'
          : ''
    );
    this.rememberSession();

    const pinnedBefore = scrollBehavior === 'if-near-bottom' && (this.visible ? isNearBottom(this.byId('chat-scroll')) : this.pendingBottom);
    this.renderTranscript();
    this.syncLayout();
    if (this.inspectorOpen) this.inspector.render();

    if (scrollBehavior === 'bottom' || (scrollBehavior === 'if-near-bottom' && pinnedBefore)) {
      this.scrollBottom(true);
    }
  }

  async refreshSidebarLists(fetchers = null) {
    try {
      const res = await this.sidebarStore.refresh(fetchers);
      if (res?.stale) return true;
      if (this.active?.session_id) {
        const latest = this.sidebarStore.sessions.find((s) => s.session_id === this.active.session_id);
        if (latest) {
          if (this.active.title !== latest.title) {
            this.active.title = latest.title;
            this.renderHeader();
          }
          this.active.pinned = Boolean(latest.pinned);
          this.active.pinned_at = latest.pinned_at || null;
          this.active.group_id = latest.group_id || null;
          this.active.group_name = latest.group_name || null;
          this.active.source_deleted = Boolean(latest.source_deleted);
          this.active.source_name = latest.source_name || this.active.source_name;
        }
      }
      this.setSidebarNotice('');
      this.syncSidebarState();
      return true;
    } catch (error) {
      this.sidebarStore.listReady = false;
      this.sidebar.renderSessions();
      this.setSidebarNotice('会话列表加载失败：' + error.message);
      return false;
    }
  }

  async selectSession(id, groupId = null, options = {}) {
    if (this.busy || this.sidebarMutationBusy) {
      this.pendingSessionSelection = {id, groupId, options};
      return false;
    }
    const target = this.findRun(id);
    const commandRoute = options.commandRoute;
    if ((target && target === this.activeRun) || (!target && id && id === this.active?.session_id && !this.serverSyncNeeded && !options.refreshSources)) {
      if (options.refreshSources) this.refreshWhenIdle = true;
      this.setDrawer(false, false);
      this.scrollBottom();
      if (commandRoute) this.consumeRoute(commandRoute);
      return true;
    }
    const preserveDraft = Boolean(id && id === this.active?.session_id && this.serverSyncNeeded);
    this.setBusy(true);
    const parked = this.parkRun();
    try {
      if (target?.snapshot && target.status !== 'saved') {
        this.restoreRun(target);
        if (options.refreshSources) this.refreshWhenIdle = true;
      } else {
        if (options.refreshSources) {
          try { this.sources = await request('/api/sources'); }
          catch (error) { this.showNotice('数据源列表加载失败：' + error.message); }
        }
        const targetId = target?.resultSessionId || id;
        let data = null;
        if (targetId) {
          try {
            data = await request('/api/conversations/' + encodeURIComponent(targetId));
          } catch (error) {
            if (!commandRoute || error?.status !== 404) throw error;
            this.showActionToast('指定会话不存在或已被删除，已为您开启新会话。');
          }
        }
        if (!targetId && options.sourceId) {
          if (this.sources.some(item=>item.id === options.sourceId && !item.archived)) this.sourceId = options.sourceId;
          else this.showNotice('所选数据源不可用，请在数据源管理中重新选择。');
        }
        await this.applySession(data, 'bottom', { preserveDraft, groupId });
        if (target?.status === 'saved') this.runs.delete(target.key);
      }
      if (options.prompt && !this.activeRun) {
        this.byId('question').value = options.prompt;
        this.resizeComposer();
      }
      if (groupId) this.sidebarStore.revealFolder(groupId);
      this.setDrawer(false, false);
      this.scrollBottom();
    } catch (error) {
      if (parked?.snapshot && parked.status !== 'saved') this.restoreRun(parked);
      else if (parked?.resultSessionId) {
        try { await this.applySession(await request('/api/conversations/' + encodeURIComponent(parked.resultSessionId))); }
        catch (restoreError) {
          if (commandRoute && restoreError?.status !== 404 && parked.snapshot) {
            // The run finished while switching. Keep the last visible history until it can be refreshed.
            parked.snapshot.nodes = parked.snapshot.nodes.filter(node => !node.classList?.contains('pending-turn'));
            this.restoreRun(parked);
            this.serverSyncNeeded = true;
          } else {
            await this.applySession(null);
          }
        }
      }
      this.showNotice('会话加载失败：' + error.message + (commandRoute ? '。可刷新页面重试。' : ''));
      return false;
    } finally {
      this.setBusy(false);
    }
    if (commandRoute) this.consumeRoute(commandRoute);
    if (!this.activeRun && ((groupId && this.newSessionGroupId === groupId) || options.prompt)) this.byId('question')?.focus();
    return true;
  }

  async navigateCommand(route) {
    const params = new URLSearchParams(route.search);
    await this.selectSession(params.get('session') || null, null, {
      refreshSources:true, sourceId:params.get('source'), prompt:params.get('prompt'), commandRoute:route,
    });
  }

  async retrySidebarLoad() {
    if (this.busy) return this.showActionToast('会话列表正在加载，请稍候。');
    if (!this.initialRestoreDone) {
      await this.initialize();
      return;
    }
    this.setBusy(true);
    try {
      await this.refreshSidebarLists();
    } finally {
      this.setBusy(false);
    }
  }

  consumeRoute(route) {
    if (this.sharedShell) this.sharedShell.consumeWorkspaceRoute(route);
    else history.replaceState(null, '', location.pathname + location.hash);
  }

  async initialize(route = null) {
    this.setBusy(true);
    try {
      const existingDraft = this.byId('question')?.value || '';
      const params = new URLSearchParams(route?.search ?? location.search);
      const forceNew = params.get('new') === '1';
      const requested = params.get('source');
      const requestedSession = params.get('session');
      const prompt = params.get('prompt');

      try {
        this.sources = await request('/api/sources');
      } catch (error) {
        this.showNotice('数据源列表加载失败：' + error.message);
      }
      if (requested && this.sources.some((s) => s.id === requested && !s.archived)) {
        this.sourceId = requested;
      } else if (!this.sourceId || !this.sources.some((s) => s.id === this.sourceId && !s.archived)) {
        this.sourceId = this.sources.find((s) => !s.archived)?.id || '';
      }
      this.renderHeader();
      if (!existingDraft && prompt) {
        const input = this.byId('question');
        if (input) {
          input.value = prompt;
          this.resizeComposer();
        }
      }

      await this.modelCatalogStore.load();
      if (!(await this.refreshSidebarLists())) return;

      const keepDraft = Boolean(this.byId('question')?.value);
      if (forceNew) {
        await this.applySession(null, 'bottom', { preserveDraft: keepDraft });
        this.initialRestoreDone = true;
        if (!existingDraft && prompt) {
          this.byId('question')?.focus();
        }
        this.consumeRoute(route);
        return;
      }

      if (requested) {
        if (this.sources.some((s) => s.id === requested && !s.archived)) {
          this.sourceId = requested;
          await this.applySession(null, 'bottom', { preserveDraft: keepDraft });
          this.initialRestoreDone = true;
          if (!existingDraft && prompt) {
            this.byId('question').focus();
          }
          this.consumeRoute(route);
          return;
        }
        this.showNotice('所选数据源不可用，请在数据源管理中重新选择。');
      } else if (requestedSession) {
        try {
          const targetSession = await request('/api/conversations/' + encodeURIComponent(requestedSession));
          await this.applySession(targetSession, 'bottom', { preserveDraft: keepDraft });
          this.initialRestoreDone = true;
          this.consumeRoute(route);
        } catch (error) {
          if (error?.status === 404) {
            this.showActionToast('指定会话不存在或已被删除，已为您开启新会话。');
            await this.applySession(null, 'bottom', { preserveDraft: keepDraft });
            this.initialRestoreDone = true;
            this.consumeRoute(route);
          } else {
            // Leave the requested URL and last good session selection intact for a retry.
            this.showNotice('加载指定会话失败：' + error.message + '。可刷新页面重试。');
          }
        }
        return;
      } else if (prompt) {
        await this.applySession(null, 'bottom', { preserveDraft: keepDraft });
        this.initialRestoreDone = true;
        if (!existingDraft) {
          this.byId('question').focus();
        }
        this.consumeRoute(route);
        return;
      }

      let saved = null;
      try { saved = localStorage.getItem(ACTIVE_SESSION_STORAGE_KEY); } catch (_) { /* ignore */ }
      const matched = this.sidebarStore.sessions.find((s) => s.session_id === saved);
      if (matched) {
        await this.applySession(
          await request('/api/conversations/' + encodeURIComponent(saved)),
          'bottom',
          { preserveDraft: keepDraft }
        );
      } else {
        await this.applySession(null, 'bottom', { preserveDraft: keepDraft });
      }
      this.initialRestoreDone = true;
    } catch (error) {
      this.showNotice('恢复会话失败：' + error.message);
    } finally {
      this.setBusy(false);
    }
  }

  async loadEarlier() {
    if (this.activeRun) return this.showActionToast('当前会话正在运行，暂不能加载历史');
    if (this.busy) return this.showActionToast('当前操作正在处理中，请稍候');
    if (!this.active || this.nextBefore === null) return this.showActionToast('没有更多历史记录');
    const sessionId = this.active.session_id;
    const cursor = this.nextBefore;
    this.setBusy(true);
    try {
      const data = await request('/api/conversations/' + encodeURIComponent(sessionId) + '?before_id=' + cursor);
      if (this.active?.session_id !== sessionId) return;
      const existing = new Set(this.turns.map((t) => t.id));
      const older = (data.turns || []).filter((t) => !existing.has(t.id));
      const panel = this.byId('chat-scroll');
      const originalHeight = panel.scrollHeight;
      const originalTop = panel.scrollTop;

      this.evidenceStore.prependOlderTurns(sessionId, older);
      const olderNodes = older.map((turn) => renderCompletedTurn(turn, {
        sessionId,
        evidenceRecord: this.evidenceStore.get(EvidenceStore.turnKey(sessionId, turn.id)),
        busy: this.busy,
        onOpenInspector: (key, tab, extra) => this.openInspector(key, tab, extra),
        onOpenHistoricalEvidence: (turnId, number, trigger) => this.openHistoricalEvidence(sessionId, turnId, number, trigger),
        onDeleteTurn: (turnId, sid, trigger) => this.deleteTurn(turnId, sid, trigger),
        onResumeSummary: (turnId, sid, trigger) => this.resumeSummary(turnId, sid, trigger),
        onCopyError: (msg) => this.setQueryMessage(msg),
      }));
      this.byId('messages').prepend(...olderNodes);

      this.turns = [...older, ...this.turns];
      this.nextBefore = data.next_before_id ?? null;
      if (data.turn_count !== this.total) {
        this.serverSyncNeeded = true;
      }
      this.renderHeader();
      if (this.inspectorOpen) this.inspector.refreshChrome();
      panel.scrollTop = originalTop + panel.scrollHeight - originalHeight;
    } catch (error) {
      this.setQueryMessage('加载历史失败：' + error.message);
    } finally {
      this.setBusy(false);
    }
  }

  async refreshAfterDeletion(sessionId) {
    await runPostDeleteSync({
      sessionId,
      fetchConversation: (sid) => request('/api/conversations/' + encodeURIComponent(sid)),
      refreshSidebar: () => this.refreshSidebarLists(),
      onApplySession: (session) => this.applySession(session),
    });
  }

  async resumeSummary(turnId, sessionId, trigger) {
    if (this.active?.session_id !== sessionId) return;
    if (this.isSessionRunning(sessionId) || this.busy) {
      return this.showActionToast('当前会话正在处理，请稍候');
    }
    const label = trigger?.querySelector('.turn-action-label');
    if (label) label.textContent = '正在总结';
    this.setBusy(true);
    try {
      const saved = await jsonRequest('/api/history/' + encodeURIComponent(turnId) + '/resume-summary', 'POST',
        this.modelCatalogStore.getSelectedModelPayload());
      if (this.active?.session_id === sessionId) {
        this.turns = this.turns.map((item) => item.id === saved.id ? saved : item);
        this.renderTranscript();
        if (this.inspectorOpen) this.inspector.render();
      }
    } catch (error) {
      if (this.active?.session_id === sessionId) this.showActionToast(error.message);
    } finally {
      this.setBusy(false);
      if (label?.isConnected) label.textContent = '继续总结';
    }
  }

  async deleteTurn(turnId, sessionId, trigger = null) {
    if (this.isSessionRunning(sessionId)) return this.showActionToast('当前会话正在运行，暂不能删除问答');
    if (this.busy && !this.activeRun) return this.showActionToast('当前操作正在处理中，请稍候');
    if (!this.active || this.active.session_id !== sessionId) return this.showActionToast('会话已切换，请重新选择问答');
    const ok = await showConfirmDialog({
      title: '删除问答',
      message: '确定删除这轮问答？它也将从后续上下文中移除。',
      confirmText: '确认删除',
      danger: true,
      trigger,
    });
    if (!ok) return;
    if (this.isSessionRunning(sessionId)) return this.showActionToast('当前会话正在运行，暂不能删除问答');
    if (this.busy && !this.activeRun) return this.showActionToast('当前操作正在处理中，请稍候');
    if (this.active?.session_id !== sessionId) return this.showActionToast('会话已切换，请重新选择问答');
    this.setBusy(true);
    try {
      await request('/api/history/' + turnId, { method: 'DELETE' });
      await this.refreshAfterDeletion(sessionId);
    } catch (error) {
      this.setQueryMessage('删除问答失败：' + error.message);
    } finally {
      this.setBusy(false);
    }
  }

  async handleDeleteSession(session, trigger = null) {
    if (this.busy && !this.activeRun) return this.showActionToast('当前操作正在处理中，请稍候');
    if (!session) return this.showActionToast('请先选择会话');
    if (this.isSessionRunning(session.session_id)) return this.showActionToast('当前会话正在运行，暂不能删除');
    if (this.sidebarMutationBusy) return this.showActionToast('当前侧栏操作正在处理中，请稍候');
    const ok = await showConfirmDialog({
      title: '删除整个会话',
      message: `确定删除会话「${session.title}」及其中所有查询记录？删除后无法恢复。`,
      confirmText: '确认删除',
      danger: true,
      trigger,
    });
    if (!ok) return;
    if (this.isSessionRunning(session.session_id)) return this.showActionToast('当前会话正在运行，暂不能删除');
    if (this.sidebarMutationBusy) return this.showActionToast('当前侧栏操作正在处理中，请稍候');
    this.setSidebarMutationBusy(true);
    try {
      await request('/api/conversations/' + encodeURIComponent(session.session_id), { method: 'DELETE' });
      for (const run of this.runs.values()) if (run.sessionId === session.session_id || run.resultSessionId === session.session_id) this.runs.delete(run.key);
      if (this.active?.session_id === session.session_id) {
        await this.applySession(null);
      }
      await this.refreshSidebarLists();
    } catch (error) {
      this.setQueryMessage('删除会话失败：' + error.message);
    } finally {
      this.setSidebarMutationBusy(false);
    }
  }

  async handleCreateGroup(trigger = null, session = null) {
    if (this.busy && !this.activeRun) return this.showActionToast('当前操作正在处理中，请稍候');
    if (session && this.isSessionRunning(session.session_id)) return this.showActionToast('当前会话正在运行，暂不能归类');
    if (this.sidebarMutationBusy) return this.showActionToast('当前侧栏操作正在处理中，请稍候');
    const name = await showPromptDialog({
      title: session ? '创建并归类到数据集' : '新建数据集分组',
      message: session ? `将会话「${session.title}」归入新数据集。` : '数据集用于归类多个相关的分析会话（不影响会话绑定的底层数据源）。',
      label: '分组名称',
      placeholder: '例如：电商销售分析',
      confirmText: session ? '创建并归类' : '创建',
      trigger,
    });
    if (!name) return;
    if (session && this.isSessionRunning(session.session_id)) return this.showActionToast('当前会话正在运行，暂不能归类');
    if (this.sidebarMutationBusy) return this.showActionToast('当前侧栏操作正在处理中，请稍候');
    this.setSidebarMutationBusy(true);
    let group;
    try {
      group = await this.sidebarStore.createGroup(name);
      if (session) await this.sidebarStore.updateSessionMeta(session.session_id, { group_id: group.id });
      this.sidebarStore.revealFolder(group.id);
      this.showNotice('');
      await this.refreshSidebarLists();
    } catch (error) {
      if (group) await this.refreshSidebarLists();
      this.showNotice((group ? '数据集分组已创建，但会话归类失败：' : '创建数据集分组失败：') + error.message);
    } finally {
      this.setSidebarMutationBusy(false);
    }
  }

  async handleRenameGroup(group, trigger = null) {
    if (this.busy && !this.activeRun) return this.showActionToast('当前操作正在处理中，请稍候');
    if (!group) return this.showActionToast('请先选择数据集');
    if (this.sidebarMutationBusy) return this.showActionToast('当前侧栏操作正在处理中，请稍候');
    const name = await showPromptDialog({
      title: '重命名数据集分组',
      label: '新名称',
      initialValue: group.name,
      confirmText: '保存',
      trigger,
    });
    if (!name || name === group.name) return;
    if (this.sidebarMutationBusy) return this.showActionToast('当前侧栏操作正在处理中，请稍候');
    this.setSidebarMutationBusy(true);
    try {
      await this.sidebarStore.renameGroup(group.id, name);
      if (this.active?.group_id === group.id) {
        this.active.group_name = name;
      }
      this.showNotice('');
      await this.refreshSidebarLists();
    } catch (error) {
      this.showNotice('重命名数据集分组失败：' + error.message);
    } finally {
      this.setSidebarMutationBusy(false);
    }
  }

  async handleDeleteGroup(group, trigger = null) {
    if (this.busy && !this.activeRun) return this.showActionToast('当前操作正在处理中，请稍候');
    if (!group) return this.showActionToast('请先选择数据集');
    if (this.isGroupRunning(group.id)) return this.showActionToast('该数据集内有正在运行的会话，暂不能删除');
    if (this.sidebarMutationBusy) return this.showActionToast('当前侧栏操作正在处理中，请稍候');
    const ok = await showConfirmDialog({
      title: '删除数据集分组',
      message: `确定删除数据集分组「${group.name}」？该分组下的历史会话不会被删除，仅解除归类关联。`,
      confirmText: '确认删除',
      danger: true,
      trigger,
    });
    if (!ok) return;
    if (this.isGroupRunning(group.id)) return this.showActionToast('该数据集内有正在运行的会话，暂不能删除');
    if (this.sidebarMutationBusy) return this.showActionToast('当前侧栏操作正在处理中，请稍候');
    this.setSidebarMutationBusy(true);
    try {
      await this.sidebarStore.deleteGroup(group.id);
      this.sidebarStore.removePin('folder:' + group.id);
      if (this.active?.group_id === group.id) {
        this.active.group_id = null;
        this.active.group_name = null;
      }
      this.showNotice('');
      await this.refreshSidebarLists();
    } catch (error) {
      this.showNotice('删除数据集分组失败：' + error.message);
    } finally {
      this.setSidebarMutationBusy(false);
    }
  }

  async handleTogglePin(session) {
    if (session) await this.handleSidebarSessionUpdate(session, { pinned: !session.pinned });
  }

  async handleRenameSession(session, trigger = null) {
    if (this.busy && !this.activeRun) return this.showActionToast('当前操作正在处理中，请稍候');
    if (!session) return this.showActionToast('请先选择会话');
    if (this.isSessionRunning(session.session_id)) return this.showActionToast('当前会话正在运行，暂不能重命名');
    if (this.sidebarMutationBusy) return this.showActionToast('当前侧栏操作正在处理中，请稍候');
    const title = await showPromptDialog({
      title: '重命名会话',
      label: '会话标题',
      initialValue: session.title,
      trigger,
    });
    if (title && title !== session.title) await this.handleSidebarSessionUpdate(session, { title });
  }

  async handleSidebarSessionUpdate(session, patch, position = null) {
    if (this.busy && !this.activeRun) return this.showActionToast('当前操作正在处理中，请稍候');
    if (!session) return this.showActionToast('请先选择会话');
    if (this.isSessionRunning(session.session_id)) return this.showActionToast('当前会话正在运行，暂不能修改');
    if (this.sidebarMutationBusy) return this.showActionToast('当前侧栏操作正在处理中，请稍候');
    this.setSidebarMutationBusy(true);
    try {
      const updated = await this.sidebarStore.updateSessionMeta(session.session_id, patch);
      if (patch.group_id && updated.group_id === patch.group_id) this.sidebarStore.revealFolder(updated.group_id);
      const key = 'session:' + session.session_id;
      if (position) this.sidebarStore.movePin(key, position.key, position.after);
      else if (patch.pinned === false) this.sidebarStore.removePin(key);
      if (this.active?.session_id === session.session_id) {
        this.active.title = updated.title;
        this.active.pinned = updated.pinned;
        this.active.pinned_at = updated.pinned_at;
        this.active.group_id = updated.group_id;
        this.active.group_name = updated.group_name;
        this.renderHeader();
      }
      this.showNotice('');
      await this.refreshSidebarLists();
    } catch (error) {
      this.showNotice('更新会话失败：' + error.message);
    } finally {
      this.setSidebarMutationBusy(false);
    }
  }

  async handleAssignGroup(session, trigger = null) {
    if (this.busy && !this.activeRun) return this.showActionToast('当前操作正在处理中，请稍候');
    if (!session) return this.showActionToast('请先选择会话');
    if (this.isSessionRunning(session.session_id)) return this.showActionToast('当前会话正在运行，暂不能归类');
    if (this.sidebarMutationBusy) return this.showActionToast('当前侧栏操作正在处理中，请稍候');
    if (!this.sidebarStore.groups.length) return this.handleCreateGroup(trigger, session);
    const options = [
      ...this.sidebarStore.groups.map((g) => ({ value: g.id, label: g.name })),
      { value: '', label: '（不归类 / 移出数据集）' },
    ];
    const picked = await showSelectDialog({
      title: '归类到数据集',
      message: `为会话「${session.title}」选择目标数据集分组：`,
      label: '目标数据集',
      options,
      initialValue: session.group_id || this.sidebarStore.groups[0].id,
      confirmText: '保存归类',
      trigger,
    });
    if (picked !== null) await this.handleSidebarSessionUpdate(session, { group_id: picked || null });
  }

  closeTopbarSessionMenu(expectedMenu = null) {
    if (expectedMenu && this._topbarMenuEl !== expectedMenu) return;
    if (this._topbarMenuCleanup) {
      const cleanup = this._topbarMenuCleanup;
      this._topbarMenuCleanup = null;
      cleanup();
    }
    if (this._topbarMenuEl) {
      this._topbarMenuEl.remove();
      this._topbarMenuEl = null;
    }
  }

  openSessionActionsMenu(anchorBtn) {
    if (this._topbarMenuEl || this._topbarMenuCleanup) {
      this.closeTopbarSessionMenu();
      return;
    }
    if (this.busy && !this.activeRun) return this.showActionToast('当前操作正在处理中，请稍候');
    if (!this.active) return this.showActionToast('请先选择会话');
    const session = this.active;
    const targetSessionId = session.session_id;
    const source = this.sources.find((item) => item.id === session.source_id);

    const menu = document.createElement('div');
    menu.id = 'topbar-session-menu';
    menu.className = 'floating-menu';
    const items = [
      {
        icon: 'pin',
        label: session.pinned ? '取消置顶' : '置顶会话',
        action: () => this.handleTogglePin(session),
      },
      {
        folder: true,
        label: session.group_id ? '移动到其他数据集…' : '归类到数据集…',
        action: () => this.handleAssignGroup(session, anchorBtn),
      },
      { separator: true },
      {
        icon: 'trash',
        label: '删除整个会话',
        danger: true,
        action: () => this.handleDeleteSession(session, anchorBtn),
      },
    ];
    if (source && !session.source_deleted) {
      items.unshift({
        icon: 'settings',
        label: '管理分析口径…',
        action: () => this.editAnalysisScope(null, anchorBtn),
      });
      items.unshift({
        icon: 'source',
        label: '查看表结构',
        action: () => openSchemaModal(source.id, source.name, anchorBtn),
      });
    }
    for (const item of items) {
      if (item.separator) {
        const sep = document.createElement('div');
        sep.className = 'floating-menu-sep';
        menu.append(sep);
        continue;
      }
      const btn = document.createElement('button');
      btn.type = 'button';
      btn.className = 'floating-menu-item' + (item.danger ? ' is-danger' : '');
      btn.append(item.folder ? createFolderIcon() : createIcon(item.icon),
        Object.assign(document.createElement('span'), { textContent: item.label }));
      btn.addEventListener('click', () => {
        if (this._topbarMenuEl !== menu) return;
        this.closeTopbarSessionMenu(menu);
        if (this.busy && !this.activeRun) return this.showActionToast('当前操作正在处理中，请稍候');
        if (this.active?.session_id !== targetSessionId) return this.showActionToast('会话已切换，请重新打开菜单');
        item.action();
      });
      menu.append(btn);
    }
    this._topbarMenuEl = menu;
    document.body.append(menu);
    const rect = anchorBtn.getBoundingClientRect();
    menu.style.left = `${Math.max(8, rect.left)}px`;
    menu.style.top = `${rect.bottom + 4}px`;

    const dismiss = (event) => {
      if (this._topbarMenuEl !== menu) return;
      if (!menu.contains(event.target) && !anchorBtn.contains(event.target)) {
        this.closeTopbarSessionMenu(menu);
      }
    };
    const timerId = setTimeout(() => document.addEventListener('pointerdown', dismiss), 0);
    this._topbarMenuCleanup = () => {
      clearTimeout(timerId);
      document.removeEventListener?.('pointerdown', dismiss);
    };
  }

  setStopState(stopping) {
    const button = this.byId('stop-answer');
    const label = stopping ? '正在停止…' : '停止生成';
    button.disabled = stopping;
    button.setAttribute('aria-label', label);
    button.title = label;
    this.byId('stop-answer-label').textContent = label;
  }

  async stopGeneration() {
    if (!this.activeRun || this.activeRun.stopping) return;
    const run = this.activeRun;
    run.stopping = true;
    this.setStopState(true);
    if (run.id) {
      await this.requestStop(run);
    }
  }

  async requestStop(run) {
    try {
      await cancelStreamRun(run.id);
    } catch (error) {
      run.stopping = false;
      if (this.activeRun === run) {
        this.setStopState(false);
        this.setQueryMessage('停止请求失败：' + error.message);
      }
    }
  }

  async submitQuestion(event) {
    event.preventDefault();
    const input = this.byId('question');
    const question = input.value.trim();
    if (!question) {
      showFeedback(this.byId('notice'), '请先输入问题', 'error', {transient: true, floating: true, card:this.byId('query-form')});
      input.focus();
      return;
    }
    if (this.busy || this.activeRun || this.modelCatalogStore.isBusy()) {
      showFeedback(this.byId('notice'), '当前操作正在处理中，请稍候', 'warning', {transient: true, floating: true, card:this.byId('query-form')});
      return;
    }
    if ([...this.runs.values()].filter(run=>run.status==='running').length >= 4) {
      this.setQueryMessage('同时运行的分析过多，请等待已有分析结束。');
      return;
    }

    const selectedSource = this.sources.find((s) => s.id === this.sourceId);
    const sourceUsable = this.active ? Boolean(selectedSource) : Boolean(selectedSource && !selectedSource.archived);
    if (this.active?.source_id && !sourceUsable) {
      this.setQueryMessage('当前会话的数据源不可用，请新建会话。');
      return;
    }

    const sessionId = this.active?.session_id || null;
    this.setQueryMessage('');
    this.byId('chat-empty').hidden = true;
    this.setBusy(true);
    input.value = '';
    this.resizeComposer();

    const sendBtn = this.byId('send');
    const stopBtn = this.byId('stop-answer');
    sendBtn.hidden = true;
    stopBtn.hidden = false;
    this.setStopState(false);

    const run = {
      key:'pending-' + crypto.randomUUID(), id:null, stopping:false, status:'running',
      sessionId, sourceId:this.sourceId, groupId:this.active?.group_id || this.newSessionGroupId || null,
      title:this.active?.title || question.replace(/\s+/g,' ').slice(0,48), question,
      store:this.evidenceStore, snapshot:null,
    };
    this.activeRun = run;
    this.syncSendAvailability();
    this.runs.set(run.key,run);
    if (!sessionId) this.sidebarStore.setSectionCollapsed('recent',false);

    const liveRec = this.evidenceStore.startLiveRun(question, sessionId);
    // Only auto-follow the new live run when inspector is not already inspecting an older turn.
    if (!this.inspectorOpen || !this.evidenceStore.activeKey) {
      this.evidenceStore.activeKey = liveRec.key;
      if (this.inspectorOpen) {
        this.inspector.render();
      }
    } else {
      this.inspector.refreshChrome();
    }

    const pending = createPendingTurn(question, () => {
      this.openInspector(liveRec.key, 'sql', { trigger: pending.livePill });
    });
    this.byId('messages').append(pending.group);
    this.scrollBottom(true);
    this.setBusy(false);

    const startTime = performance.now();
    const timer = setInterval(() => {
      const secs = Math.floor((performance.now() - startTime) / 1000);
      const label = String(Math.floor(secs / 60)).padStart(2, '0') + ':' + String(secs % 60).padStart(2, '0');
      if (pending.elapsed.textContent !== label) pending.elapsed.textContent = label;
    }, 1000);
    const finishPending = () => {
      clearInterval(timer);
      if (pending.renderFrame !== null) cancelAnimationFrame(pending.renderFrame);
      pending.renderFrame = null;
      pending.renderScheduled = false;
    };

    try {
      const payload = {
        question,
        session_id: sessionId,
        source_id: run.sourceId || null,
        ...(!sessionId && run.groupId ? { group_id: run.groupId } : {}),
        ...this.modelCatalogStore.getSelectedModelPayload(),
      };
      let result;
      try {
        result = await streamQuery(payload, {
        onStarted: async (ev) => {
          run.id = ev.run_id;
          run.store.bindServerRunId(liveRec.key, ev.run_id);
          if (run.stopping) await this.requestStop(run);
        },
        onDelta: (ev) => {
          const panel = this.byId('chat-scroll');
          const wasHidden = pending.preview.hidden;
          const pinnedBefore = this.activeRun === run && wasHidden && (this.visible ? isNearBottom(panel) : this.pendingBottom);
          pending.preview.hidden = false;
          if (wasHidden && pinnedBefore) this.scrollBottom(true);
          pending.setStage('正在生成结论');
          pending.text += ev.text || '';
          if (!pending.renderScheduled) {
            pending.renderScheduled = true;
            pending.renderFrame = requestAnimationFrame(() => {
              pending.renderFrame = null;
              pending.renderScheduled = false;
              if (this.runs.get(run.key) !== run || run.status !== 'running') return;
              if (!pending.preview.hidden) pending.updatePreview();
              if (this.activeRun === run) {
                const pinned = this.visible ? isNearBottom(this.byId('chat-scroll')) : this.pendingBottom;
                if (pinned) this.scrollBottom(true);
                this.syncJumpLatest();
              }
            });
          }
        },
        onEvent: (ev) => {
          const pinned = this.activeRun === run && (this.visible ? isNearBottom(this.byId('chat-scroll')) : this.pendingBottom);
          if (ev.type === 'analysis_plan') {
            if (pending.setPlan(ev.plan)) {
              run.hasAnalysisPlan = true;
              if (pinned) this.scrollBottom(true);
            }
            return;
          }
          run.store.recordLiveEvent(liveRec.key, ev);
          const stage = liveStageLabel(ev);
          if (stage) pending.setStage(stage);
          if (ev.type === 'model_start' || ev.type === 'tool_start' || (ev.type === 'model_end' && ev.has_tools)) {
            pending.text = '';
            pending.preview.textContent = '';
            pending.preview.hidden = true;
          }
          if (this.activeRun === run && this.inspectorOpen && run.store.activeKey === liveRec.key) {
            this.inspector.render();
          }
          if (pinned) this.scrollBottom(true);
        },
        });
      } catch (streamError) {
        if (!streamError.prematureEof) throw streamError;
        pending.setStage('连接中断，正在核对保存结果');
        const receipt = await recoverStreamRun(run.id);
        if (receipt.status === 'completed') {
          let detail;
          try {
            detail = await request(
              '/api/conversations/' + encodeURIComponent(receipt.session_id) +
              '?before_id=' + (Number(receipt.turn_id) + 1),
              {signal: AbortSignal.timeout(10000)}
            );
          } catch (_) {
            const unknown = new Error('后台已报告回答保存成功，但暂时无法读取会话。请先检查左侧会话列表，不要重复提交。');
            unknown.outcomeUnknown = true;
            throw unknown;
          }
          const savedTurn = detail.turns?.find((turn) => Number(turn.id) === Number(receipt.turn_id));
          if (!savedTurn) {
            const unknown = new Error('后台已报告回答保存成功，但暂时无法读取该问答。请先检查左侧会话列表，不要重复提交。');
            unknown.outcomeUnknown = true;
            throw unknown;
          }
          result = {...savedTurn, session_id: receipt.session_id};
        } else if (receipt.status === 'failed') {
          throw new Error(receipt.detail || '分析失败，请检查本地服务后重试。');
        } else if (receipt.status === 'cancelled') {
          const stopped = new Error('已停止生成，未保存不完整的问答');
          stopped.stopped = true;
          throw stopped;
        } else {
          const unknown = new Error('无法确认后台分析结果。请先检查左侧会话列表，不要重复提交。');
          unknown.outcomeUnknown = true;
          throw unknown;
        }
      }

      finishPending();
      run.resultSessionId = result.session_id;
      if (this.activeRun !== run) {
        run.status = 'saved';
        if (run.groupId) this.sidebarStore.revealFolder(run.groupId);
        this.syncSidebarState();
        const refreshed = await this.refreshSidebarLists();
        if (refreshed && this.sidebarStore.sessions.some(item=>item.session_id === result.session_id)) this.runs.delete(run.key);
        return;
      }
      run.finalizing = true;
      this.setBusy(true);
      stopBtn.disabled = true;
      if (this.newSessionGroupId) this.sidebarStore.revealFolder(this.newSessionGroupId);
      this.newSessionGroupId = null;
      this.active = {
        ...this.active,
        session_id: result.session_id,
        source_id: this.sourceId,
        source_name: selectedSource?.name,
        title: this.active?.title || question.replace(/\s+/g, ' ').slice(0, 48),
      };
      const dupIdx = this.turns.findIndex((t) => t.id === result.id);
      if (dupIdx !== -1) {
        this.turns.splice(dupIdx, 1);
        this.serverSyncNeeded = true;
      } else {
        this.total += 1;
      }
      this.turns.push(result);
      this.rememberSession();

      const { saved, wasFollowingLive, wasViewingReplaced } = this.evidenceStore.promoteLiveRun(
        liveRec.key,
        result.session_id,
        result,
        this.inspectorOpen
      );

      const pinnedOnFinish = this.visible ? isNearBottom(this.byId('chat-scroll')) : this.pendingBottom;
      const completedNode = renderCompletedTurn(result, {
        sessionId: result.session_id,
        evidenceRecord: saved,
        busy: false,
        onOpenInspector: (key, tab, extra) => this.openInspector(key, tab, extra),
        onOpenHistoricalEvidence: (turnId, number, trigger) => this.openHistoricalEvidence(result.session_id, turnId, number, trigger),
        onDeleteTurn: (turnId, sid, trigger) => this.deleteTurn(turnId, sid, trigger),
        onResumeSummary: (turnId, sid, trigger) => this.resumeSummary(turnId, sid, trigger),
        onCopyError: (msg) => this.setQueryMessage(msg),
      });
      pending.group.replaceWith(completedNode);
      if (dupIdx !== -1) {
        this.renderTranscript();
      } else {
        this.renderHeader();
      }
      if (this.inspectorOpen) {
        if (wasFollowingLive || wasViewingReplaced) {
          this.inspector.render();
        } else {
          this.inspector.refreshChrome();
        }
      }
      if (pinnedOnFinish) this.scrollBottom(true);

      await runPostSubmitSync({
        sessionId: result.session_id,
        newlySavedId: result.id,
        getState: () => ({
          activeSessionId: this.active?.session_id || null,
          localTurns: this.turns,
          localTotal: this.total,
          localNextBefore: this.nextBefore,
          serverSyncNeeded: this.serverSyncNeeded,
        }),
        refreshSidebar: async () => {
          try {
            const res = await this.sidebarStore.refresh();
            if (res?.stale) return null;
            this.setSidebarNotice('');
            this.syncSidebarState();
            return this.sidebarStore.sessions.find((s) => s.session_id === result.session_id) || null;
          } catch (error) {
            this.sidebarStore.listReady = false;
            this.sidebar.renderSessions();
            this.setSidebarNotice('会话列表加载失败：' + error.message);
            return null;
          }
        },
        fetchConversation: (sid, beforeId) =>
          request(
            '/api/conversations/' + encodeURIComponent(sid) + (beforeId !== null ? '?before_id=' + beforeId : '')
          ),
        onSidebarMeta: (current) => {
          if (!this.active || this.active.session_id !== result.session_id) return;
          this.active.title = current.title;
          this.active.pinned = current.pinned;
          this.active.pinned_at = current.pinned_at;
          this.active.group_id = current.group_id;
          this.active.group_name = current.group_name;
          this.renderHeader();
        },
        onMatched: (refreshed) => {
          if (!this.active || this.active.session_id !== result.session_id) return;
          this.active.title = refreshed.title;
          this.renderHeader();
        },
        onReconcile: (pages, cursor) => this.reconcileSessionTurns(pages, cursor),
        onIncomplete: () => {
          this.serverSyncNeeded = true;
          this.showNotice('会话外部变更较多，请重新切换该会话以同步完整历史。');
        },
        onError: (err) => {
          this.showNotice('回答已保存，但会话同步失败：' + err.message);
        },
      });
    } catch (error) {
      finishPending();
      const retryHint = error.stopped && run.hasAnalysisPlan
        ? '。可修改原问题后再发送。'
        : '。输入已保留，可重试。';
      if (this.activeRun !== run) {
        run.store.discardLiveRun(liveRec.key);
        pending.group.remove();
        if (run.snapshot) run.snapshot.nodes = run.snapshot.nodes.filter(node=>node!==pending.group);
        run.status = 'failed';
        run.outcomeUnknown = error.outcomeUnknown === true;
        const detail = error.stopped ? '已停止生成，未保存不完整的问答' : run.outcomeUnknown ? error.message : '分析失败：' + String(error.message || '').replace(/[。.]\s*$/, '');
        run.errorDetail = run.outcomeUnknown ? detail : detail + retryHint;
        if (error.prematureEof || run.outcomeUnknown) await this.refreshSidebarLists();
        return;
      }
      run.finalizing = true;
      this.setBusy(true);
      const pinnedOnError = this.visible ? isNearBottom(this.byId('chat-scroll')) : this.pendingBottom;
      const wasViewingLive = this.evidenceStore.activeKey === liveRec.key;
      this.evidenceStore.discardLiveRun(liveRec.key);
      if (this.inspectorOpen) {
        if (wasViewingLive) this.inspector.render();
        else this.inspector.refreshChrome();
      }

      pending.group.remove();
      this.byId('chat-empty').hidden = this.turns.length > 0;
      const outcomeUnknown = error.outcomeUnknown === true;
      input.value = outcomeUnknown ? '' : question;
      this.resizeComposer();
      const detail = error.stopped
        ? '已停止生成，未保存不完整的问答'
        : outcomeUnknown
          ? error.message
          : '分析失败：' + String(error.message || '').replace(/[。.]\s*$/, '');
      this.setQueryMessage(outcomeUnknown ? detail : detail + retryHint);
      if (error.prematureEof || outcomeUnknown) {
        if (this.active?.session_id) this.serverSyncNeeded = true;
        const signal = AbortSignal.timeout(10000);
        await this.refreshSidebarLists({
          fetchSessions: () => request('/api/conversations', {signal}),
          fetchGroups: () => request('/api/conversation-groups', {signal}),
        });
      }
      if (pinnedOnError) this.scrollBottom(true);
    } finally {
      finishPending();
      if (this.activeRun === run) {
        const activeEl = document.activeElement;
        const restoreComposerFocus = !activeEl || activeEl === document.body || activeEl === input || activeEl === stopBtn || activeEl === sendBtn;
        this.runs.delete(run.key);
        this.activeRun = null;
        this.setBusy(false);
        this.syncSendAvailability();
        this.syncJumpLatest();
        if (this.visible && this.refreshWhenIdle) void this.refreshOnReturn();
        const focusInInspector = this.inspectorOpen && this.byId('inspector-panel')?.contains(activeEl);
        const isSheetOpen = this.inspectorOpen && this.shell.dataset.inspectorMode === 'sheet';
        if (this.visible && restoreComposerFocus && !focusInInspector && !isSheetOpen && !this.drawerOpen) {
          input.focus({preventScroll:true});
        }
      } else {
        // Never clear another session's busy/stop controls or replace its composer.
        this.syncSidebarState();
      }
    }
  }
}

// Application entry owns the single WorkspaceApp instance.
