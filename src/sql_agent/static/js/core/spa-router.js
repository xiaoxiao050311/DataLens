import { parseAppRoute, getInternalNavigation } from './spa-route.js';

const HISTORY_KEY = 'datalensSpaIndex';
const stamp = (state, index) => ({ ...(state && typeof state === 'object' ? state : {}), [HISTORY_KEY]: index });

// prepare() is asynchronous and must not modify the visible view.
// Its transaction has synchronous commit(), optional rollback(), finish() and discard().
export function createSpaRouter({ win = window, prepare, canLeave = () => true, canEnter = () => true, afterNavigate = () => {}, onError = () => {} }) {
  let current = parseAppRoute(win.location.href, win.location.href);
  if (!current || typeof prepare !== 'function') throw new Error('Invalid SPA router configuration');
  const savedIndex = win.history.state?.[HISTORY_KEY];
  let index = Number.isSafeInteger(savedIndex) && savedIndex >= 0 ? savedIndex : 0;
  let pending = null, guard = null, restoring = false, destroyed = false;
  win.history.replaceState(stamp(win.history.state, index), '', current.href);

  function restorePop(targetIndex) {
    if (Number.isInteger(targetIndex) && targetIndex !== index) {
      restoring = true;
      win.history.go(index - targetIndex);
    } else {
      // Native fragment/history entries without our stamp cannot be traversed by index.
      win.history.replaceState(stamp(win.history.state, index), '', current.href);
    }
  }

  function leavePermission() {
    if (!guard) {
      const check = Promise.resolve().then(() => canLeave(current));
      guard = check;
      const clear = () => { if (guard === check) guard = null; };
      check.then(clear, clear);
    }
    return guard;
  }

  async function navigate(href, { pop = false, targetIndex = null } = {}) {
    if (destroyed || restoring || (!pop && pending?.pop)) return false;
    const route = parseAppRoute(href, win.location.href);
    if (!route) return false;
    pending?.controller.abort();
    if (route.href === current.href) {
      pending = null;
      if (pop && Number.isInteger(targetIndex)) index = targetIndex;
      return true;
    }
    const tx = { controller: new AbortController(), pop };
    pending = tx;
    let stage = null, committed = false;
    const live = () => !destroyed && pending === tx && !tx.controller.signal.aborted;
    try {
      const allowed = await leavePermission();
      if (!live()) return false;
      if (!allowed || !canEnter(route)) {
        if (pop) restorePop(targetIndex);
        return false;
      }
      stage = await prepare(route, { signal: tx.controller.signal, from: current });
      if (!live()) return false;
      if (!stage || typeof stage.commit !== 'function') throw new Error('Route preparation returned no transaction');
      if (!canEnter(route)) { if (pop) restorePop(targetIndex); return false; }
      stage.commit();
      committed = true;
      if (pop) {
        if (Number.isInteger(targetIndex)) index = targetIndex;
        else win.history.replaceState(stamp(win.history.state, index), '', route.href);
      } else {
        win.history.pushState(stamp(null, index + 1), '', route.href);
        index += 1;
      }
      current = route;
      // Cleanup is not part of the visible transaction; a cleanup error cannot undo history.
      try { stage.finish?.(); afterNavigate(route); } catch (error) { onError(error, route); }
      return true;
    } catch (error) {
      if (committed) { stage?.rollback?.(); committed = false; }
      if (!live()) return false;
      if (pop) restorePop(targetIndex);
      onError(error, route);
      return false;
    } finally {
      try { if (!committed) stage?.discard?.(); }
      catch (error) { onError(error, route); }
      finally { if (pending === tx) pending = null; }
    }
  }

  const click = (event) => {
    const anchor = event.target?.closest?.('a[href]');
    const route = getInternalNavigation(event, anchor, win.location.href);
    if (!route) return;
    event.preventDefault();
    void navigate(route.href);
  };
  const popstate = (event) => {
    const next = event.state?.[HISTORY_KEY];
    if (restoring) {
      restoring = false;
      if (win.location.pathname + win.location.search + win.location.hash === current.href) return;
    }
    void navigate(win.location.href, { pop: true, targetIndex: Number.isInteger(next) ? next : null });
  };
  win.document.addEventListener('click', click);
  win.addEventListener('popstate', popstate);

  return {
    navigate,
    replaceCurrent(href, expectedHref = current.href) {
      if (destroyed || current.href !== expectedHref) return false;
      const next = parseAppRoute(href, win.location.href);
      if (!next || next.page !== current.page) return false;
      win.history.replaceState(stamp(win.history.state, index), '', next.href);
      current = next;
      return true;
    },
    get current() { return { ...current }; },
    get busy() { return Boolean(pending || restoring); },
    destroy() {
      if (destroyed) return;
      destroyed = true;
      pending?.controller.abort();
      pending = null;
      win.document.removeEventListener('click', click);
      win.removeEventListener('popstate', popstate);
    },
  };
}
