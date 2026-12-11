const SVG_NS = 'http://www.w3.org/2000/svg';
const SPRITE_BASE = '/static/icons/sprite.svg?v=2.0.12';

// The approved brand mark is a full-color image, not a monochrome UI glyph.
export function createBrandMark() {
  const img = document.createElement('img');
  img.className = 'brand-mark-svg';
  img.src = '/static/icons/datalens-logo.svg?v=1';
  img.alt = '';
  img.setAttribute('aria-hidden', 'true');
  img.width = 20;
  img.height = 20;
  return img;
}

export function createIcon(name, className = 'ui-icon') {
  const svg = createSvgIcon(`${SPRITE_BASE}#icon-${name}`, className);
  if (name === 'search') {
    svg.setAttribute('class', `${className} search-icon`);
    svg.setAttribute('width', '18');
    svg.setAttribute('height', '18');
    svg.setAttribute('viewBox', '0 0 24 24');
  }
  return svg;
}

function createSvgIcon(href, className) {
  const svg = document.createElementNS(SVG_NS, 'svg');
  svg.setAttribute('class', className);
  svg.setAttribute('aria-hidden', 'true');
  const use = document.createElementNS(SVG_NS, 'use');
  use.setAttribute('href', href);
  svg.append(use);
  return svg;
}

export function createInspectorTabIcon(key) {
  const name = { results: 'table', charts: 'chart', sql: 'code' }[key];
  const svg = createIcon(name);
  svg.setAttribute('width', '16');
  svg.setAttribute('height', '16');
  svg.setAttribute('viewBox', '0 0 24 24');
  return svg;
}

function sidebarToggleHref(expanded) {
  return `${SPRITE_BASE}#icon-sidebar-${expanded ? 'collapse' : 'expand'}`;
}

export function createSidebarToggleIcon(expanded = true) {
  const svg = createSvgIcon(sidebarToggleHref(expanded), 'ui-icon sidebar-collapse-icon');
  svg.setAttribute('width', '18');
  svg.setAttribute('height', '18');
  svg.setAttribute('viewBox', '0 0 24 24');
  return svg;
}

export function setSidebarToggleIcon(icon, expanded) {
  const use = icon.children[0];
  const href = sidebarToggleHref(expanded);
  if (use.getAttribute('href') !== href) use.setAttribute('href', href);
}

export function createSourceNavIcon() {
  const svg = createIcon('source', 'ui-icon source-nav-icon');
  svg.setAttribute('width', '18');
  svg.setAttribute('height', '18');
  svg.setAttribute('viewBox', '0 0 24 24');
  return svg;
}

export function createEvaluationNavIcon() {
  const svg = createIcon('evaluation', 'ui-icon evaluation-nav-icon');
  svg.setAttribute('width', '18');
  svg.setAttribute('height', '18');
  svg.setAttribute('viewBox', '0 0 24 24');
  return svg;
}

export function createSettingsIcon() {
  const svg = createIcon('settings', 'ui-icon settings-icon');
  svg.setAttribute('width', '18');
  svg.setAttribute('height', '18');
  svg.setAttribute('viewBox', '0 0 24 24');
  return svg;
}

function folderHref(expanded) {
  return `${SPRITE_BASE}#icon-folder-${expanded ? 'open' : 'closed'}`;
}

export function createFolderIcon(expanded = false) {
  return createSvgIcon(folderHref(expanded), 'ui-icon folder-icon');
}

export function setFolderIcon(icon, expanded) {
  icon.children[0].setAttribute('href', folderHref(expanded));
}

export async function copyTextSafe(text) {
  if (typeof navigator !== 'undefined' && navigator.clipboard && typeof navigator.clipboard.writeText === 'function') {
    try {
      await navigator.clipboard.writeText(text);
      return;
    } catch (_) {
      /* fallback to execCommand */
    }
  }
  if (typeof document !== 'undefined' && document.body && typeof document.execCommand === 'function') {
    const helper = document.createElement('textarea');
    helper.value = text;
    helper.setAttribute('readonly', '');
    helper.style.position = 'fixed';
    helper.style.opacity = '0';
    helper.style.pointerEvents = 'none';
    document.body.append(helper);
    helper.select();
    const ok = document.execCommand('copy');
    helper.remove();
    if (ok) return;
  }
  throw new Error('copy failed');
}
