import { createIcon, createBrandMark } from '@components/icons';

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
    this.activeSessionId = null;
    this.sources = [];
    this.searchVisible = false;
    this.openMenuEl = null;
    this._destroyed = false;
    this._onDocPointerDown = null;
    this._onDocKeyDown = null;

    this._buildShell();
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

    this.collapseBtn = el('button', 'icon-btn');
    this.collapseBtn.id = 'sidebar-collapse-btn';
    this.collapseBtn.type = 'button';
    this.collapseBtn.title = '折叠或展开侧栏';
    this.collapseBtn.setAttribute('aria-label', '折叠侧栏');
    this.collapseBtn.append(createIcon('sidebar-toggle'));
    this.collapseBtn.addEventListener('click', () => this.callbacks.onToggleCollapse?.());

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
    sourcesLink.append(createIcon('source'), el('span', 'sidebar-nav-label', '数据源'));
    this._bindNavLink(sourcesLink);

    const evalLink = el('a', 'sidebar-nav-link');
    evalLink.id = 'evaluation-link';
    evalLink.href = '/evaluation';
    evalLink.title = '模型评估';
    evalLink.setAttribute('aria-label', '模型评估');
    if (this.activePage === 'evaluation') evalLink.setAttribute('aria-current', 'page');
    evalLink.append(createIcon('evaluation'), el('span', 'sidebar-nav-label', '模型评估'));
    this._bindNavLink(evalLink);

    nav.append(this.newBtn, sourcesLink, evalLink);
    primary.append(nav);

    // Inline Search Box
    this.searchBox = el('div', 'sidebar-search-box');
    this.searchBox.hidden = true;
    const searchWrap = el('div', 'sidebar-search-input-wrap');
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
    this.settingsLink.title = '系统设置';
    this.settingsLink.setAttribute('aria-label', '系统设置');
    if (this.activePage === 'settings') this.settingsLink.setAttribute('aria-current', 'page');
    this.navStatusDot = el('span', 'model-dot unconfigured');
    this.navStatusDot.id = 'settings-nav-status';
    this.navStatusDot.setAttribute('aria-hidden', 'true');
    this.settingsLink.append(
      createIcon('settings'),
      el('span', 'sidebar-nav-label', '系统设置'),
      this.navStatusDot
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
        this._closeMenu(true);
      }
    };
    document.addEventListener('pointerdown', this._onDocPointerDown);
    document.addEventListener('keydown', this._onDocKeyDown);
    this._onViewportChange=()=>this._closeMenu();
    this._onDocScroll=event=>{if(this.openMenuEl&&!this.openMenuEl.contains(event.target))this._closeMenu();};
    window.addEventListener('resize',this._onViewportChange);
    document.addEventListener('scroll',this._onDocScroll,true);
  }

  destroy() {
    if (this._destroyed) return;
    this._destroyed = true;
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
      this.openMenuEl.remove();
      this.openMenuEl = null;
      const anchor=this.menuAnchor;
      this.menuAnchor=null;
      anchor?.setAttribute('aria-expanded','false');
      if(restoreFocus&&anchor?.isConnected)anchor.focus({preventScroll:true});
    }
  }

  _openContextMenu(anchorBtn, items) {
    this._closeMenu();
    const menu = el('div', 'floating-menu');
    menu.setAttribute('role', 'menu');

    for (const item of items) {
      if (item.separator) {
        menu.append(el('div', 'floating-menu-sep'));
        continue;
      }
      const btn = el('button', 'floating-menu-item' + (item.danger ? ' is-danger' : ''));
      btn.type = 'button';
      btn.setAttribute('role', 'menuitem');
      btn.disabled = Boolean(item.disabled || this.busy);
      if (item.icon) btn.append(createIcon(item.icon));
      btn.append(el('span', '', item.label));
      btn.addEventListener('click', () => {
        this._closeMenu();
        item.action?.();
      });
      menu.append(btn);
    }

    document.body.append(menu);
    const rect = anchorBtn.getBoundingClientRect();
    menu.style.maxHeight=Math.max(0,window.innerHeight-16)+'px';
    menu.style.maxWidth=Math.max(0,window.innerWidth-16)+'px';
    const menuRect = menu.getBoundingClientRect();
    const left = Math.max(8,Math.min(window.innerWidth - menuRect.width - 8, rect.right - menuRect.width + 20));
    const top = Math.max(8,Math.min(window.innerHeight - menuRect.height - 8, rect.bottom + 4));
    menu.style.left = `${left}px`;
    menu.style.top = `${top}px`;
    this.openMenuEl = menu;
    this.menuAnchor=anchorBtn;
    anchorBtn.setAttribute('aria-expanded','true');
    const buttons=Array.from(menu.querySelectorAll('button:not(:disabled)'));
    menu.addEventListener('keydown',event=>{
      if(!['ArrowDown','ArrowUp','Home','End'].includes(event.key)||!buttons.length)return;
      event.preventDefault();
      const index=buttons.indexOf(document.activeElement);
      const next=event.key==='Home'?0:event.key==='End'?buttons.length-1:event.key==='ArrowDown'?(index+1)%buttons.length:(index<=0?buttons.length-1:index-1);
      buttons[next].focus();
    });
    buttons[0]?.focus({preventScroll:true});
  }

  _renderSessionRow(session) {
    const isCurrent = session.session_id === this.activeSessionId;
    const row = el('div', 'sidebar-session-row' + (isCurrent ? ' is-selected' : ''));
    const sourceLabel = this.sources.find((s) => s.id === session.source_id)?.name || session.source_name || '数据源不可用';

    const btn = el('button', 'session-link' + (isCurrent ? ' selected' : ''));
    btn.type = 'button';
    btn.disabled = this.busy;
    btn.title = `${session.title} · ${sourceLabel} · ${session.turn_count} 轮`;
    if (isCurrent) btn.setAttribute('aria-current', 'true');
    btn.append(createIcon('chat'), el('span', 'session-title', session.title));
    btn.addEventListener('click', () => this.callbacks.onSelectSession?.(session.session_id));

    if (this.allowSessionMutations) {
      const moreBtn = el('button', 'session-row-more');
      moreBtn.type = 'button';
      moreBtn.disabled = this.busy;
      moreBtn.title = '会话操作';
      moreBtn.setAttribute('aria-label', `会话操作：${session.title}`);
      moreBtn.append(createIcon('more'));
      moreBtn.addEventListener('click', (event) => {
        event.stopPropagation();
        const menuItems = [
          {
            icon: 'pin',
            label: session.pinned ? '取消置顶' : '置顶会话',
            action: () => this.callbacks.onTogglePin?.(session),
          },
          {
            icon: 'folder',
            label: session.group_id ? '移动到其他数据集…' : '归类到数据集…',
            action: () => this.callbacks.onAssignGroup?.(session, moreBtn),
          },
        ];
        if (session.group_id) {
          menuItems.push({
            icon: 'close',
            label: '移出当前数据集',
            action: () => this.callbacks.onRemoveFromGroup?.(session),
          });
        }
        menuItems.push(
          { separator: true },
          {
            icon: 'trash',
            label: '删除会话',
            danger: true,
            action: () => this.callbacks.onDeleteSession?.(session, moreBtn),
          }
        );
        this._openContextMenu(moreBtn, menuItems);
      });
      row.append(btn, moreBtn);
    } else {
      row.append(btn);
    }
    return row;
  }

  syncCollapseState(effective, drawerOpen = false) {
    const expanded = effective === 'drawer' ? drawerOpen : effective !== 'collapsed';
    this.collapseBtn?.setAttribute('aria-expanded', String(expanded));
    this.collapseBtn?.setAttribute('aria-label', expanded ? '折叠侧栏' : '展开侧栏');
  }

  _renderFolder(group) {
    const folder = el('div', 'sidebar-folder');
    folder.dataset.groupId = group.id;
    folder.dataset.collapsed = String(group.collapsed);

    const row = el('div', 'sidebar-folder-row');
    const toggle = el('button', 'sidebar-folder-toggle');
    toggle.type = 'button';
    toggle.setAttribute('aria-expanded', String(!group.collapsed));
    toggle.title = group.name;
    toggle.append(
      createIcon('chevron-down', 'ui-icon sidebar-folder-chevron'),
      createIcon('folder'),
      el('span', 'sidebar-folder-name', group.name),
      el('span', 'sidebar-folder-count', String(group.sessions.length))
    );
    toggle.addEventListener('click', () => {
      const next = folder.dataset.collapsed !== 'true';
      folder.dataset.collapsed = String(next);
      toggle.setAttribute('aria-expanded', String(!next));
      if (!next) folder.classList.add('is-user-expanded');
      else folder.classList.remove('is-user-expanded');
      this.store.setFolderCollapsed(group.id, next);
    });

    if (this.allowSessionMutations) {
      const moreBtn = el('button', 'folder-row-more');
      moreBtn.type = 'button';
      moreBtn.disabled = this.busy;
      moreBtn.title = '分组操作';
      moreBtn.setAttribute('aria-label', `数据集分组操作：${group.name}`);
      moreBtn.append(createIcon('more'));
      moreBtn.addEventListener('click', (event) => {
        event.stopPropagation();
        this._openContextMenu(moreBtn, [
          {
            icon: 'edit',
            label: '重命名数据集',
            action: () => this.callbacks.onRenameGroup?.(group, moreBtn),
          },
          { separator: true },
          {
            icon: 'trash',
            label: '删除数据集分组',
            danger: true,
            action: () => this.callbacks.onDeleteGroup?.(group, moreBtn),
          },
        ]);
      });
      row.append(toggle, moreBtn);
    } else {
      row.append(toggle);
    }
    folder.append(row);

    const list = el('div', 'sidebar-folder-sessions');
    if (group.sessions.length) {
      for (const s of group.sessions) {
        list.append(this._renderSessionRow(s));
      }
    } else {
      list.append(el('p', 'sidebar-empty-hint', '暂无归类会话'));
    }
    folder.append(list);
    return folder;
  }

  _renderSection(key, title, contentBuilder, extraAction = null) {
    const forceExpanded = !this.store.listReady && Boolean(this.store.loadError);
    const collapsed = forceExpanded ? false : this.store.collapsed[key];
    const section = el('section', 'sidebar-group');
    section.dataset.groupKey = key;
    section.dataset.collapsed = String(collapsed);

    const header = el('div', 'sidebar-group-header');
    const toggle = el('button', 'sidebar-group-toggle');
    toggle.type = 'button';
    toggle.disabled = forceExpanded;
    toggle.setAttribute('aria-expanded', String(!collapsed));
    toggle.append(el('span', '', title), createIcon('chevron-down', 'ui-icon sidebar-group-chevron'));
    toggle.addEventListener('click', () => {
      if (!this.store.listReady && this.store.loadError) return;
      const next = this.store.toggleSection(key);
      section.dataset.collapsed = String(next);
      toggle.setAttribute('aria-expanded', String(!next));
      section.classList.toggle('is-user-expanded', !next);
    });
    header.append(toggle);
    if (extraAction) header.append(extraAction);

    const body = el('div', 'sidebar-group-body');
    contentBuilder(body);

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

  setState({ busy, activeSessionId, sources }) {
    if (this._destroyed) return;
    if (busy !== undefined) this.busy = Boolean(busy);
    if (activeSessionId !== undefined) this.activeSessionId = activeSessionId;
    if (sources !== undefined) this.sources = sources;
    this.newBtn.disabled = this.busy;
    this._syncNewSessionCurrent();
    this.renderSessions();
  }

  renderSessions() {
    if (this._destroyed) return;
    this._closeMenu();
    this._syncSearchVisibility();
    const view = this.store.buildView(this.sources);
    this.groupsContainer.replaceChildren();

    // 1. 数据集（用户自定义会话归类容器）
    let createGroupBtn = null;
    if (this.allowSessionMutations) {
      createGroupBtn = el('button', 'icon-btn');
      createGroupBtn.id = 'create-group-btn';
      createGroupBtn.type = 'button';
      createGroupBtn.style.width = '24px';
      createGroupBtn.style.height = '24px';
      createGroupBtn.disabled = this.busy;
      createGroupBtn.title = '新建数据集分组';
      createGroupBtn.setAttribute('aria-label', '新建数据集分组');
      createGroupBtn.append(createIcon('plus'));
      createGroupBtn.addEventListener('click', (event) => {
        event.stopPropagation();
        this.callbacks.onCreateGroup?.(createGroupBtn);
      });
    }

    this.groupsContainer.append(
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
      }, createGroupBtn)
    );

    // 2. 置顶
    this.groupsContainer.append(
      this._renderSection('pinned', '置顶', (body) => {
        if (!this.store.listReady) {
          body.append(el('p', 'sidebar-empty-hint', this.store.loadError ? '置顶会话加载失败' : '正在加载…'));
          return;
        }
        if (!view.pinned.length) {
          body.append(el('p', 'sidebar-empty-hint', view.hasFilter ? '无匹配置顶会话' : '暂无置顶会话'));
          return;
        }
        for (const session of view.pinned) {
          body.append(this._renderSessionRow(session));
        }
      })
    );

    // 3. 会话列表
    this.groupsContainer.append(
      this._renderSection('recent', '会话列表', (body) => {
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
          body.append(el('p', 'sidebar-empty-hint', view.hasFilter ? '没有匹配的会话。' : '暂无未置顶会话'));
          return;
        }
        for (const session of view.recent) {
          body.append(this._renderSessionRow(session));
        }
      })
    );
  }
}
