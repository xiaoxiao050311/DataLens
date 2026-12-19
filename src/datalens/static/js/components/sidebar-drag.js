const DRAG_THRESHOLD = 5;
const SCROLL_EDGE = 28;

function findSectionTarget(list, section, drag) {
  if (section) {
    if (section.dataset.dragKey === drag.key) return null;
    const header = section.querySelector('.sidebar-group-header').getBoundingClientRect();
    return { region: 'section', element: section, key: section.dataset.groupKey,
      after: drag.y >= header.top + header.height / 2 };
  }
  const neighbors = [...list.children].filter(item => item.dataset.dragKey !== drag.key);
  const next = neighbors.find(item => drag.y < item.getBoundingClientRect().top);
  const element = next ?? neighbors.at(-1);
  return element && { region: 'section', element, key: element.dataset.groupKey, after: !next };
}

function findTarget(list, drag) {
  const hit = document.elementFromPoint(drag.x, drag.y);
  if (!hit || !list.contains(hit)) return null;
  const section = hit.closest('.sidebar-group');
  if (drag.key.startsWith('section:')) return findSectionTarget(list, section, drag);
  if (!section) return null;
  const region = section.dataset.groupKey;
  const folder = hit.closest('.sidebar-folder-row');
  if (folder && drag.key.startsWith('session:')) {
    const rect = folder.getBoundingClientRect();
    const relativeY = (drag.y - rect.top) / rect.height;
    if (region === 'datasets' || (relativeY > 0.25 && relativeY < 0.75)) {
      return { region: 'folder', element: folder, id: folder.closest('.sidebar-folder').dataset.groupId };
    }
  }
  if (region === 'datasets' && drag.fromPinned && drag.key.startsWith('folder:')) {
    return { region, element: section.querySelector('.sidebar-group-header') };
  }
  if (region === 'recent' && drag.fromPinned && drag.key.startsWith('session:')) {
    return { region, element: section.querySelector('.sidebar-group-header') };
  }
  if (region !== 'pinned') return null;
  const item = hit.closest('[data-pin-item]');
  if (item?.dataset.pinItem === drag.key) return null;
  const row = item?.querySelector(':scope > .sidebar-folder-row') || item;
  const rect = row?.getBoundingClientRect();
  return {
    region, element: item || section.querySelector('.sidebar-group-header'),
    key: item?.dataset.pinItem ?? null,
    after: Boolean(rect && drag.y >= rect.top + rect.height / 2),
  };
}

function showsLine(target) {
  return target?.region === 'pinned' || target?.region === 'section';
}

export function bindSidebarDrag(list, { enabled, onStart, onDrop }) {
  const listeners = new AbortController();
  const { signal } = listeners;
  let drag = null, frame = 0, ignoreClick = false;

  function paint() {
    const { x, y, ghost, line, target } = drag;
    ghost.style.left = Math.max(8, Math.min(x + 12, innerWidth - ghost.offsetWidth - 8)) + 'px';
    ghost.style.top = Math.max(8, Math.min(y - ghost.offsetHeight / 2, innerHeight - ghost.offsetHeight - 8)) + 'px';
    if (!showsLine(target)) {
      line.hidden = true;
      return;
    }
    const rect = target.element.getBoundingClientRect();
    const clip = list.getBoundingClientRect();
    const top = !target.key || target.after ? rect.bottom : rect.top;
    line.hidden = target.region !== 'section' && (top < clip.top || top > clip.bottom);
    line.style.left = rect.left + 6 + 'px';
    line.style.top = (target.region === 'section' ? Math.max(clip.top + 3, Math.min(top, clip.bottom - 3)) : top) + 'px';
    line.style.width = Math.max(0, rect.width - 12) + 'px';
  }

  function update() {
    const target = findTarget(list, drag);
    if (drag.target?.element !== target?.element || drag.target?.region !== target?.region) {
      drag.target?.element.classList.remove('is-drop-target');
    }
    drag.target = target;
    if (target && !showsLine(target)) target.element.classList.add('is-drop-target');
    paint();
  }

  function scrollWhileDragging() {
    const rect = list.getBoundingClientRect();
    if (drag.x >= rect.left && drag.x <= rect.right && drag.y >= rect.top && drag.y <= rect.bottom) {
      const top = drag.y - rect.top;
      const bottom = rect.bottom - drag.y;
      const speed = top < SCROLL_EDGE ? (top - SCROLL_EDGE) / 3 : bottom < SCROLL_EDGE ? (SCROLL_EDGE - bottom) / 3 : 0;
      if (speed) {
        list.scrollTop += speed;
        update();
      }
    }
    frame = requestAnimationFrame(scrollWhileDragging);
  }

  function finish(commit = false) {
    if (!drag) return;
    const current = drag;
    drag = null;
    current.listeners.abort();
    cancelAnimationFrame(frame);
    if (!current.ghost) return;
    current.row.classList.remove('is-dragging');
    current.target?.element.classList.remove('is-drop-target');
    current.ghost.remove();
    current.line.remove();
    if (list.hasPointerCapture(current.pointer)) list.releasePointerCapture(current.pointer);
    ignoreClick = true;
    setTimeout(() => { ignoreClick = false; }, 0);
    if (commit && current.target && enabled(current.key)) onDrop(current, current.target);
  }

  list.addEventListener('pointerdown', event => {
    if (drag || !event.isPrimary || event.button !== 0 || event.pointerType === 'touch') return;
    const handle = event.target.closest('.session-link, .sidebar-folder-toggle, .sidebar-group-toggle');
    const row = handle?.closest('[data-drag-key]');
    if (!row || handle.disabled || !enabled(row.dataset.dragKey)) return;
    drag = {
      row, handle, key: row.dataset.dragKey, fromPinned: row.hasAttribute('data-pin-item') ||
        row.parentElement?.hasAttribute('data-pin-item'),
      pointer: event.pointerId, x: event.clientX, y: event.clientY, startX: event.clientX, startY: event.clientY,
      listeners: new AbortController(),
    };
    const gesture = { signal: drag.listeners.signal };
    window.addEventListener('pointermove', move, gesture);
    window.addEventListener('pointerup', release, gesture);
    for (const type of ['pointercancel', 'lostpointercapture']) window.addEventListener(type, cancelPointer, gesture);
    window.addEventListener('blur', cancel, gesture);
    document.addEventListener('keydown', escape, gesture);
  }, { signal });

  function move(event) {
    if (!drag || event.pointerId !== drag.pointer) return;
    if (!enabled(drag.key) || !drag.row.isConnected || !(event.buttons & 1)) { finish(); return; }
    drag.x = event.clientX;
    drag.y = event.clientY;
    if (!drag.ghost) {
      if (Math.hypot(drag.x - drag.startX, drag.y - drag.startY) <= DRAG_THRESHOLD) return;
      onStart();
      list.setPointerCapture(drag.pointer);
      drag.row.classList.add('is-dragging');
      drag.ghost = document.createElement('div');
      drag.ghost.className = 'sidebar-drag-ghost';
      if (drag.key.startsWith('section:')) {
        drag.ghost.textContent = drag.handle.textContent;
      } else {
        for (const child of drag.handle.children) drag.ghost.append(child.cloneNode(true));
      }
      drag.line = document.createElement('div');
      drag.line.className = 'sidebar-drop-line';
      drag.ghost.setAttribute('aria-hidden', 'true');
      drag.line.setAttribute('aria-hidden', 'true');
      document.body.append(drag.ghost, drag.line);
      frame = requestAnimationFrame(scrollWhileDragging);
    }
    event.preventDefault();
    update();
  }

  function release(event) {
    if (drag?.pointer !== event.pointerId) return;
    drag.x = event.clientX;
    drag.y = event.clientY;
    if (drag.ghost) update();
    finish(true);
  }

  function cancelPointer(event) {
    if (drag?.pointer === event.pointerId) finish();
  }
  function cancel() { finish(); }
  function escape(event) {
    if (event.key === 'Escape' && drag?.ghost) {
      event.preventDefault();
      finish();
    }
  }
  list.addEventListener('click', event => {
    if (!ignoreClick) return;
    event.preventDefault();
    event.stopImmediatePropagation();
  }, { signal, capture: true });

  return { cancel: () => finish(), destroy() { finish(); listeners.abort(); } };
}
