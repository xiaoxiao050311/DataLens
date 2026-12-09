(() => {
  function safeDecode(raw) {
    try { return decodeURIComponent(raw); }
    catch (_) { return raw; }
  }

  function bindScrollSpy(nav, root) {
    if (!nav || !root) return;
    const entries = [...nav.querySelectorAll('a[href^="#"]')].map(link => {
      const id = safeDecode(link.getAttribute('href').slice(1));
      return {link, target: document.getElementById(id)};
    }).filter(entry => entry.target);
    if (!entries.length) return;

    let pinnedEntry = null;
    let pinnedUntil = 0;
    let pinTimer = null;

    function visibleEntries() {
      return entries.filter(entry => !entry.target.hidden && entry.target.getBoundingClientRect().height > 0);
    }

    function setActive(active) {
      for (const entry of entries) {
        if (entry === active) entry.link.setAttribute('aria-current', 'location');
        else entry.link.removeAttribute('aria-current');
      }
    }

    function clearPin() {
      pinnedEntry = null;
      pinnedUntil = 0;
      if (pinTimer) {
        clearTimeout(pinTimer);
        pinTimer = null;
      }
    }

    function pin(entry) {
      clearPin();
      pinnedEntry = entry;
      pinnedUntil = Date.now() + 450;
      setActive(entry);
      pinTimer = setTimeout(() => {
        clearPin();
        requestAnimationFrame(update);
      }, 460);
    }

    function update() {
      if (nav.hidden || root.hidden) return;
      const visible = visibleEntries();
      if (!visible.length) return;
      if (pinnedEntry && Date.now() < pinnedUntil && visible.includes(pinnedEntry)) {
        setActive(pinnedEntry);
        return;
      }
      clearPin();

      const viewportRoot = getComputedStyle(root).overflowY === 'visible';
      const scrollTop = viewportRoot ? (window.scrollY || document.documentElement.scrollTop) : root.scrollTop;
      const clientHeight = viewportRoot ? window.innerHeight : root.clientHeight;
      const scrollHeight = viewportRoot ? document.documentElement.scrollHeight : root.scrollHeight;
      const maxScroll = Math.max(0, scrollHeight - clientHeight);

      if (maxScroll <= 2) {
        setActive(visible[0]);
        return;
      }
      if (scrollTop >= maxScroll - 2) {
        setActive(visible[visible.length - 1]);
        return;
      }

      const bounds = viewportRoot
        ? {top: 0, bottom: window.innerHeight, height: window.innerHeight}
        : root.getBoundingClientRect();
      const marker = bounds.top + Math.min(120, Math.max(56, bounds.height * 0.22));
      let active = visible[0];
      for (const entry of visible) {
        const rect = entry.target.getBoundingClientRect();
        if (rect.top <= marker && rect.bottom > bounds.top) active = entry;
      }
      setActive(active);
    }

    for (const entry of entries) {
      entry.link.addEventListener('click', () => pin(entry));
    }
    root.addEventListener('scroll', update, {passive: true});
    root.addEventListener('settings:scrollreset', () => {
      clearPin();
      requestAnimationFrame(update);
    });
    window.addEventListener('scroll', update, {passive: true});
    window.addEventListener('resize', update, {passive: true});
    if (typeof ResizeObserver === 'function') {
      const observer = new ResizeObserver(() => requestAnimationFrame(update));
      observer.observe(root);
      if (root.firstElementChild) observer.observe(root.firstElementChild);
    }
    function applyHash(pinTarget) {
      const id = safeDecode(window.location.hash.slice(1));
      const requested = entries.find(entry => entry.target.id === id);
      if (requested && !nav.hidden && !root.hidden && visibleEntries().includes(requested)) {
        if (pinTarget) pin(requested);
        else setActive(requested);
        return true;
      }
      return false;
    }
    window.addEventListener('hashchange', () => {
      if (!applyHash(true)) requestAnimationFrame(update);
    });
    if (!applyHash(true)) requestAnimationFrame(update);
  }

  let statusSyncSeq = 0;

  async function syncShellModelStatus() {
    const statusDot = document.getElementById('settings-nav-status');
    if (!statusDot || !statusDot.hasAttribute('data-shell-model-status')) return;
    if (typeof window.refreshModelControls === 'function') return;
    const seq = ++statusSyncSeq;
    try {
      const response = await fetch('/api/model-catalog', {cache: 'no-store'});
      if (seq !== statusSyncSeq) return;
      if (!response.ok) {
        statusDot.className = 'model-dot';
        return;
      }
      const data = await response.json();
      if (seq !== statusSyncSeq) return;
      const providers = Array.isArray(data?.providers) ? data.providers : [];
      const active = data?.active;
      const configured = Boolean(
        active && providers.some(
          provider => provider && provider.id === active.provider_id &&
            (!Array.isArray(provider.models) || provider.models.includes(active.model))
        )
      );
      statusDot.className = 'model-dot ' + (configured ? 'configured' : 'unconfigured');
    } catch (_) {
      if (seq !== statusSyncSeq) return;
      statusDot.className = 'model-dot';
    }
  }

  let activeConfirmPromise = null;

  function ensureConfirmDialog() {
    let dialog = document.getElementById('app-confirm-dialog');
    if (dialog) return dialog;
    dialog = document.createElement('dialog');
    dialog.id = 'app-confirm-dialog';
    dialog.className = 'app-confirm-dialog';
    dialog.setAttribute('aria-labelledby', 'app-confirm-title');
    dialog.setAttribute('aria-describedby', 'app-confirm-message');

    const card = document.createElement('div');
    card.className = 'app-confirm-card';

    const header = document.createElement('div');
    header.className = 'app-confirm-header';
    const title = document.createElement('h2');
    title.id = 'app-confirm-title';
    title.className = 'app-confirm-title';
    const closeBtn = document.createElement('button');
    closeBtn.type = 'button';
    closeBtn.className = 'icon-button app-confirm-close';
    closeBtn.setAttribute('aria-label', '关闭');
    closeBtn.textContent = '×';
    header.append(title, closeBtn);

    const message = document.createElement('p');
    message.id = 'app-confirm-message';
    message.className = 'app-confirm-message';

    const actions = document.createElement('div');
    actions.className = 'app-confirm-actions';
    const cancelBtn = document.createElement('button');
    cancelBtn.type = 'button';
    cancelBtn.className = 'secondary app-confirm-cancel';
    const submitBtn = document.createElement('button');
    submitBtn.type = 'button';
    submitBtn.className = 'primary app-confirm-submit';
    actions.append(cancelBtn, submitBtn);

    card.append(header, message, actions);
    dialog.append(card);
    document.body.append(dialog);
    return dialog;
  }

  window.showConfirmDialog = function showConfirmDialog(options = {}) {
    const titleText = options.title || '确认操作';
    const messageText = options.message || '';
    const confirmText = options.confirmText || '确认';
    const cancelText = options.cancelText || '取消';
    const danger = options.danger !== false;
    const triggerResolver = typeof options.trigger === 'function' ? options.trigger : null;
    const triggerElement = !triggerResolver && options.trigger instanceof HTMLElement
      ? options.trigger
      : (document.activeElement instanceof HTMLElement ? document.activeElement : null);

    if (typeof document === 'undefined' || !document.body) {
      return Promise.resolve(false);
    }
    const dialog = ensureConfirmDialog();
    if (typeof dialog.showModal !== 'function') {
      return Promise.resolve(window.confirm(messageText || titleText));
    }
    if (activeConfirmPromise || dialog.open) {
      return Promise.resolve(false);
    }

    dialog.querySelector('#app-confirm-title').textContent = titleText;
    dialog.querySelector('#app-confirm-message').textContent = messageText;
    const cancelBtn = dialog.querySelector('.app-confirm-cancel');
    const closeBtn = dialog.querySelector('.app-confirm-close');
    const submitBtn = dialog.querySelector('.app-confirm-submit');
    cancelBtn.textContent = cancelText;
    submitBtn.textContent = confirmText;
    submitBtn.classList.toggle('danger', danger);

    activeConfirmPromise = new Promise(resolve => {
      let settled = false;
      function cleanup() {
        cancelBtn.removeEventListener('click', onCancel);
        closeBtn.removeEventListener('click', onCancel);
        submitBtn.removeEventListener('click', onConfirm);
        dialog.removeEventListener('cancel', onNativeCancel);
        dialog.removeEventListener('click', onBackdropClick);
        dialog.removeEventListener('close', onNativeClose);
      }
      function finish(accepted) {
        if (settled) return;
        settled = true;
        cleanup();
        if (dialog.open) dialog.close();
        activeConfirmPromise = null;
        const focusTarget = triggerResolver ? triggerResolver() : triggerElement;
        if (focusTarget && focusTarget.isConnected && !focusTarget.disabled && focusTarget.getClientRects().length > 0) {
          focusTarget.focus();
        }
        resolve(accepted);
      }
      function onCancel() { finish(false); }
      function onConfirm() { finish(true); }
      function onNativeCancel(event) {
        event.preventDefault();
        finish(false);
      }
      function onNativeClose() {
        finish(false);
      }
      function onBackdropClick(event) {
        if (event.target !== dialog) return;
        const rect = dialog.getBoundingClientRect();
        if (event.clientX < rect.left || event.clientX > rect.right || event.clientY < rect.top || event.clientY > rect.bottom) {
          finish(false);
        }
      }

      cancelBtn.addEventListener('click', onCancel);
      closeBtn.addEventListener('click', onCancel);
      submitBtn.addEventListener('click', onConfirm);
      dialog.addEventListener('cancel', onNativeCancel);
      dialog.addEventListener('click', onBackdropClick);
      dialog.addEventListener('close', onNativeClose);

      dialog.showModal();
      cancelBtn.focus();
    });
    return activeConfirmPromise;
  };

  bindScrollSpy(
    document.querySelector('.eval-context .context-nav'),
    document.querySelector('.eval-main')
  );
  bindScrollSpy(
    document.querySelector('.settings-context .context-nav'),
    document.querySelector('.settings-main')
  );
  syncShellModelStatus();
  window.addEventListener('pageshow', (event) => {
    if (event.persisted) syncShellModelStatus();
  });
})();