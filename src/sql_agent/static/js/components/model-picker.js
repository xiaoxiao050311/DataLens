function el(tag, className, text) {
  const node = document.createElement(tag);
  if (className) node.className = className;
  if (text !== undefined) node.textContent = text;
  return node;
}

export class ModelPicker {
  constructor({ trigger, menu, list, nameEl, navStatusEl, store, isChatBusy, onFocusComposer, onError }) {
    this.trigger = trigger;
    this.menu = menu;
    this.list = list;
    this.nameEl = nameEl;
    this.navStatusEl = navStatusEl;
    this.store = store;
    this.isChatBusy = isChatBusy;
    this.onFocusComposer = onFocusComposer;
    this.onError = onError;

    this._bindEvents();
    this.store.subscribe((snapshot) => this.render(snapshot));
  }

  _bindEvents() {
    this.trigger.addEventListener('click', () => this.setOpen(this.menu.hidden));
    document.addEventListener('pointerdown', (event) => {
      if (!this.menu.hidden && !event.target.closest('.model-picker')) {
        this.setOpen(false);
      }
    });
    document.addEventListener('keydown', (event) => {
      if (event.key === 'Escape' && !this.menu.hidden) {
        this.setOpen(false);
        this.trigger.focus();
      }
    });
  }

  setOpen(open) {
    this.menu.hidden = !open;
    this.trigger.setAttribute('aria-expanded', String(open));
    if (open) {
      const snap = this.store.snapshot();
      this.render(snap);
      if (snap.loadError) this.store.load();
    }
  }

  syncDisabled() {
    const locked = Boolean(this.isChatBusy() || this.store.isBusy());
    this.trigger.disabled = locked;
    this.menu.querySelectorAll('.model-menu-item').forEach((btn) => {
      btn.disabled = locked;
    });
  }

  render(snapshot = this.store.snapshot()) {
    const { catalog, loading, loadError, configured, activeProvider, activeModel } = snapshot;

    this.nameEl.textContent = configured ? activeModel.model : '选择模型';
    this.trigger.title = configured ? `${activeProvider.name} · ${activeModel.model}` : '配置或选择模型';

    const triggerDot = this.trigger.querySelector('.model-dot');
    if (triggerDot) {
      triggerDot.className = 'model-dot ' + (configured ? 'configured' : 'unconfigured');
    }
    if (this.navStatusEl) {
      this.navStatusEl.className = 'model-dot ' + (configured ? 'configured' : 'unconfigured');
    }

    this.list.replaceChildren();
    if (loading || loadError || !catalog.providers.length) {
      this.list.append(el(
        'p',
        'model-menu-empty' + (loadError ? ' model-menu-error' : ''),
        loading ? '正在加载模型…' : loadError || '尚未添加模型，请先配置供应商。'
      ));
    }

    for (const provider of catalog.providers) {
      const group = el('section', 'model-menu-group');
      const heading = el('h3', 'model-group-name', provider.name);
      heading.title = provider.name;
      group.append(heading);

      for (const model of provider.models) {
        const selected = activeModel?.provider_id === provider.id && activeModel?.model === model;
        const button = el('button', 'model-menu-item' + (selected ? ' selected' : ''));
        button.type = 'button';
        button.title = `${provider.name} · ${model}`;
        button.setAttribute('aria-label', `${provider.name}：${model}`);
        button.setAttribute('aria-pressed', String(selected));
        button.append(el('span', 'model-menu-label', model));
        if (selected) button.append(el('span', 'model-check', '✓'));
        button.addEventListener('click', async () => {
          if (this.trigger.disabled) return;
          try {
            await this.store.activate(provider.id, model);
            this.setOpen(false);
            this.onFocusComposer?.();
          } catch (error) {
            this.onError?.('切换模型失败：' + error.message);
          }
        });
        group.append(button);
      }
      this.list.append(group);
    }

    this.syncDisabled();
  }
}
