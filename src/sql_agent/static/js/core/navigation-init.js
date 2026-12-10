// Apply layout preference before the shell's first paint, including on older browsers.
(() => {
  const shell = document.getElementById('app-shell');
  if (!shell) return;
  let collapsed = false;
  try { collapsed = localStorage.getItem('datalens:v2:sidebar-collapsed') === '1'; } catch (_) { /* storage unavailable */ }
  shell.dataset.sidebarEffective = innerWidth <= 768 ? 'drawer' : collapsed ? 'collapsed' : 'expanded';
})();
