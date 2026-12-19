const SIDEBAR_PREF_KEY = 'datalens:v2:sidebar-collapsed';

export function readSidebarPreference() {
  try {
    return localStorage.getItem(SIDEBAR_PREF_KEY) === '1';
  } catch (_) {
    return false;
  }
}

export function writeSidebarPreference(collapsed) {
  try {
    localStorage.setItem(SIDEBAR_PREF_KEY, collapsed ? '1' : '0');
  } catch (_) {
    /* ignore storage failures */
  }
}

export const SIDEBAR_EXPANDED_WIDTH = 294;
export const MIN_SIDEBAR_WIDTH = 220;
export const MAX_SIDEBAR_WIDTH = 420;
export const SIDEBAR_COLLAPSE_THRESHOLD = 180;
const SIDEBAR_WIDTH_KEY = 'datalens:v2:sidebar-width';

export function clampSidebarWidth(width) {
  return Number.isFinite(width)
    ? Math.round(Math.max(MIN_SIDEBAR_WIDTH, Math.min(MAX_SIDEBAR_WIDTH, width)))
    : SIDEBAR_EXPANDED_WIDTH;
}

export function readSidebarWidth() {
  try {
    const raw = localStorage.getItem(SIDEBAR_WIDTH_KEY);
    return raw && Number(raw) >= MIN_SIDEBAR_WIDTH ? clampSidebarWidth(Number(raw)) : SIDEBAR_EXPANDED_WIDTH;
  } catch (_) { return SIDEBAR_EXPANDED_WIDTH; }
}

export function writeSidebarWidth(width) {
  try { localStorage.setItem(SIDEBAR_WIDTH_KEY, String(clampSidebarWidth(width))); }
  catch (_) { /* ignore storage failures */ }
}

// Preserve the last committed expanded width when crossing the collapse threshold.
export function sidebarDragState(raw, originalWidth) {
  return raw < SIDEBAR_COLLAPSE_THRESHOLD
    ? {width:clampSidebarWidth(originalWidth), collapsed:true}
    : {width:clampSidebarWidth(raw), collapsed:false};
}
export const SIDEBAR_COLLAPSED_WIDTH = 52;
export const MIN_CHAT_WIDTH = 520;
export const MIN_INSPECTOR_WIDTH = 420;
export const SEPARATOR_BUFFER = 24;

export function computeLayout({
  viewportWidth,
  inspectorOpen,
  manualCollapsed,
  desiredInspectorWidth = null,
  desiredSidebarWidth = SIDEBAR_EXPANDED_WIDTH,
}) {
  const widthPx = Math.floor(viewportWidth);
  const sidebarWidth = clampSidebarWidth(desiredSidebarWidth);
  const isMobile = widthPx <= 768;
  const inspectorMode = widthPx < 1016 ? 'sheet' : 'docked';

  if (isMobile) {
    return {
      isMobile: true,
      sidebarEffective: 'drawer',
      inspectorMode: 'sheet',
      inspectorWidth: Math.min(560, widthPx),
    };
  }

  if (!inspectorOpen || inspectorMode === 'sheet') {
    return {
      isMobile: false,
      sidebarEffective: manualCollapsed ? 'collapsed' : 'expanded',
      inspectorMode,
      inspectorWidth: Math.min(560, widthPx),
    };
  }

  // Docked inspector (widthPx >= 1016)
  if (widthPx < sidebarWidth + MIN_CHAT_WIDTH + MIN_INSPECTOR_WIDTH + SEPARATOR_BUFFER) {
    const availM = widthPx - SIDEBAR_COLLAPSED_WIDTH - SEPARATOR_BUFFER;
    const maxInspector = Math.max(MIN_INSPECTOR_WIDTH, availM - MIN_CHAT_WIDTH);
    const defaultW = Math.round(Math.max(MIN_INSPECTOR_WIDTH, Math.min(0.44 * availM, maxInspector)));
    const targetW = desiredInspectorWidth ?? defaultW;
    const width = Math.max(MIN_INSPECTOR_WIDTH, Math.min(targetW, maxInspector));
    return {
      isMobile: false,
      sidebarEffective: 'collapsed',
      inspectorMode: 'docked',
      inspectorWidth: width,
    };
  }

  // Use the chosen sidebar width when deciding whether three columns fit.
  const expandedM = widthPx - sidebarWidth - SEPARATOR_BUFFER;
  const maxWithExpandedSidebar = expandedM - MIN_CHAT_WIDTH;
  const defaultExpandedW = Math.round(Math.max(MIN_INSPECTOR_WIDTH, Math.min(0.44 * expandedM, maxWithExpandedSidebar)));
  const targetExpandedW = desiredInspectorWidth ?? defaultExpandedW;

  if (!manualCollapsed && targetExpandedW <= maxWithExpandedSidebar) {
    return {
      isMobile: false,
      sidebarEffective: 'expanded',
      inspectorMode: 'docked',
      inspectorWidth: Math.max(MIN_INSPECTOR_WIDTH, targetExpandedW),
    };
  }

  const collapsedM = widthPx - SIDEBAR_COLLAPSED_WIDTH - SEPARATOR_BUFFER;
  const maxWithCollapsedSidebar = Math.max(MIN_INSPECTOR_WIDTH, collapsedM - MIN_CHAT_WIDTH);
  const targetCollapsedW = desiredInspectorWidth ?? Math.round(Math.max(MIN_INSPECTOR_WIDTH, Math.min(0.44 * collapsedM, maxWithCollapsedSidebar)));
  return {
    isMobile: false,
    sidebarEffective: 'collapsed',
    inspectorMode: 'docked',
    inspectorWidth: Math.max(MIN_INSPECTOR_WIDTH, Math.min(targetCollapsedW, maxWithCollapsedSidebar)),
  };
}
