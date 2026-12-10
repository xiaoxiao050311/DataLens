const SVG_NS = 'http://www.w3.org/2000/svg';
const SPRITE_BASE = '/static/icons/sprite.svg?v=2.0.1';

// The approved brand mark is a full-color image, not a monochrome UI glyph.
export function createBrandMark() {
  const img = document.createElement('img');
  img.className = 'brand-mark-svg';
  img.src = '/static/icons/datalens-logo.png?v=1';
  img.alt = '';
  img.setAttribute('aria-hidden', 'true');
  img.width = 20;
  img.height = 20;
  return img;
}

export function createIcon(name, className = 'ui-icon') {
  const svg = document.createElementNS(SVG_NS, 'svg');
  svg.setAttribute('class', className);
  svg.setAttribute('aria-hidden', 'true');
  const use = document.createElementNS(SVG_NS, 'use');
  use.setAttribute('href', `${SPRITE_BASE}#icon-${name}`);
  svg.append(use);
  return svg;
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
