function el(tag, className, text) {
  const node = document.createElement(tag);
  if (className) node.className = className;
  if (text !== undefined) node.textContent = text;
  return node;
}

export function bindComposerPicker(trigger, menu, onOpen) {
  const setOpen = (open) => {
    menu.hidden = !open;
    trigger.setAttribute('aria-expanded', String(open));
    if (!open) delete trigger.dataset.menuPlacement;
    if (open) {
      onOpen?.();
      const viewport=window.visualViewport;
      const left=(viewport?.offsetLeft||0)+8, right=(viewport?.offsetLeft||0)+(viewport?.width||window.innerWidth)-8;
      const top=(viewport?.offsetTop||0)+8;
      const rect=trigger.getBoundingClientRect(),parent=menu.offsetParent.getBoundingClientRect();
      const bottom=(viewport?.offsetTop||0)+(viewport?.height||window.innerHeight)-8;
      const above=rect.top-top-8, below=bottom-rect.bottom-8;
      const upward=above>=64 || above>=below;
      const available=Math.max(0,upward?above:below);
      const overlay=available<48;
      const placement=overlay?'overlay':upward?'above':'below';
      trigger.dataset.menuPlacement=placement;
      menu.dataset.placement=placement;
      menu.style.maxWidth=Math.max(0,right-left)+'px';
      menu.style.maxHeight=Math.max(0,Math.min(320,overlay?bottom-top:available))+'px';
      menu.style.right='auto';
      const width=menu.offsetWidth;
      const preferred=trigger.closest('.source-picker')?rect.left:rect.right-width;
      menu.style.left=(Math.max(left,Math.min(preferred,right-width))-parent.left)+'px';
      menu.style.bottom=overlay||!upward?'auto':'';
      menu.style.top=overlay?(top-parent.top)+'px':upward?'':(rect.bottom+8-parent.top)+'px';
    }
  };
  const dismissOutside = (event) => {
    if (!menu.hidden && !trigger.parentElement.contains(event.target)) setOpen(false);
  };
  trigger.addEventListener('click', () => setOpen(menu.hidden));
  document.addEventListener('pointerdown', dismissOutside);
  document.addEventListener('focusin', dismissOutside);
  const dismissOnResize=()=>{if(!menu.hidden)setOpen(false);};
  window.addEventListener('resize',dismissOnResize);
  window.visualViewport?.addEventListener('resize',dismissOnResize);
  document.addEventListener('keydown', (event) => {
    if (event.key === 'Escape' && !menu.hidden && !event.defaultPrevented) {
      event.preventDefault();
      setOpen(false);
      trigger.focus();
    }
  });
  return setOpen;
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

    this.setOpen = bindComposerPicker(trigger, menu, () => {
      const snapshot = this.store.snapshot();
      this.render(snapshot);
      if (snapshot.loadError) this.store.load();
    });
    this.store.subscribe((snapshot) => this.render(snapshot));
  }

  syncDisabled() {
    const locked = Boolean(this.isChatBusy() || this.store.isBusy());
    this.trigger.disabled = locked;
    if(locked && !this.menu.hidden && this.isChatBusy()) this.setOpen(false);
    this.menu.querySelectorAll('.composer-picker-item').forEach((btn) => {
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
        const button = el('button', 'composer-picker-item' + (selected ? ' selected' : ''));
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
