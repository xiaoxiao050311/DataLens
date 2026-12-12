// Scope page DOM and external resources to a controller lifetime; never patch globals.
export function createPageScope({ doc = document, view = null, win = doc.defaultView, fetcher = (...args) => win.fetch(...args) } = {}) {
  const roots = view ? [view.main, ...view.dialogs] : [doc];
  const listeners = new Set(), intervals = new Map(), reads = new AbortController();
  let active = true, destroyed = false, pendingWrites = 0, revision = 0;
  const contains = node => roots.some(root => root === node || root.contains?.(node));
  const queryAll = selector => [...new Set(roots.flatMap(root => [
    ...(root.matches?.(selector) ? [root] : []), ...root.querySelectorAll(selector),
  ]))];
  const listen = (type, fn, options) => {
    const wrapper = event => { if (active && !destroyed) fn(event); };
    const record = {type, fn, wrapper, options};
    listeners.add(record); doc.addEventListener(type, wrapper, options);
  };
  const remove = (type, fn) => {
    for (const item of listeners) if (item.type === type && item.fn === fn) {
      doc.removeEventListener(type, item.wrapper, item.options); listeners.delete(item);
    }
  };
  const documentScope = {
    getElementById(id) {
      const selector = '#' + win.CSS.escape(id);
      return queryAll(selector)[0] || null;
    },
    querySelectorAll: queryAll,
    querySelector(selector) {
      if (selector === 'dialog[open]' && active && !destroyed) {
        // The settings host is not a blocking child dialog; other dialogs still guard writes and drafts.
        return view?.hostDialog ? [...doc.querySelectorAll(selector)].find(node => node !== view.hostDialog) || null : doc.querySelector(selector);
      }
      return queryAll(selector)[0] || null;
    },
    createElement: (...args) => doc.createElement(...args),
    get activeElement() { return doc.activeElement; },
    get body() { return doc.body; },
    defaultView: win,
    addEventListener: listen,
    removeEventListener: remove,
  };
  const mark = event => { if (contains(event.target)) revision++; };
  for (const type of ['input', 'change', 'click']) listen(type, mark, true);
  const startTimer = item => { item.id = win.setInterval(() => { if (active && !destroyed) item.fn(); }, item.delay); };
  const stopTimer = item => { if (item.id !== null) win.clearInterval(item.id); item.id = null; };
  function setInterval(fn, delay) {
    const key = Symbol('page interval'), item = {fn, delay, id: null};
    if (!destroyed) { intervals.set(key, item); if (active) startTimer(item); }
    return key;
  }
  function clearInterval(key) { const item = intervals.get(key); if (item) stopTimer(item); intervals.delete(key); }
  const alive = () => { if (destroyed || !active) throw new DOMException('Page inactive', 'AbortError'); };
  async function run(fn, method = 'GET', options = {}) {
    alive();
    const read = ['GET', 'HEAD'].includes(String(method).toUpperCase());
    if (!read) pendingWrites++;
    try {
      const signal = read ? (options.signal ? AbortSignal.any([reads.signal, options.signal]) : reads.signal) : options.signal;
      const result = await fn({...options, ...(signal ? {signal} : {})});
      if (destroyed) throw new DOMException('Page destroyed', 'AbortError');
      return result;
    } finally { if (!read) pendingWrites--; }
  }
  return {
    document: documentScope,
    get active() { return active && !destroyed; },
    get destroyed() { return destroyed; },
    get pendingWrites() { return pendingWrites; },
    get revision() { return revision; },
    run,
    fetch(path, options = {}) { return run(next => fetcher(path, next), options.method, options); },
    setInterval, clearInterval,
    deactivate() { if (destroyed || !active) return; active = false; for (const item of intervals.values()) stopTimer(item); },
    activate() { if (destroyed || active) return; active = true; for (const item of intervals.values()) startTimer(item); },
    destroy() {
      if (destroyed) return;
      active = false; destroyed = true; reads.abort();
      for (const item of intervals.values()) stopTimer(item);
      intervals.clear();
      for (const item of listeners) doc.removeEventListener(item.type, item.wrapper, item.options);
      listeners.clear();
    },
  };
}

// Confirmation grants only a single unchanged draft revision, rechecked at commit.
export function createLeaveGuard({ scope, busy = () => false, dirty = () => false, confirm = async () => false }) {
  let approvedRevision = -1;
  const safe = () => scope.active && !scope.pendingWrites && !busy() && !scope.document.querySelector('dialog[open]');
  return {
    needsProtection: () => Boolean(dirty() || scope.pendingWrites),
    async canLeave() {
      approvedRevision = -1;
      if (!safe()) return false;
      if (!dirty()) return true;
      const revision = scope.revision;
      if (!await confirm() || !safe() || scope.revision !== revision) return false;
      approvedRevision = revision;
      return true;
    },
    canDeactivate() { return safe() && (!dirty() || approvedRevision === scope.revision); },
  };
}
