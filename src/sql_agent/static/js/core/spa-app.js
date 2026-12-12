import { request } from '@core/api';
import { createLatestRequestGuard } from './spa-request-guard.js?v=2.0.0';
import { ModelCatalogStore } from '@core/model-catalog';
import { SidebarStore } from '@core/sidebar-store';
import { readSidebarPreference, writeSidebarPreference, readSidebarWidth, writeSidebarWidth } from '@core/layout-state';
import { bindSidebarResize } from './sidebar-resize.js?v=1';
import { SidebarView } from '@components/sidebar';
import { showFeedback } from '../components/feedback.js?v=2.0.2';
import { WorkspaceApp } from '../pages/workspace.js?v=2.0.22';
import { prepareSecondaryController } from './spa-secondary.js?v=2.0.23';
import { createSpaRouter } from './spa-router.js?v=2.0.1';
import { createSpaOutlet } from './spa-outlet.js?v=2.0.2';
import { parseAppRoute, getInternalNavigation } from './spa-route.js?v=2.0.1';
import { createSettingsModal } from './settings-modal.js?v=17';

const initial = parseAppRoute(location.href, location.href);
const shell = document.getElementById('app-shell');
const main = [...shell.children].find(node => node.tagName === 'MAIN');
const overlay = document.getElementById('sidebar-overlay');
const initialStyle = [...document.querySelectorAll('link[rel="stylesheet"]')].find(link =>
  new URL(link.href).pathname === '/static/styles/' + initial?.page + '.css');
if (!initial || !main || !initialStyle) throw new Error('Invalid DataLens application shell');

const modelCatalogStore = new ModelCatalogStore();
const sidebarStore = new SidebarStore();
let activePage = initial.page, lastPage = initial.page, router, outlet, workspace = null;
let workspaceInitialized = false, workspaceNeedsRefresh = false;
let drawerOpen = false, sourceList = [], workspaceState = {busy:false, mutationBusy:false, activeSessionId:null, sources:[], runningSessions:[]};
const busyPages = new Map();
const sidebarRefreshGuard = createLatestRequestGuard();
const notice = document.createElement('div');
notice.className = 'spa-navigation-notice';
notice.setAttribute('role','status');
notice.hidden = true;
document.body.append(notice);
function report(error) {
  showFeedback(notice, error?.message || String(error), 'error', {floating:true});
}
function renderSidebar() {
  const scroll = sidebar.groupsContainer.scrollTop;
  sidebar.setState({
    busy: Boolean(activePage === 'workspace' ? workspaceState.busy : busyPages.get(activePage)),
    mutationBusy: Boolean(activePage === 'workspace' ? workspaceState.mutationBusy : busyPages.get(activePage)),
    runningSessions: workspaceState.runningSessions,
    activeSessionId: activePage === 'workspace' ? workspaceState.activeSessionId : null,
    sources: workspace ? workspaceState.sources : sourceList,
  });
  sidebar.groupsContainer.scrollTop = scroll;
}
function syncSecondaryLayout({width = readSidebarWidth(), collapsed = readSidebarPreference()} = {}) {
  if (activePage === 'workspace') return;
  const mobile = innerWidth <= 768;
  if (!mobile) drawerOpen = false;
  shell.style.setProperty('--sidebar-width', width + 'px');
  shell.dataset.sidebarEffective = mobile ? 'drawer' : collapsed ? 'collapsed' : 'expanded';
  shell.dataset.drawerOpen = String(drawerOpen);
  shell.dataset.inspectorMode = 'docked';
  shell.dataset.inspectorOpen = 'false';
  overlay.hidden = !drawerOpen;
  document.getElementById('open-sidebar')?.setAttribute('aria-expanded', String(drawerOpen));
  sidebar.syncCollapseState(shell.dataset.sidebarEffective, drawerOpen);
}
function setDrawer(open, focus = false) {
  if (activePage === 'workspace' && workspace) { workspace.setDrawer(open, focus); return; }
  drawerOpen = Boolean(open);
  syncSecondaryLayout();
  if (focus) (open ? sidebar.collapseBtn : document.getElementById('open-sidebar'))?.focus({preventScroll:true});
}
function toggleSidebar() {
  if (activePage === 'workspace' && workspace) { workspace.toggleSidebarCollapse(); return; }
  if (innerWidth <= 768) setDrawer(!drawerOpen, true);
  else { writeSidebarPreference(!readSidebarPreference()); syncSecondaryLayout(); }
}
function newSession() {
  if (activePage === 'workspace' && workspace) void workspace.selectSession(null);
  else void router.navigate('/?new=1#analysis');
}
function selectSession(id) {
  if (activePage === 'workspace' && workspace) void workspace.selectSession(id);
  else void router.navigate('/?session=' + encodeURIComponent(id) + '#analysis');
}
async function refreshSidebar() {
  const revision = sidebarRefreshGuard.begin();
  if (workspace && activePage === 'workspace') return workspace.retrySidebarLoad();
  const results = await Promise.allSettled([request('/api/sources'), sidebarStore.refresh()]);
  if (!sidebarRefreshGuard.isCurrent(revision)) return;
  if (results[0].status === 'fulfilled') {
    sourceList = results[0].value;
    if (workspace && !workspace.busy) workspaceState.sources = sourceList;
  }
  renderSidebar();
}
const action = method => (...args) => {
  if (activePage === 'workspace' && workspace && !workspace.busy && !workspace.activeRun) void workspace[method](...args);
};
const sidebar = new SidebarView(document.getElementById('sidebar'), {
  store: sidebarStore, activePage, allowSessionMutations: activePage === 'workspace',
  onToggleCollapse: toggleSidebar,
  onCloseDrawer: () => setDrawer(false),
  onNavigate: (href,event,link) => {
    if (event.defaultPrevented || event.button !== 0 || event.metaKey || event.ctrlKey || event.shiftKey || event.altKey) return;
    if (link.getAttribute('aria-current') === 'page') { event.preventDefault(); setDrawer(false); }
    // Other same-origin links are delegated to the router's one document listener.
  },
  onNewSession: newSession, onSelectSession: selectSession, onRetry: () => void refreshSidebar(),
  onNewSessionInGroup: group => activePage === 'workspace' && void workspace?.selectSession(null, group.id),
  onCreateGroup: action('handleCreateGroup'), onRenameGroup: action('handleRenameGroup'),
  onDeleteGroup: action('handleDeleteGroup'), onTogglePin: action('handleTogglePin'),
  onUpdateSession: action('handleSidebarSessionUpdate'), onRenameSession: action('handleRenameSession'),
  onDeleteSession: action('handleDeleteSession'),
});
const shared = {
  modelCatalogStore, sidebarStore,
  workspaceSidebar: {
    get collapseBtn() { return sidebar.collapseBtn; },
    syncCollapseState: (...args) => sidebar.syncCollapseState(...args),
    setState(next) { workspaceState = {...workspaceState, ...next}; renderSidebar(); },
    renderSessions: renderSidebar,
  },
  consumeWorkspaceRoute(route) {
    if (route) router.replaceCurrent('/' + (route.hash || '#analysis'), route.href);
  },
};
const secondaryShell = page => ({
  modelCatalogStore,
  setBusy(busy) { busyPages.set(page, Boolean(busy)); if (activePage === page) renderSidebar(); },
});
const isCommand = route => route.page === 'workspace' &&
  ['new','source','session','prompt'].some(key => new URLSearchParams(route.search).has(key));
function workspaceController(view) {
  return {
    activate() {
      if (!workspace) workspace = new WorkspaceApp({main:view.main, sharedShell:shared});
      else workspace.resume();
    },
    deactivate() { workspace?.suspend(); },
    needsProtection() { return Boolean(workspace?.hasActiveRuns); },
    canLeave() { return !document.querySelector('dialog[open]') && !workspace?.busy; },
    canDeactivate() { return this.canLeave(); },
  };
}
function controllerFor(route,view) {
  if (route.page === 'workspace') return workspaceController(view);
  return prepareSecondaryController(route,view,{sharedShell:secondaryShell(route.page)});
}
function routeChrome(route) {
  sidebarResize.cancel();
  sidebarRefreshGuard.invalidate();
  activePage = route.page;
  drawerOpen = false;
  sidebar.setActivePage(activePage,{activeSessionId: workspaceState.activeSessionId,allowSessionMutations:activePage === 'workspace'});
  if (activePage === 'workspace') { workspace?.syncLayout(); }
  else syncSecondaryLayout();
  renderSidebar();
}
function afterNavigate(route) {
  showFeedback(notice,'');
  const leftSources = lastPage === 'sources' && route.page !== 'sources';
  if (leftSources) workspaceNeedsRefresh = true;
  const returned = lastPage !== 'workspace' && route.page === 'workspace';
  lastPage = route.page;
  if (route.page !== 'workspace') {
    if (leftSources) void refreshSidebar();
    return;
  }
  if (!workspaceInitialized) {
    workspaceInitialized = true;
    workspaceNeedsRefresh = false;
    workspace.refreshWhenIdle = false;
    void workspace.initialize(route);
  } else if (isCommand(route)) {
    workspaceNeedsRefresh = false;
    void workspace.navigateCommand(route);
  } else if (returned && (workspaceNeedsRefresh || workspace.refreshWhenIdle)) {
    workspaceNeedsRefresh = false;
    void workspace.refreshOnReturn();
  }
}
const sidebarResize = bindSidebarResize({shell, sidebar: sidebar.root,
  getState: () => ({width: readSidebarWidth(), collapsed: readSidebarPreference()}),
  apply(state, persist) {
    if (persist) { writeSidebarWidth(state.width); writeSidebarPreference(state.collapsed); }
    if (activePage === 'workspace' && workspace) {
      workspace.desiredSidebarWidth = state.width;
      workspace.manualCollapsed = state.collapsed;
      workspace.syncLayout();
      if (persist && !state.collapsed && shell.dataset.sidebarEffective === 'collapsed' && workspace.inspectorOpen) workspace.closeInspector();
    } else syncSecondaryLayout(state);
  },
});
const initialView = { main, dialogs:[...document.querySelectorAll('body > dialog')] };
const initialController = controllerFor(initial,initialView);
outlet = createSpaOutlet({
  shell, sidebar, initialStyle, initialDialogs: initialView.dialogs, initialController,
  prepareController: (route,view) => controllerFor(route,view),
  onRouteChange: routeChrome, retain: pageClass => pageClass === 'page-workspace',
});
const settingsModal = createSettingsModal({
  sharedShell: secondaryShell('settings'),
  canOpen: () => activePage !== 'settings' && !router.busy && !busyPages.get(activePage) &&
    !workspaceState.busy,
  beforeOpen: () => setDrawer(false),
  onError: report,
});
// Settings links open a utility overlay without replacing the current workbench.
document.addEventListener('click', event => {
  const link = event.target?.closest?.('a[href]');
  const route = getInternalNavigation(event, link, location.href);
  if (route?.page !== 'settings' || activePage === 'settings') return;
  event.preventDefault();
  void settingsModal.open(link);
}, true);
router = createSpaRouter({
  prepare: outlet.prepare,
  async canLeave() {
    if (!await settingsModal.close()) return false;
    return outlet.canLeave();
  },
  canEnter(route) {
    if (isCommand(route) && workspace?.busy) { report('当前会话正在加载或保存，请稍后重试。'); return false; }
    return true;
  },
  afterNavigate,
  onError: report,
});
initialController.activate(initial);
routeChrome(initial);
afterNavigate(initial);
if (initial.page !== 'workspace') {
  void refreshSidebar();
  if (initial.page !== 'settings') void modelCatalogStore.load();
}
overlay.addEventListener('click', () => setDrawer(false,true));
document.addEventListener('click',event => {
  if (activePage !== 'workspace' && event.target.closest?.('#open-sidebar')) setDrawer(true,true);
});
document.addEventListener('keydown',event => {
  if (activePage !== 'workspace' && event.key === 'Escape' && drawerOpen && !event.defaultPrevented && !document.querySelector('dialog[open]')) {
    event.preventDefault(); setDrawer(false,true);
  }
});
window.addEventListener('resize',syncSecondaryLayout);
window.addEventListener('beforeunload',event => {
  if (outlet.needsProtection || settingsModal.needsProtection || Boolean(workspace?.hasActiveRuns)) { event.preventDefault(); event.returnValue = ''; }
});
window.addEventListener('pageshow',event => {
  if (event.persisted) { void modelCatalogStore.load(); void refreshSidebar(); }
});
shell.dataset.navigation = 'spa';
