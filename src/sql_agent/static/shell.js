(() => {
  function bindScrollSpy(nav, root) {
    if (!nav || !root) return;
    const entries = [...nav.querySelectorAll('a[href^="#"]')].map(link => {
      const id = decodeURIComponent(link.getAttribute('href').slice(1));
      return {link, target: document.getElementById(id)};
    }).filter(entry => entry.target);
    if (!entries.length) return;

    function setActive(active) {
      for (const entry of entries) {
        if (entry === active) entry.link.setAttribute('aria-current', 'location');
        else entry.link.removeAttribute('aria-current');
      }
    }

    function update() {
      if (nav.hidden || root.hidden) return;
      const viewportRoot = getComputedStyle(root).overflowY === 'visible';
      const bounds = viewportRoot
        ? {top: 0, bottom: window.innerHeight, height: window.innerHeight}
        : root.getBoundingClientRect();
      const marker = bounds.top + Math.min(120, Math.max(56, bounds.height * 0.22));
      let active = entries[0];
      for (const entry of entries) {
        const rect = entry.target.getBoundingClientRect();
        if (rect.top <= marker && rect.bottom > bounds.top) active = entry;
      }
      setActive(active);
    }

    for (const entry of entries) {
      entry.link.addEventListener('click', () => setActive(entry));
    }
    root.addEventListener('scroll', update, {passive: true});
    window.addEventListener('scroll', update, {passive: true});
    window.addEventListener('resize', update, {passive: true});
    window.addEventListener('hashchange', () => {
      const id = decodeURIComponent(window.location.hash.slice(1));
      const requested = entries.find(entry => entry.target.id === id);
      if (requested && !nav.hidden && !root.hidden) setActive(requested);
      else requestAnimationFrame(update);
    });
    requestAnimationFrame(update);
  }

  bindScrollSpy(
    document.getElementById('overview-context'),
    document.getElementById('overview')
  );
  bindScrollSpy(
    document.querySelector('.eval-context .context-nav'),
    document.querySelector('.eval-main')
  );
  bindScrollSpy(
    document.querySelector('.settings-context .context-nav'),
    document.querySelector('.settings-main')
  );
})();