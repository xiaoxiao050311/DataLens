import { MIN_SIDEBAR_WIDTH, MAX_SIDEBAR_WIDTH, SIDEBAR_COLLAPSED_WIDTH, clampSidebarWidth, sidebarDragState } from '@core/layout-state';

export function bindSidebarResize({shell, sidebar, getState, apply}) {
  const handle = document.createElement('div');
  handle.id = 'sidebar-resizer';
  handle.className = 'sidebar-resizer';
  handle.tabIndex = 0;
  handle.setAttribute('role','separator');
  handle.setAttribute('aria-label','调整侧边栏宽度');
  handle.setAttribute('aria-orientation','vertical');
  handle.setAttribute('aria-controls',sidebar.id);
  handle.setAttribute('aria-valuemin',String(SIDEBAR_COLLAPSED_WIDTH));
  handle.setAttribute('aria-valuemax',String(MAX_SIDEBAR_WIDTH));
  sidebar.append(handle);
  let drag = null;
  const sync = () => {
    const effective = shell.dataset.sidebarEffective;
    const width = effective === 'collapsed' ? SIDEBAR_COLLAPSED_WIDTH :
      clampSidebarWidth(parseFloat(shell.style.getPropertyValue('--sidebar-width')));
    handle.setAttribute('aria-valuenow',String(width));
    handle.setAttribute('aria-valuetext',effective === 'collapsed' ? '已收起' : width+' 像素');
    handle.tabIndex = effective === 'drawer' ? -1 : 0;
  };
  const observer = new MutationObserver(sync);
  observer.observe(shell,{attributes:true,attributeFilter:['data-sidebar-effective','style']});
  sync();
  function finish(commit) {
    if (!drag) return;
    const current = drag;
    drag = null;
    // Commit only a changed preview; a click on the edge must not change preference.
    if (current.moved) apply(commit ? current.preview : current.original, commit);
    delete shell.dataset.sidebarResizing;
    handle.classList.remove('is-dragging');
    if (handle.hasPointerCapture(current.pointerId)) handle.releasePointerCapture(current.pointerId);
    sync();
  }
  handle.addEventListener('pointerdown',event=>{
    if (drag || event.button !== 0 || !event.isPrimary || shell.dataset.sidebarEffective === 'drawer') return;
    event.preventDefault();
    const original = getState();
    drag = {pointerId:event.pointerId,x:event.clientX,start:sidebar.getBoundingClientRect().width,original,preview:original,moved:false};
    handle.setPointerCapture(event.pointerId);
    handle.classList.add('is-dragging');
    shell.dataset.sidebarResizing = 'true';
  });
  handle.addEventListener('pointermove',event=>{
    if (!drag || event.pointerId !== drag.pointerId) return;
    const delta = event.clientX-drag.x;
    if (!drag.moved && Math.abs(delta)<3) return;
    drag.moved = true;
    drag.preview = sidebarDragState(drag.start+delta,drag.original.width);
    apply(drag.preview,false);
    sync();
  });
  handle.addEventListener('pointerup',event=>{if(drag?.pointerId===event.pointerId)finish(true);});
  handle.addEventListener('pointercancel',event=>{if(drag?.pointerId===event.pointerId)finish(false);});
  handle.addEventListener('lostpointercapture',event=>{if(drag?.pointerId===event.pointerId)finish(false);});
  document.addEventListener('keydown',event=>{
    if(drag && event.key==='Escape'){event.preventDefault();event.stopPropagation();finish(false);}
  },true);
  window.addEventListener('resize',()=>finish(false));
  handle.addEventListener('keydown',event=>{
    if(drag || shell.dataset.sidebarEffective==='drawer')return;
    const state=getState(), collapsed=shell.dataset.sidebarEffective==='collapsed';
    const step=event.shiftKey?48:16;
    let next;
    if(event.key==='Home')next={...state,collapsed:true};
    else if(event.key==='End')next={width:MAX_SIDEBAR_WIDTH,collapsed:false};
    else if(event.key==='ArrowRight')next={width:collapsed?state.width:clampSidebarWidth(state.width+step),collapsed:false};
    else if(event.key==='ArrowLeft')next=collapsed?{...state,collapsed:true}:state.width<=MIN_SIDEBAR_WIDTH?{...state,collapsed:true}:{width:clampSidebarWidth(state.width-step),collapsed:false};
    else return;
    event.preventDefault();
    apply(next,true);
    sync();
  });
  return {cancel:()=>finish(false)};
}
