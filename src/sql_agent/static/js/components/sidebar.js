import { createIcon, createBrandMark, createFolderIcon, setFolderIcon, createSettingsIcon, createSourceNavIcon, createEvaluationNavIcon, createSidebarToggleIcon, setSidebarToggleIcon } from '@components/icons';
import { bindSidebarDrag } from './sidebar-drag.js?v=3';

function el(tag, className, text) {
  const node = document.createElement(tag);
  if (className) node.className = className;
  if (text !== undefined) node.textContent = text;
  return node;
}

export class SidebarView {
  constructor(rootEl, options = {}) {
    this.root = rootEl;
    this.store = options.store;
    this.callbacks = options;
    this.activePage = options.activePage || 'workspace';
    this.allowSessionMutations = options.allowSessionMutations !== false;
    this.busy = false;
    this.mutationBusy = false;
    this.runningSessions = [];
    this.activeSessionId = null;
    this.sources = [];
    this.searchVisible = false;
    this.openMenuEl = null;
    this._destroyed = false;
    this._onDocPointerDown = null;
    this._onDocKeyDown = null;

    this._buildShell();
    this.drag = bindSidebarDrag(this.groupsContainer, {
      enabled: key => !this._destroyed &&
        (key.startsWith('section:') || (!this.mutationBusy && this.allowSessionMutations && this.store.listReady && !this.runningSessions.some(run=>run.status==='running' && key==='session:'+run.sessionId))),
      onStart: () => { this._closeMenu(); this._hideTooltip(); },
      onDrop: (drag, target) => this._applyDrop(drag, target),
    });
    this._bindGlobalDismiss();
  }

  _bindNavLink(link) {
    link.addEventListener('click', (event) => {
      if (this._destroyed) return;
      if (this.callbacks.onNavigate) {
        this.callbacks.onNavigate(link.getAttribute('href'), event, link);
      } else {
        this.callbacks.onCloseDrawer?.();
      }
    });
  }

  _buildShell() {
    this.root.replaceChildren();

    // Header: DataLens Brand + Search + Collapse Toggle
    const header = el('div', 'sidebar-header');
    const brand = el('a', 'sidebar-brand');
    brand.id = 'analysis-link';
    brand.href = this.activePage === 'workspace' ? '#analysis' : '/#analysis';
    brand.setAttribute('aria-label', 'DataLens 首页');
    if (this.activePage === 'workspace') {
      brand.setAttribute('aria-current', 'page');
    }
    brand.append(createBrandMark(), el('span', 'sidebar-brand-text', 'DataLens'));
    this._bindNavLink(brand);

    const headerActions = el('div', 'sidebar-header-actions');
    this.searchBtn = el('button', 'icon-btn sidebar-search-trigger');
    this.searchBtn.type = 'button';
    this.searchBtn.title = '搜索会话';
    this.searchBtn.setAttribute('aria-label', '搜索会话');
    this.searchBtn.append(createIcon('search'));
    this.searchBtn.addEventListener('click', () => {
      this.searchVisible = !this.searchVisible;
      if (!this.searchVisible) {
        this.searchInput.value = '';
        this.store.filterText = '';
        this.renderSessions();
      }
      this._syncSearchVisibility();
      if (this.searchVisible) this.searchInput.focus();
    });

    this.collapseBtn = el('button', 'icon-btn sidebar-collapse-toggle');
    this.collapseBtn.id = 'sidebar-collapse-btn';
    this.collapseBtn.type = 'button';
    this.collapseBtn.setAttribute('aria-label', '显示/隐藏侧边栏');
    const collapsedMark = createBrandMark();
    collapsedMark.classList.add('sidebar-collapse-mark');
    this.collapseIcon = createSidebarToggleIcon();
    this.collapseBtn.append(collapsedMark, this.collapseIcon);
    this.collapseBtn.addEventListener('click', () => this.callbacks.onToggleCollapse?.());
    this._bindTooltip(this.collapseBtn, '显示/隐藏侧边栏');

    headerActions.append(this.searchBtn, this.collapseBtn);
    header.append(brand, headerActions);

    // Primary Actions: New Session + Sources + Evaluation
    const primary = el('div', 'sidebar-primary-actions');
    this.newBtn = el('button', 'sidebar-nav-link sidebar-new-btn');
    this.newBtn.id = 'new-session';
    this.newBtn.type = 'button';
    this.newBtn.title = '新建会话';
    this.newBtn.setAttribute('aria-label', '新建会话');
    this._syncNewSessionCurrent();
    this.newBtn.append(createIcon('compose'), el('span', 'sidebar-nav-label', '新建会话'));
    this.newBtn.addEventListener('click', () => this.callbacks.onNewSession?.());

    const nav = el('nav', 'sidebar-nav');
    nav.setAttribute('aria-label', '主要功能');

    const sourcesLink = el('a', 'sidebar-nav-link');
    sourcesLink.href = '/sources';
    sourcesLink.title = '数据源';
    sourcesLink.setAttribute('aria-label', '数据源');
    if (this.activePage === 'sources') sourcesLink.setAttribute('aria-current', 'page');
    sourcesLink.append(createSourceNavIcon(), el('span', 'sidebar-nav-label', '数据源'));
    this._bindNavLink(sourcesLink);

    const evalLink = el('a', 'sidebar-nav-link');
    evalLink.id = 'evaluation-link';
    evalLink.href = '/evaluation';
    evalLink.title = '模型评估';
    evalLink.setAttribute('aria-label', '模型评估');
    if (this.activePage === 'evaluation') evalLink.setAttribute('aria-current', 'page');
    evalLink.append(createEvaluationNavIcon(), el('span', 'sidebar-nav-label', '模型评估'));
    this._bindNavLink(evalLink);

    nav.append(this.newBtn, sourcesLink, evalLink);
    primary.append(nav);

    // Inline Search Box
    this.searchBox = el('div', 'sidebar-search-box');
    this.searchBox.hidden = true;
    const searchWrap = el('div', 'sidebar-search-input-wrap search-field');
    this.searchInput = el('input');
    this.searchInput.id = 'session-search';
    this.searchInput.type = 'search';
    this.searchInput.placeholder = '搜索会话或数据集…';
    this.searchInput.setAttribute('aria-label', '搜索会话');
    this.searchInput.autocomplete = 'off';
    this.searchInput.addEventListener('input', () => {
      this.store.filterText = this.searchInput.value;
      this.renderSessions();
    });
    this.searchInput.addEventListener('keydown', (event) => {
      if (event.key === 'Escape') {
        this.searchInput.value = '';
        this.store.filterText = '';
        this.searchVisible = false;
        this._syncSearchVisibility();
        this.renderSessions();
        this.searchBtn.focus();
      }
    });
    searchWrap.append(createIcon('search'), this.searchInput);
    this.searchBox.append(searchWrap);

    // Three Independently Collapsible Session Groups
    this.groupsContainer = el('div', 'sidebar-groups');
    this.groupsContainer.id = 'session-list';
    this.groupsContainer.setAttribute('aria-label', '会话分组导航');

    // Footer: System Settings
    const footer = el('div', 'sidebar-footer');
    this.settingsLink = el('a', 'sidebar-settings-link');
    this.settingsLink.id = 'open-model-settings';
    this.settingsLink.href = '/settings';
    this.settingsLink.title = '设置';
    this.settingsLink.setAttribute('aria-label', '设置');
    if (this.activePage === 'settings') this.settingsLink.setAttribute('aria-current', 'page');
    this.settingsLink.append(
      createSettingsIcon(),
      el('span', 'sidebar-nav-label', '设置')
    );
    this._bindNavLink(this.settingsLink);
    footer.append(this.settingsLink);

    this.root.append(header, primary, this.searchBox, this.groupsContainer, footer);
  }

  _syncSearchVisibility() {
    const show = this.searchVisible || Boolean(this.store.filterText.trim());
    this.searchBox.hidden = !show;
  }

  _bindGlobalDismiss() {
    this._onDocPointerDown = (event) => {
      if (this.openMenuEl && !this.openMenuEl.contains(event.target) && !event.target.closest?.('.session-row-more, .folder-row-more')) {
        this._closeMenu();
      }
    };
    this._onDocKeyDown = (event) => {
      if (event.key === 'Escape' && this.openMenuEl && !event.defaultPrevented) {
        event.preventDefault();
        if (!this.closeSubmenu?.(true)) this._closeMenu(true);
      }
    };
    document.addEventListener('pointerdown', this._onDocPointerDown);
    document.addEventListener('keydown', this._onDocKeyDown);
    this._onViewportChange = () => { this._closeMenu(); this._hideTooltip(); this.drag.cancel(); };
    this._onDocScroll = event => {
      this._hideTooltip();
      if (this.openMenuEl && !this.openMenuEl.contains(event.target)) this._closeMenu();
    };
    window.addEventListener('resize',this._onViewportChange);
    document.addEventListener('scroll',this._onDocScroll,true);
  }

  destroy() {
    if (this._destroyed) return;
    this._destroyed = true;
    this.drag.destroy();
    this._hideTooltip();
    this._closeMenu();
    if (this._onDocPointerDown) {
      document.removeEventListener?.('pointerdown', this._onDocPointerDown);
      this._onDocPointerDown = null;
    }
    if (this._onDocKeyDown) {
      document.removeEventListener?.('keydown', this._onDocKeyDown);
      this._onDocKeyDown = null;
    }
    window.removeEventListener('resize',this._onViewportChange);
    document.removeEventListener('scroll',this._onDocScroll,true);
    this.root.replaceChildren();
  }

  _closeMenu(restoreFocus=false) {
    if (this.openMenuEl) {
      this.closeSubmenu?.();
      this.closeSubmenu = null;
      this.openMenuEl.remove();
      this.openMenuEl = null;
      const anchor=this.menuAnchor;
      this.menuAnchor=null;
      anchor?.setAttribute('aria-expanded','false');
      if(restoreFocus&&anchor?.isConnected)anchor.focus({preventScroll:true});
    }
  }

  _rowAction(className, icon, label, action, more = false) {
    const button = el('button', 'sidebar-row-action ' + className);
    button.type = 'button';
    button.disabled = this.mutationBusy;
    button.setAttribute('aria-label', label);
    button.append(createIcon(icon));
    button.addEventListener('click', () => action(button));
    if (more) {
      button.setAttribute('aria-haspopup', 'menu');
      button.setAttribute('aria-expanded', 'false');
      this._bindTooltip(button, '更多');
    } else {
      button.title = label;
    }
    return button;
  }

  _bindTooltip(button, label, available = () => true) {
    button.addEventListener('pointerenter', event => {
      if (event.pointerType !== 'mouse' || button.disabled || this.openMenuEl || !available()) return;
      this._hideTooltip();
      this.tooltipTimer = setTimeout(() => {
        if (!button.isConnected || this.openMenuEl || !available()) return;
        const tip = el('div', 'sidebar-tooltip', label);
        tip.setAttribute('aria-hidden', 'true');
        document.body.append(tip);
        const rect = button.getBoundingClientRect();
        tip.style.left = Math.max(8, Math.min(innerWidth - tip.offsetWidth - 8, rect.left + (rect.width - tip.offsetWidth) / 2)) + 'px';
        tip.style.top = (rect.bottom + tip.offsetHeight + 12 < innerHeight ? rect.bottom + 5 : rect.top - tip.offsetHeight - 5) + 'px';
        this.tooltip = tip;
      }, 350);
    });
    for (const type of ['pointerleave', 'pointerdown']) button.addEventListener(type, () => this._hideTooltip());
  }

  _hideTooltip() {
    clearTimeout(this.tooltipTimer);
    this.tooltip?.remove();
    this.tooltip = null;
  }

  _openContextMenu(anchor, items) {
    if (this.menuAnchor === anchor) { this._closeMenu(true); return; }
    this._closeMenu();
    this._hideTooltip();
    const container = el('div', 'sidebar-context-menu');
    let submenu = null, submenuTrigger = null, submenuIcon = null, closeTimer;
    const dimensions = { maxHeight: Math.max(0, innerHeight - 16) + 'px', maxWidth: Math.max(0, innerWidth - 16) + 'px' };
    const enabledButtons = panel => [...panel.querySelectorAll('button:not(:disabled)')];
    const closeSubmenu = (restore = false) => {
      clearTimeout(closeTimer);
      if (!submenu) return false;
      submenu.remove();
      submenu = null;
      submenuTrigger.setAttribute('aria-expanded', 'false');
      if (submenuIcon) setFolderIcon(submenuIcon, false);
      if (restore) submenuTrigger.focus({ preventScroll: true });
      submenuTrigger = null;
      submenuIcon = null;
      return true;
    };
    const scheduleClose = () => {
      clearTimeout(closeTimer);
      closeTimer = setTimeout(closeSubmenu, 160);
    };
    const buildPanel = (entries, parentTrigger = null) => {
      const panel = el('div', 'floating-menu sidebar-context-panel');
      panel.setAttribute('role', 'menu');
      Object.assign(panel.style, dimensions);
      const shortcuts = new Map();
      for (const item of entries) {
        if (item.separator) {
          panel.append(el('div', 'floating-menu-sep'));
          continue;
        }
        const button = el('button', 'floating-menu-item' + (item.danger ? ' is-danger' : ''));
        button.type = 'button';
        button.setAttribute('role', 'menuitem');
        button.disabled = Boolean(item.disabled || this.mutationBusy);
        const folderIcon = item.folderExpanded === undefined ? null : createFolderIcon(item.folderExpanded);
        if (folderIcon) button.append(folderIcon);
        else if (item.icon) button.append(createIcon(item.icon));
        button.append(el('span', 'sidebar-menu-label', item.label));
        if (item.shortcut) {
          const key = el('kbd', 'sidebar-menu-key', item.shortcut);
          key.setAttribute('aria-hidden', 'true');
          button.setAttribute('aria-keyshortcuts', item.shortcut);
          button.append(key);
          shortcuts.set(item.shortcut.toLowerCase(), button);
        }
        if (item.children) {
          button.append(createIcon('chevron-right'));
          button.setAttribute('aria-haspopup', 'menu');
          button.setAttribute('aria-expanded', 'false');
          const openSubmenu = (focus) => {
            clearTimeout(closeTimer);
            if (submenuTrigger !== button) {
              closeSubmenu();
              submenu = buildPanel(item.children, button);
              submenu.classList.add('sidebar-submenu');
              container.append(submenu);
              const parent = panel.getBoundingClientRect();
              const rect = button.getBoundingClientRect();
              const width = submenu.offsetWidth, height = submenu.offsetHeight;
              const desired = parent.right + width <= innerWidth - 8 ? parent.right - 2 : parent.left - width + 2;
              submenu.style.left = Math.max(8, Math.min(innerWidth - width - 8, desired)) + 'px';
              submenu.style.top = Math.max(8, Math.min(innerHeight - height - 8, rect.top)) + 'px';
              submenuTrigger = button;
              submenuIcon = folderIcon;
              button.setAttribute('aria-expanded', 'true');
              if (submenuIcon) setFolderIcon(submenuIcon, true);
            }
            if (focus) enabledButtons(submenu)[0]?.focus({ preventScroll: true });
          };
          button.addEventListener('pointerenter', event => {
            if (event.pointerType === 'mouse' && !button.disabled) openSubmenu(false);
          });
          button.addEventListener('click', () => openSubmenu(true));
          button.addEventListener('keydown', event => {
            if (event.key !== 'ArrowRight') return;
            event.preventDefault();
            openSubmenu(true);
          });
        } else {
          if (!parentTrigger) button.addEventListener('pointerenter', scheduleClose);
          button.addEventListener('click', () => {
            this._closeMenu(true);
            item.action?.();
          });
        }
        panel.append(button);
      }
      if (parentTrigger) {
        panel.addEventListener('pointerenter', () => clearTimeout(closeTimer));
        panel.addEventListener('pointerleave', scheduleClose);
      }
      panel.addEventListener('keydown', event => {
        if (event.key === 'Tab') {
          this._closeMenu(true);
          return;
        }
        if (parentTrigger && event.key === 'ArrowLeft') {
          event.preventDefault();
          closeSubmenu(true);
          return;
        }
        const shortcut = shortcuts.get(event.key.toLowerCase());
        if (shortcut && !event.altKey && !event.ctrlKey && !event.metaKey) {
          event.preventDefault();
          shortcut.click();
          return;
        }
        const buttons = enabledButtons(panel);
        if (!['ArrowDown', 'ArrowUp', 'Home', 'End'].includes(event.key) || !buttons.length) return;
        event.preventDefault();
        const index = buttons.indexOf(document.activeElement);
        const next = event.key === 'Home' ? 0 : event.key === 'End' ? buttons.length - 1 :
          event.key === 'ArrowDown' ? (index + 1) % buttons.length : (index <= 0 ? buttons.length - 1 : index - 1);
        buttons[next].focus({ preventScroll: true });
      });
      return panel;
    };

    const menu = buildPanel(items);
    container.append(menu);
    document.body.append(container);
    const rect = anchor.getBoundingClientRect();
    const width = menu.offsetWidth, height = menu.offsetHeight;
    menu.style.left = Math.max(8, Math.min(innerWidth - width - 8, rect.right - width + 20)) + 'px';
    menu.style.top = Math.max(8, Math.min(innerHeight - height - 8, rect.bottom + 4)) + 'px';
    container.addEventListener('pointerleave', scheduleClose);
    this.openMenuEl = container;
    this.menuAnchor = anchor;
    this.closeSubmenu = closeSubmenu;
    anchor.setAttribute('aria-expanded', 'true');
    enabledButtons(menu)[0]?.focus({ preventScroll: true });
  }

  _applyDrop(drag, target) {
    const separator = drag.key.indexOf(':');
    const kind = drag.key.slice(0, separator), id = drag.key.slice(separator + 1);
    if (kind === 'section') {
      this._moveSection(id, target.key, target.after);
      return;
    }
    if (kind === 'folder') {
      if (target.region === 'pinned') {
        this.store.setSectionCollapsed('pinned', false);
        this.store.movePin(drag.key, target.key, target.after);
      } else {
        this.store.setSectionCollapsed('datasets', false);
        this.store.removePin(drag.key);
      }
      this.renderSessions();
      return;
    }
    const session = this.store.sessions.find(item => item.session_id === id);
    if (!session || this.runningSessions.some(run=>run.status==='running' && run.sessionId===id)) return;
    if (target.region === 'pinned') {
      this.store.setSectionCollapsed('pinned', false);
      if (session.pinned) {
        this.store.movePin(drag.key, target.key, target.after);
        this.renderSessions();
      } else {
        this.callbacks.onUpdateSession?.(session, { pinned: true }, target);
      }
    } else if (target.region === 'folder') {
      if (session.group_id === target.id && !drag.fromPinned) return;
      this.callbacks.onUpdateSession?.(session, { group_id: target.id, ...(drag.fromPinned ? { pinned: false } : {}) });
    } else {
      this.callbacks.onTogglePin?.(session);
    }
  }

  _moveSection(key, targetKey, after) {
    const sections = [...this.groupsContainer.children];
    const section = sections.find(node => node.dataset.groupKey === key);
    const target = sections.find(node => node.dataset.groupKey === targetKey);
    if (!section || !target || !this.store.moveSection(key, targetKey, after)) return;
    const focused = section.contains(document.activeElement) ? document.activeElement : null;
    this.groupsContainer.insertBefore(section, after ? target.nextElementSibling : target);
    focused?.focus({ preventScroll: true });
  }

  _renderSessionRow(session, pinnedEntry = false) {
    const run = this.runningSessions.find(item=>item.sessionId===session.session_id);
    const isCurrent = session.session_id === this.activeSessionId;
    const row = el('div', 'sidebar-session-row' + (isCurrent ? ' is-selected' : ''));
    row.dataset.dragKey = 'session:' + session.session_id;
    if (pinnedEntry) row.dataset.pinItem = row.dataset.dragKey;
    const sourceLabel = this.sources.find((s) => s.id === session.source_id)?.name || session.source_name || '数据源不可用';

    const btn = el('button', 'session-link' + (isCurrent ? ' selected' : ''));
    btn.type = 'button';
    btn.disabled = this.busy;
    btn.title = `${session.title} · ${sourceLabel} · ${session.turn_count} 轮`;
    if (run) {
      btn.dataset.runState = run.status;
      if (run.status === 'running') btn.setAttribute('aria-busy','true');
      if (run.status === 'failed') btn.title += ' · 分析未完成';
    }
    if (isCurrent) btn.setAttribute('aria-current', 'true');
    btn.append(el('span', 'session-title', session.title));
    btn.addEventListener('click', () => this.callbacks.onSelectSession?.(session.session_id));
    row.append(btn);

    if (this.allowSessionMutations) {
      const pinLabel = session.pinned ? '取消置顶' : '置顶会话';
      const pin = this._rowAction('session-row-pin', 'pin', pinLabel, () => this.callbacks.onTogglePin?.(session));
      pin.setAttribute('aria-pressed', String(Boolean(session.pinned)));
      const more = this._rowAction('session-row-more', 'more', `会话操作：${session.title}`, trigger => {
        const choices = this.store.groups.filter(group => group.id !== session.group_id).map(group => ({
          folderExpanded: !this.store.getFolderCollapsed(group.id),
          label: group.name,
          action: () => this.callbacks.onUpdateSession?.(session, { group_id: group.id }),
        }));
        if (choices.length) choices.push({ separator: true });
        choices.push({ icon: 'plus', label: '新建数据集', action: () => this.callbacks.onCreateGroup?.(trigger, session) });
        const menuItems = [
          { icon: 'pin', label: pinLabel, shortcut: 'P', action: () => this.callbacks.onTogglePin?.(session) },
          { icon: 'edit', label: '重命名', shortcut: 'R', action: () => this.callbacks.onRenameSession?.(session, trigger) },
          { separator: true },
          { folderExpanded: false, label: '移至数据集', children: choices },
        ];
        if (session.group_id) menuItems.push({
          icon: 'close', label: '从数据集中移除', action: () => this.callbacks.onUpdateSession?.(session, { group_id: null }),
        });
        menuItems.push({
          icon: 'trash', label: '删除会话', danger: true, action: () => this.callbacks.onDeleteSession?.(session, trigger),
        });
        this._openContextMenu(trigger, menuItems);
      }, true);
      if (run?.status === 'running') { pin.disabled = true; more.disabled = true; }
      row.append(pin, more);
    }
    return row;
  }

  syncCollapseState(effective, drawerOpen = false) {
    const expanded = effective === 'drawer' ? drawerOpen : effective !== 'collapsed';
    if (!expanded) {
      this._closeMenu();
      this._hideTooltip();
      this.drag.cancel();
    }
    this.collapseBtn?.setAttribute('aria-expanded', String(expanded));
    if (this.collapseIcon) setSidebarToggleIcon(this.collapseIcon, expanded);
  }

  _renderFolder(group, pinnedEntry = false) {
    const folder = el('div', 'sidebar-folder');
    folder.dataset.groupId = group.id;
    folder.dataset.collapsed = String(group.collapsed);

    const row = el('div', 'sidebar-folder-row');
    row.dataset.dragKey = 'folder:' + group.id;
    if (pinnedEntry) folder.dataset.pinItem = row.dataset.dragKey;
    const toggle = el('button', 'sidebar-folder-toggle');
    toggle.type = 'button';
    toggle.title = group.name;
    const icon = createFolderIcon(!group.collapsed);
    toggle.append(icon, el('span', 'sidebar-folder-name', group.name));

    row.append(toggle);
    if (this.allowSessionMutations) {
      const actions = el('div', 'sidebar-folder-actions');
      const more = this._rowAction('folder-row-more', 'more', `数据集分组操作：${group.name}`, trigger => {
        this._openContextMenu(trigger, [
          {
            icon: 'pin',
            label: pinnedEntry ? '取消置顶数据集' : '置顶数据集',
            action: () => this._applyDrop({ key: row.dataset.dragKey }, { region: pinnedEntry ? 'datasets' : 'pinned' }),
          },
          {
            icon: 'edit',
            label: '重命名数据集',
            action: () => this.callbacks.onRenameGroup?.(group, trigger),
          },
          { separator: true },
          {
            icon: 'trash',
            label: '删除数据集分组',
            disabled: this.runningSessions.some(run=>run.status==='running' && run.groupId===group.id),
            danger: true,
            action: () => this.callbacks.onDeleteGroup?.(group, trigger),
          },
        ]);
      }, true);
      const create = this._rowAction('folder-row-new', 'compose', `在「${group.name}」中新建会话`,
        () => this.callbacks.onNewSessionInGroup?.(group));
      create.disabled = this.busy;
      actions.append(more, create);
      row.append(actions);
    }
    row.addEventListener('click', event => {
      if (!event.target.closest('button')) {
        toggle.focus({ preventScroll: true });
        toggle.click();
      }
    });

    const list = el('div', 'sidebar-folder-sessions sidebar-fold');
    list.id = 'sidebar-folder-list-' + group.id;
    const content = el('div', 'sidebar-fold-content');
    if (group.sessions.length) {
      for (const session of group.sessions) content.append(this._renderSessionRow(session));
    } else {
      content.append(el('p', 'sidebar-empty-hint', '暂无归类会话'));
    }
    list.append(content);
    this._bindFold(folder, toggle, list, group.collapsed, () => {
      const collapsed = this.store.setFolderCollapsed(group.id, !list.inert);
      setFolderIcon(icon, !collapsed);
      return collapsed;
    });
    folder.append(row, list);
    return folder;
  }

  _bindFold(section, toggle, body, collapsed, onToggle) {
    toggle.setAttribute('aria-controls', body.id);
    const update = (next) => {
      section.dataset.collapsed = String(next);
      toggle.setAttribute('aria-expanded', String(!next));
      body.inert = next;
    };
    update(collapsed);
    toggle.addEventListener('click', () => {
      if (!toggle.disabled) update(onToggle());
    });
  }

  _renderSection(key, title, contentBuilder, extraAction = null) {
    const forceExpanded = !this.store.listReady && Boolean(this.store.loadError);
    const collapsed = forceExpanded ? false : this.store.collapsed[key];
    const section = el('section', 'sidebar-group');
    section.dataset.groupKey = key;
    section.dataset.dragKey = 'section:' + key;

    const header = el('div', 'sidebar-group-header');
    const toggle = el('button', 'sidebar-group-toggle');
    toggle.type = 'button';
    toggle.disabled = forceExpanded;
    toggle.setAttribute('aria-keyshortcuts', 'Alt+ArrowUp Alt+ArrowDown');
    toggle.append(el('span', '', title), createIcon('chevron-down', 'ui-icon sidebar-group-chevron'));
    toggle.addEventListener('keydown', event => {
      if (toggle.disabled || !event.altKey || event.ctrlKey || event.metaKey || event.shiftKey ||
          !['ArrowUp', 'ArrowDown'].includes(event.key)) return;
      const down = event.key === 'ArrowDown';
      const index = this.store.sectionOrder.indexOf(key);
      const neighbor = this.store.sectionOrder[index + (down ? 1 : -1)];
      if (!neighbor) return;
      event.preventDefault();
      this._moveSection(key, neighbor, down);
      toggle.scrollIntoView({ block: 'nearest' });
    });
    header.append(toggle);
    if (extraAction) {
      extraAction.classList.add('sidebar-group-action');
      header.append(extraAction);
    }

    const body = el('div', 'sidebar-group-body sidebar-fold');
    body.id = 'sidebar-group-list-' + key;
    const content = el('div', 'sidebar-fold-content');
    contentBuilder(content);
    body.append(content);
    this._bindFold(section, toggle, body, collapsed, () => this.store.toggleSection(key));

    section.append(header, body);
    return section;
  }

  // SPA-only route synchronization: never rebuild the header, search input or nav nodes.
  setActivePage(page, { activeSessionId = null, allowSessionMutations = page === 'workspace' } = {}) {
    if (this._destroyed) return;
    if (!['workspace', 'sources', 'evaluation', 'settings'].includes(page)) throw new Error('Unknown sidebar page');
    const nextSession = page === 'workspace' ? activeSessionId : null;
    const needsRender = this.activeSessionId !== nextSession || this.allowSessionMutations !== Boolean(allowSessionMutations);
    this.activePage = page;
    this.activeSessionId = nextSession;
    this.allowSessionMutations = Boolean(allowSessionMutations);
    this._closeMenu();
    const brand = this.root.querySelector('#analysis-link');
    if (brand) brand.href = page === 'workspace' ? '#analysis' : '/#analysis';
    for (const [name, selector] of [['workspace', '#analysis-link'], ['sources', 'a[href="/sources"]'],
      ['evaluation', '#evaluation-link'], ['settings', '#open-model-settings']]) {
      const link = this.root.querySelector(selector);
      if (name === page) link?.setAttribute('aria-current', 'page');
      else link?.removeAttribute('aria-current');
    }
    this._syncNewSessionCurrent();
    if (needsRender) {
      const scroll = this.groupsContainer.scrollTop;
      this.renderSessions();
      this.groupsContainer.scrollTop = scroll;
    }
  }

  _syncNewSessionCurrent() {
    if (this.activePage === 'workspace' && this.activeSessionId === null) {
      this.newBtn.setAttribute('aria-current', 'page');
    } else {
      this.newBtn.removeAttribute('aria-current');
    }
  }

  setState({ busy, mutationBusy = busy, activeSessionId, sources, runningSessions }) {
    if (this._destroyed) return;
    if (busy !== undefined) this.busy = Boolean(busy);
    if (mutationBusy !== undefined) this.mutationBusy = Boolean(mutationBusy);
    if (runningSessions !== undefined) this.runningSessions = runningSessions;
    if (activeSessionId !== undefined) this.activeSessionId = activeSessionId;
    if (sources !== undefined) this.sources = sources;
    this.newBtn.disabled = this.busy;
    this._syncNewSessionCurrent();
    this.renderSessions();
  }

  renderSessions() {
    if (this._destroyed) return;
    this._closeMenu();
    this._hideTooltip();
    this.drag.cancel();
    const scroll = this.groupsContainer.scrollTop;
    const focusedToggle = document.activeElement?.closest?.('.sidebar-group-toggle');
    const focusedSection = this.groupsContainer.contains(focusedToggle ?? null)
      ? focusedToggle.closest('.sidebar-group').dataset.groupKey : null;
    this._syncSearchVisibility();
    const view = this.store.buildView(this.sources);
    const sections = {};

    // 1. 数据集（用户自定义会话归类容器）
    let createGroupBtn = null;
    if (this.allowSessionMutations) {
      createGroupBtn = el('button', 'icon-btn');
      createGroupBtn.id = 'create-group-btn';
      createGroupBtn.type = 'button';
      createGroupBtn.disabled = this.mutationBusy;
      createGroupBtn.title = '新建数据集分组';
      createGroupBtn.setAttribute('aria-label', '新建数据集分组');
      createGroupBtn.append(createIcon('plus'));
      createGroupBtn.addEventListener('click', (event) => {
        event.stopPropagation();
        this.callbacks.onCreateGroup?.(createGroupBtn);
      });
    }

    sections.datasets =
      this._renderSection('datasets', '数据集', (body) => {
        if (!this.store.listReady) {
          body.append(el('p', 'sidebar-empty-hint', this.store.loadError ? '数据集加载失败' : '正在加载…'));
          return;
        }
        if (!view.datasets.length) {
          body.append(
            el(
              'p',
              'sidebar-empty-hint',
              view.hasFilter ? '无匹配数据集分组' : (this.allowSessionMutations ? '暂无数据集分组，点 ＋ 新建' : '暂无数据集分组')
            )
          );
          return;
        }
        for (const grp of view.datasets) {
          body.append(this._renderFolder(grp));
        }
      }, createGroupBtn);

    // 2. 置顶
    sections.pinned =
      this._renderSection('pinned', '置顶', (body) => {
        if (!this.store.listReady) {
          body.append(el('p', 'sidebar-empty-hint', this.store.loadError ? '置顶会话加载失败' : '正在加载…'));
          return;
        }
        if (!view.pinned.length) {
          body.append(el('p', 'sidebar-empty-hint', view.hasFilter ? '无匹配置顶会话' : '暂无置顶会话'));
          return;
        }
        for (const { folder, session } of view.pinned) {
          body.append(folder ? this._renderFolder(folder, true) : this._renderSessionRow(session, true));
        }
      });

    // 3. 会话列表
    const newSessionBtn = el('button', 'icon-btn');
    newSessionBtn.id = 'sidebar-recent-new-session';
    newSessionBtn.type = 'button';
    newSessionBtn.disabled = this.busy;
    newSessionBtn.title = '新建会话';
    newSessionBtn.setAttribute('aria-label', '新建会话（会话列表）');
    newSessionBtn.append(createIcon('compose'));
    newSessionBtn.addEventListener('click', () => this.callbacks.onNewSession?.());
    sections.recent =
      this._renderSection('recent', '会话列表', (body) => {
        const transient = this.runningSessions.filter(run=>!run.sessionId || !this.store.sessions.some(session=>session.session_id===run.sessionId));
        for (const run of transient) {
          const current = run.key === this.activeSessionId || (run.sessionId && run.sessionId===this.activeSessionId);
          const row = el('div','sidebar-session-row' + (current ? ' is-selected' : ''));
          const btn = el('button','session-link' + (current ? ' selected' : ''));
          btn.type = 'button'; btn.disabled = this.busy;
          btn.dataset.runState = run.status;
          btn.dataset.pendingSession = run.key;
          btn.title = run.title + (run.status==='failed' ? ' · 分析未完成' : run.status==='running' ? ' · 正在分析' : '');
          if (run.status==='running') btn.setAttribute('aria-busy','true');
          if (current) btn.setAttribute('aria-current','true');
          btn.append(el('span','session-title',run.title));
          btn.addEventListener('click',()=>this.callbacks.onSelectSession?.(run.key));
          row.append(btn); body.append(row);
        }
        if (!this.store.listReady) {
          if (!this.store.loadError) {
            body.append(el('p', 'sidebar-empty-hint', '正在加载…'));
            return;
          }
          body.append(el('p', 'sidebar-empty-hint', '会话加载失败。'));
          const retry = el('button', 'btn-secondary');
          retry.id = 'retry-sessions';
          retry.type = 'button';
          retry.disabled = this.busy;
          retry.textContent = '重新加载会话';
          retry.addEventListener('click', () => this.callbacks.onRetry?.());
          body.append(retry);
          return;
        }
        if (!view.recent.length) {
          if (transient.length) return;
          body.append(el('p', 'sidebar-empty-hint', view.hasFilter ? '没有匹配的会话。' : '暂无未置顶会话'));
          return;
        }
        for (const session of view.recent) {
          body.append(this._renderSessionRow(session));
        }
      }, newSessionBtn);
    this.groupsContainer.replaceChildren(...this.store.sectionOrder.map(key => sections[key]));
    this.groupsContainer.scrollTop = scroll;
    if (focusedSection) sections[focusedSection].querySelector('.sidebar-group-toggle').focus({ preventScroll: true });
  }
}
