// Detached template preparation for the existing four trusted, same-origin documents.
const FILES = Object.freeze({ workspace: 'index', sources: 'sources', evaluation: 'evaluation', settings: 'settings' });
const abortCheck = (signal) => { if (signal?.aborted) throw signal.reason || new DOMException('Aborted', 'AbortError'); };

export function extractRouteView(doc, page, parsed) {
  if (!Object.hasOwn(FILES, page)) throw new Error('Unknown page template');
  const shell = parsed.getElementById('app-shell');
  const mains = shell ? [...shell.children].filter(node => node.tagName === 'MAIN') : [];
  const dialogs = [...parsed.body.children].filter(node => node.tagName === 'DIALOG');
  if (mains.length !== 1 || !parsed.body.classList.contains('page-' + page)) throw new Error('Invalid page template');
  const nodes = [mains[0], ...dialogs];
  const ids = new Set();
  for (const root of nodes) {
    for (const node of [root, ...root.querySelectorAll('*')]) {
      if (['SCRIPT', 'IFRAME', 'OBJECT', 'EMBED', 'LINK', 'STYLE'].includes(node.tagName) ||
          [...node.attributes].some(attr => /^on/i.test(attr.name))) throw new Error('Unexpected active content in page template');
      if (node.id) {
        if (ids.has(node.id) || ['app-shell', 'sidebar', 'sidebar-overlay'].includes(node.id)) throw new Error('Duplicate shell or page id: ' + node.id);
        ids.add(node.id);
      }
    }
  }
  const css = [...parsed.head.querySelectorAll('link[rel="stylesheet"]')].map(node => node.getAttribute('href'))
    .filter(href => href && href.split('?')[0] === '/static/styles/' + page + '.css');
  if (css.length !== 1) throw new Error('Missing page stylesheet');
  return { main: doc.importNode(mains[0], true), dialogs: dialogs.map(node => doc.importNode(node, true)),
    title: parsed.title, pageClass: 'page-' + page, cssHref: css[0] };
}

export async function loadRouteView(doc, page, { signal, fetcher = fetch } = {}) {
  if (!Object.hasOwn(FILES, page)) throw new Error('Unknown page template');
  const url = new URL('/static/' + FILES[page] + '.html', doc.location.href);
  const response = await fetcher(url.href, { signal, credentials: 'same-origin', cache: 'no-cache' });
  if (!response.ok || new URL(response.url || url.href).href !== url.href) throw new Error('Unable to load page template');
  const markup = await response.text();
  abortCheck(signal);
  return extractRouteView(doc, page, new DOMParser().parseFromString(markup, 'text/html'));
}

export function preloadStyle(doc, href, signal) {
  return new Promise((resolve, reject) => {
    abortCheck(signal);
    const link = doc.createElement('link');
    link.rel = 'stylesheet';
    link.media = 'not all';
    link.href = href;
    const clean = () => { link.onload = link.onerror = null; signal?.removeEventListener('abort', abort); };
    const fail = error => { clean(); link.remove(); reject(error); };
    const abort = () => fail(signal.reason || new DOMException('Aborted', 'AbortError'));
    link.onload = () => { clean(); resolve(link); };
    link.onerror = () => fail(new Error('Unable to load page stylesheet'));
    signal?.addEventListener('abort', abort, { once: true });
    doc.head.append(link);
  });
}

// One shell, one sidebar, one visible main; optionally retain a detached workbench.
// No HTML scripts or page entry modules are executed by this host.
export function createSpaOutlet({ doc = document, shell = doc.getElementById('app-shell'), sidebar,
  initialStyle, initialDialogs = [], initialController = null, load = loadRouteView,
  prepareController = async () => null, onRouteChange = () => {}, retain = () => false } = {}) {
  const main = [...(shell?.children || [])].find(node => node.tagName === 'MAIN');
  if (!main || !sidebar || !initialStyle) throw new Error('Incomplete SPA shell');
  let current = { main, dialogs: initialDialogs, style: initialStyle, controller: initialController,
    title: doc.title, pageClass: [...doc.body.classList].find(name => name.startsWith('page-')) };
  const retained = new Map();
  function show(view) {
    view.style.media = 'all';
    doc.body.classList.remove(...[...doc.body.classList].filter(name => name.startsWith('page-')));
    doc.body.classList.add(view.pageClass);
    doc.title = view.title;
  }
  function hide(view) { view.style.media = 'not all'; }

  async function prepare(route, { signal, from } = {}) {
    const previous = current;
    if (previous.pageClass === 'page-' + route.page) {
      return { commit() {
        if (current !== previous || previous.controller?.canDeactivate?.() === false) throw new Error('Current page cannot be left yet');
      }};
    }
    let next = retained.get(route.page);
    const reused = Boolean(next);
    if (!next) {
      const view = await load(doc, route.page, { signal });
      abortCheck(signal);
      const style = await preloadStyle(doc, view.cssHref, signal);
      let controller;
      try {
        abortCheck(signal);
        controller = await prepareController(route, view, { signal });
        abortCheck(signal);
      } catch (error) { style.remove(); controller?.destroy?.(); throw error; }
      next = { ...view, style, controller };
    }
    try { abortCheck(signal); }
    catch (error) { if (!reused) { next.style.remove(); next.controller?.destroy?.(); } throw error; }
    let switched = false, disposed = false;
    function rollback() {
      if (!switched) return;
      try { next.controller?.deactivate?.(); } finally {
        next.main.replaceWith(previous.main);
        next.dialogs.forEach(node => node.remove());
        doc.body.append(...previous.dialogs);
        hide(next); show(previous); current = previous; switched = false;
        previous.controller?.activate?.(from);
        onRouteChange(from, sidebar);
      }
    }
    return {
      commit() {
        if (disposed || current !== previous) throw new Error('Stale view transaction');
        if (previous.controller?.canDeactivate?.() === false || doc.querySelector('dialog[open]')) throw new Error('Current page cannot be left yet');
        previous.controller?.deactivate?.();
        previous.main.replaceWith(next.main);
        previous.dialogs.forEach(node => node.remove());
        doc.body.append(...next.dialogs);
        hide(previous); show(next); switched = true; current = next;
        try { next.controller?.activate?.(route); onRouteChange(route, sidebar); }
        catch (error) { rollback(); throw error; }
      },
      rollback,
      finish() {
        if (!switched || disposed) return;
        disposed = true;
        retained.delete(route.page);
        if (retain(previous.pageClass)) retained.set(previous.pageClass.slice(5), previous);
        else { previous.style.remove(); previous.controller?.destroy?.(); }
      },
      discard() {
        if (disposed || switched) return;
        disposed = true;
        if (!reused) { next.style.remove(); next.controller?.destroy?.(); }
      },
    };
  }
  return { prepare, canLeave: () => current.controller?.canLeave?.() ?? true,
    get needsProtection() { return Boolean(current.controller?.needsProtection?.()); },
    get main() { return current.main; }, sidebar };
}
