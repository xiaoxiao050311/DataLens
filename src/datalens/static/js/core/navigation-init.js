// Apply layout preference before the shell's first paint, including on older browsers.
(() => {
  const shell = document.getElementById('app-shell');
  if (!shell) return;
  let collapsed = false;
  try { collapsed = localStorage.getItem('datalens:v2:sidebar-collapsed') === '1'; } catch (_) { /* storage unavailable */ }
  shell.dataset.sidebarEffective = innerWidth <= 768 ? 'drawer' : collapsed ? 'collapsed' : 'expanded';
  // The class changes paint only: never resize a scrollport or intercept scrolling.
  const compactScrollers = '.sidebar-groups,.dl-select-menu,.composer-picker-menu,.source-switch-menu,.source-action-list,.floating-menu';
  const reveal = window.matchMedia('(forced-colors: none) and (hover: hover) and (pointer: fine) and (prefers-reduced-motion: no-preference)');
  const timers = new WeakMap();
  document.addEventListener('scroll', event => {
    const region = event.target;
    if (!reveal.matches || !region.matches?.(compactScrollers)) return;
    region.classList.add('is-scrollbar-active');
    clearTimeout(timers.get(region));
    timers.set(region, setTimeout(() => {
      region.classList.remove('is-scrollbar-active');
      timers.delete(region);
    }, 900));
  }, { capture: true, passive: true });
})();
