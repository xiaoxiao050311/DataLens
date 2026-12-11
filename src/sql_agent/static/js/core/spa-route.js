// Pure routing contract. Not wired to document navigation until page lifecycle migration.
const APP_ROUTES = Object.freeze({
  '/': 'workspace',
  '/sources': 'sources',
  '/evaluation': 'evaluation',
  '/settings': 'settings',
});

export function parseAppRoute(href, currentHref) {
  try {
    const current = new URL(currentHref);
    const url = new URL(href, current);
    if (!['http:', 'https:'].includes(url.protocol) || url.origin !== current.origin ||
        url.username || url.password || !Object.hasOwn(APP_ROUTES, url.pathname)) return null;
    return {
      page: APP_ROUTES[url.pathname],
      pathname: url.pathname,
      search: url.search,
      hash: url.hash,
      href: url.pathname + url.search + url.hash,
    };
  } catch (_) {
    return null;
  }
}

// Preserve native browser semantics and leave the final decision to navigation guards.
export function getInternalNavigation(event, anchor, currentHref) {
  if (!event || !anchor || event.defaultPrevented || event.button !== 0 ||
      event.metaKey || event.ctrlKey || event.shiftKey || event.altKey ||
      anchor.hasAttribute('download') || anchor.hasAttribute('data-native-navigation') ||
      anchor.getAttribute('aria-disabled') === 'true') return null;
  const target = (anchor.getAttribute('target') || '').toLowerCase();
  if (target && target !== '_self') return null;
  const href = anchor.getAttribute('href');
  if (!href || !href.trim() || href.trimStart().startsWith('#')) return null;
  return parseAppRoute(href, currentHref);
}
