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