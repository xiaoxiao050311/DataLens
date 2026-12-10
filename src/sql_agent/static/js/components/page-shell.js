import { request } from '@core/api';
import { readSidebarPreference, writeSidebarPreference } from '@core/layout-state';
import { ModelCatalogStore } from '@core/model-catalog';
import { SidebarStore } from '@core/sidebar-store';
import { showConfirmDialog } from '@components/confirm-dialog';
import { SidebarView } from '@components/sidebar';

const byId = (id) => document.getElementById(id);

export function mountPageShell({
  activePage,
  modelCatalogStore = null,
  hasUnsavedChanges = () => false,
  unsavedMessage = '当前页面有未保存的修改，离开后将丢失这些修改。确定继续吗？',
} = {}) {
  const shellEl = byId('app-shell');
  const sidebarEl = byId('sidebar');
  const overlayEl = byId('sidebar-overlay');
  const openBtn = byId('open-sidebar');

  const sidebarStore = new SidebarStore();
  const ownCatalog = !modelCatalogStore;
  const catalogStore = modelCatalogStore || new ModelCatalogStore();

  let manualCollapsed = readSidebarPreference();
  let drawerOpen = false;
  let busy = false;
  let destroyed = false;
  let navigating = false;
  let confirmedNavigation = false;
  let confirmedNavTimer = null;

  const clearConfirmedNav = () => {
    confirmedNavigation = false;
    if (confirmedNavTimer) {
      window.clearTimeout(confirmedNavTimer);
      confirmedNavTimer = null;
    }
  };

  const syncLayout = () => {
    if (!shellEl) return;
    const isMobile = window.innerWidth <= 768;
    if (!isMobile) {
      drawerOpen = false;
    }
    shellEl.dataset.sidebarEffective = isMobile
      ? 'drawer'
      : (manualCollapsed ? 'collapsed' : 'expanded');
    shellEl.dataset.drawerOpen = String(drawerOpen);
    if (overlayEl) overlayEl.hidden = !drawerOpen;
    openBtn?.setAttribute('aria-expanded', String(drawerOpen));
    sidebar.syncCollapseState(shellEl.dataset.sidebarEffective, drawerOpen);
  };

  const setDrawer = (open, returnFocus = false) => {
    drawerOpen = Boolean(open);
    syncLayout();
    if (drawerOpen) {
      sidebar.collapseBtn?.focus();
    } else if (returnFocus) {
      openBtn?.focus();
    }
  };

  const navigateTo = async (url, trigger = null) => {
    if (navigating) return;
    if (hasUnsavedChanges()) {
      navigating = true;
      let ok = false;
      try {
        ok = await showConfirmDialog({
          title: '离开当前页面？',
          message: unsavedMessage,
          confirmText: '放弃修改并离开',
          danger: true,
          trigger,
        });
      } finally {
        navigating = false;
      }
      if (!ok) return;
    }
    clearConfirmedNav();
    confirmedNavigation = true;
    confirmedNavTimer = window.setTimeout(clearConfirmedNav, 1500);
    setDrawer(false, false);
    window.location.assign(url);
  };

  const sidebar = new SidebarView(sidebarEl, {
    store: sidebarStore,
    activePage,
    allowSessionMutations: false,
    onToggleCollapse: () => {
      if (window.innerWidth <= 768) {
        setDrawer(!drawerOpen, true);
        return;
      }
      manualCollapsed = !manualCollapsed;
      writeSidebarPreference(manualCollapsed);
      syncLayout();
    },
    onCloseDrawer: () => setDrawer(false, false),
    onNewSession: () => {
      void navigateTo('/?new=1#analysis', sidebar.newBtn);
    },
    onSelectSession: (sessionId) => {
      const targetUrl = '/?session=' + encodeURIComponent(sessionId) + '#analysis';
      void navigateTo(targetUrl);
    },
    onRetry: () => {
      void loadSidebarData();
    },
    onNavigate: (href, event, link) => {
      if (link?.getAttribute('aria-current') === 'page') {
        event.preventDefault();
        setDrawer(false, window.innerWidth <= 768);
        return;
      }
      if (event.defaultPrevented || event.button !== 0 || event.metaKey || event.ctrlKey || event.shiftKey || event.altKey) {
        return;
      }
      if (hasUnsavedChanges()) {
        event.preventDefault();
        void navigateTo(href, link);
      } else {
        setDrawer(false, false);
      }
    },
  });

  const syncNavDot = (snap) => {
    const dot = sidebar.navStatusDot || byId('settings-nav-status');
    if (!dot) return;
    dot.className = 'model-dot ' + (snap.configured ? 'configured' : 'unconfigured');
  };

  const unsubscribeCatalog = catalogStore.subscribe(syncNavDot);

  async function loadSidebarData() {
    let sources = [];
    try {
      const [sourcesRes, refreshRes] = await Promise.allSettled([
        request('/api/sources'),
        sidebarStore.refresh(),
      ]);
      if (destroyed) return;
      if (sourcesRes.status === 'fulfilled' && Array.isArray(sourcesRes.value)) {
        sources = sourcesRes.value;
      }
      if (refreshRes.status === 'rejected') {
        sidebarStore.listReady = false;
        sidebar.renderSessions();
        return;
      }
      sidebar.setState({ busy, activeSessionId: null, sources });
    } catch (_) {
      if (destroyed) return;
      sidebarStore.listReady = false;
      sidebar.renderSessions();
    }
  }

  const onResize = () => syncLayout();
  const onOpenClick = () => setDrawer(true, true);
  const onOverlayClick = () => setDrawer(false, true);
  const onDocKeyDown = (event) => {
    if (event.key === 'Escape' && drawerOpen && !document.querySelector('dialog[open]')) {
      setDrawer(false, true);
    }
  };
  const onBeforeUnload = (event) => {
    if (confirmedNavigation) {
      clearConfirmedNav();
      return;
    }
    if (!hasUnsavedChanges()) return;
    event.preventDefault();
    event.returnValue = '';
  };
  const onPageShow = (event) => {
    clearConfirmedNav();
    if (!event.persisted) return;
    void loadSidebarData();
    if (!catalogStore.isBusy()) {
      void catalogStore.load();
    }
  };

  window.addEventListener('resize', onResize);
  window.addEventListener('beforeunload', onBeforeUnload);
  window.addEventListener('pageshow', onPageShow);
  openBtn?.addEventListener('click', onOpenClick);
  overlayEl?.addEventListener('click', onOverlayClick);
  document.addEventListener('keydown', onDocKeyDown);

  syncLayout();
  void loadSidebarData();
  if (ownCatalog) {
    void catalogStore.load();
  } else {
    syncNavDot(catalogStore.snapshot());
  }

  return {
    sidebarStore,
    sidebar,
    modelCatalogStore: catalogStore,
    syncLayout,
    navigateTo,
    refreshSessions: loadSidebarData,
    setBusy(nextBusy) {
      busy = Boolean(nextBusy);
      sidebar.setState({ busy });
    },
    destroy() {
      if (destroyed) return;
      destroyed = true;
      clearConfirmedNav();
      window.removeEventListener('resize', onResize);
      window.removeEventListener('beforeunload', onBeforeUnload);
      window.removeEventListener('pageshow', onPageShow);
      openBtn?.removeEventListener('click', onOpenClick);
      overlayEl?.removeEventListener('click', onOverlayClick);
      document.removeEventListener('keydown', onDocKeyDown);
      unsubscribeCatalog();
      sidebar.destroy();
    },
  };
}
