/* Small shared helpers for the standalone settings page. */
window.byId = (id) => document.getElementById(id);
window.request = async (path, options) => {
  const response = await fetch(path, options);
  if (!response.ok) {
    let message = '服务暂时不可用，请稍后重试。';
    try { message = (await response.json()).detail || message; } catch (_) { /* keep fallback */ }
    throw new Error(typeof message === 'string' ? message : '请求无效，请检查输入。');
  }
  return response.json();
};
