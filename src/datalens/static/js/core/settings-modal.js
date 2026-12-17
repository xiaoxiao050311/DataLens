import { loadRouteView, preloadStyle } from './spa-outlet.js?v=2.0.3';
import { prepareSecondaryController } from './spa-secondary.js?v=2.0.39';

// Mount a scoped settings controller above the current route, never replace the workbench.
export function createSettingsModal({sharedShell, canOpen, beforeOpen, onError, doc = document}) {
  let current = null, pending = null, closing = null;
  function dispose(view) {
    if (!view) return;
    view.controller?.destroy();
    if (view.hostDialog?.open) view.hostDialog.close();
    view.hostDialog?.remove();
    view.dialogs?.forEach(node => node.remove());
    view.style?.remove();
  }
  async function open(trigger) {
    if (current || pending || !canOpen() || doc.querySelector('dialog[open]')) return false;
    const request = new AbortController();
    pending = request;
    let view = null;
    try {
      view = await loadRouteView(doc, 'settings', {signal:request.signal});
      view.style = await preloadStyle(doc, view.cssHref, request.signal);
      if (request.signal.aborted || !canOpen() || doc.querySelector('dialog[open]')) return false;
      const dialog = doc.createElement('dialog');
      dialog.id = 'settings-modal';
      dialog.setAttribute('data-card-feedback-room','');
      dialog.className = 'datalens-dialog settings-modal';
      dialog.setAttribute('aria-labelledby','settings-modal-title');
      view.hostDialog = dialog;
      view.main.querySelector('.page-mobile-bar')?.remove();
      view.main.querySelector('.page-header h1').id = 'settings-modal-title';
      const closeButton = doc.createElement('button');
      closeButton.type = 'button';
      closeButton.className = 'icon-btn';
      closeButton.setAttribute('aria-label','关闭设置');
      closeButton.title = '关闭设置';
      const svg = doc.createElementNS('http://www.w3.org/2000/svg','svg');
      svg.setAttribute('class','ui-icon');
      svg.setAttribute('aria-hidden','true');
      const use = doc.createElementNS('http://www.w3.org/2000/svg','use');
      use.setAttribute('href','/static/icons/sprite.svg?v=2.0.12#icon-close');
      svg.append(use); closeButton.append(svg);
      view.main.querySelector('.page-header-actions').append(closeButton);
      dialog.append(view.main);
      view.trigger = trigger?.closest('#model-menu') ? doc.getElementById('current-model') : trigger;
      view.controller = prepareSecondaryController({page:'settings'},view,{sharedShell,doc});
      beforeOpen?.();
      doc.body.append(dialog,...view.dialogs);
      view.style.media = 'all';
      dialog.showModal();
      view.controller.activate();
      current = view;
      closeButton.addEventListener('click',()=>void close());
      dialog.addEventListener('cancel',event=>{event.preventDefault();void close();});
      closeButton.focus({preventScroll:true});
      return true;
    } catch(error) {
      if (!request.signal.aborted) onError?.(error);
      return false;
    } finally {
      if (current !== view) dispose(view);
      if (pending === request) pending = null;
    }
  }
  async function close() {
    if (pending) {pending.abort();pending=null;}
    if (!current) return true;
    if (closing) return closing;
    const view = current;
    closing = (async()=>{
      try {
        if (!await view.controller.canLeave() || !view.controller.canDeactivate()) return false;
        current = null;
        dispose(view);
        const target = view.trigger?.isConnected && view.trigger.getClientRects().length ? view.trigger : doc.getElementById('open-sidebar');
        target?.focus({preventScroll:true});
        return true;
      } catch(error) {onError?.(error);return false;}
    })();
    try {return await closing;} finally {closing=null;}
  }
  return {open,close,get needsProtection(){return Boolean(current?.controller.needsProtection());}};
}
