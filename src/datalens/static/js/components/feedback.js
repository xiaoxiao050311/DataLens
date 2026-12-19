const timers=new WeakMap();
const placements=new WeakMap();
const footerTracking=new WeakMap();
const activeFooters=new WeakMap();

function feedbackAnchor(node){
  const doc=node.ownerDocument;
  const dialog=node.closest('dialog');
  const nodeAnchor=node.closest('[data-feedback-anchor]');
  const activeAnchor=doc.activeElement?.closest?.('[data-feedback-anchor]');
  if(dialog){
    const modalAnchor=[nodeAnchor,activeAnchor].find(anchor=>
      anchor?.closest('dialog')===dialog && anchor.hasAttribute('data-feedback-dialog-anchor')
    );
    return modalAnchor || dialog;
  }
  const fallbackId=node.dataset.feedbackAnchorId;
  return activeAnchor || nodeAnchor || (fallbackId?doc.getElementById(fallbackId):null);
}

function moveFeedback(node,anchor){
  if(!anchor || anchor===node || !anchor.isConnected || node.parentElement===anchor)return;
  let placement=placements.get(node);
  if(!placement || node.parentNode!==placement.lastParent){
    placement={parent:node.parentNode,nextSibling:node.nextSibling,lastParent:node.parentNode};
  }
  anchor.append(node);
  placement.lastParent=anchor;
  placements.set(node,placement);
}

function restoreFeedback(node){
  const placement=placements.get(node);
  if(!placement)return;
  if(node.parentNode!==placement.lastParent){
    placement.parent=node.parentNode;
    placement.nextSibling=node.nextSibling;
  }
  if(placement.parent?.isConnected){
    const next=placement.nextSibling?.parentNode===placement.parent?placement.nextSibling:null;
    placement.parent.insertBefore(node,next);
  }
  placements.delete(node);
}

// A manual, non-modal layer avoids overflow clipping but stays positioned from the card's bounds.
function transientCard(node, fallback){
  const doc=node.ownerDocument;
  const dialog=node.closest('dialog[open]');
  if(dialog)return dialog.matches('[data-card-feedback-room]')?dialog:null;
  const area=doc.getElementById(node.dataset.feedbackAnchorId);
  const group=area?.matches('[data-card-feedback-group]')?area:null;
  if(group)return group.querySelector('[data-card-feedback-card]:not([hidden])');
  return fallback?.matches('[data-card-feedback-card]')?fallback:null;
}

function stopFooterTracking(node){
  const stop=footerTracking.get(node);
  if(stop)stop();
  footerTracking.delete(node);
}

function showScopedToast(node,card,centered){
  const doc=node.ownerDocument,win=doc.defaultView;
  // Progressive enhancement for DOMs that cannot supply layout measurements.
  if(!win?.ResizeObserver||!card.getClientRects||!node.matches||!node.style?.setProperty)return;
  const level=card.closest('dialog,main')||card;
  const previous=activeFooters.get(level);
  if(previous&&previous!==node){
    clearTimeout(timers.get(previous));timers.delete(previous);
    previous.hidden=true;
    stopFooterTracking(previous);
    restoreFeedback(previous);
    previous.replaceChildren();
  }
  activeFooters.set(level,node);
  const events=new AbortController();
  const className=centered?'dl-workspace-toast':'dl-card-toast';
  let observer=null, frame=0;
  const stop=()=>{
    if(frame){win.cancelAnimationFrame(frame);frame=0;}
    observer?.disconnect();
    events.abort();
    if(activeFooters.get(level)===node)activeFooters.delete(level);
    if(node.matches(':popover-open')) node.hidePopover();
    node.removeAttribute('popover');
    node.classList.remove(className);
    for(const key of ['--feedback-top','--feedback-center','--feedback-width','--feedback-height']) node.style.removeProperty(key);
  };
  footerTracking.set(node,stop);
  node.classList.add(className);
  const hasRunningCardAnimation=()=>typeof card.getAnimations==='function'&&card.getAnimations().some(animation=>{
    if(animation.playState!=='running')return false;
    const endTime=animation.effect?.getComputedTiming?.().endTime;
    return typeof endTime!=='number'||Number.isFinite(endTime);
  });
  const place=()=>{
    frame=0;
    if(events.signal.aborted)return;
    if(!card.isConnected || !node.isConnected || !card.getClientRects().length){
      node.hidden=true;
      stopFooterTracking(node);
      restoreFeedback(node);
      return;
    }
    const r=card.getBoundingClientRect();
    const viewport=win.visualViewport;
    const bottom=viewport?viewport.offsetTop+viewport.height:win.innerHeight;
    if(centered){
      const left=Math.max(r.left,viewport?.offsetLeft||0);
      const right=Math.min(r.right,viewport?viewport.offsetLeft+viewport.width:win.innerWidth);
      const top=Math.max(r.top,viewport?.offsetTop||0);
      const visibleBottom=Math.min(r.bottom,bottom);
      node.style.setProperty('--feedback-top', ((top+visibleBottom)/2)+'px');
      node.style.setProperty('--feedback-center', ((left+right)/2)+'px');
      node.style.setProperty('--feedback-width', Math.max(32,Math.min(440,right-left-32))+'px');
      node.style.setProperty('--feedback-height', Math.max(32,visibleBottom-top-32)+'px');
      return;
    }
    const top=r.bottom+8;
    node.style.setProperty('--feedback-top', top+'px');
    node.style.setProperty('--feedback-center', (r.left+r.width/2)+'px');
    node.style.setProperty('--feedback-width', Math.min(r.width/2,r.width-24)+'px');
    node.style.setProperty('--feedback-height', Math.max(0,bottom-top-6)+'px');
    // Only a cramped viewport whose message would be clipped needs a wider capsule.
    if(win.innerWidth<=380&&node.scrollHeight>node.clientHeight+1){
      node.style.setProperty('--feedback-width', Math.min(224,r.width-24)+'px');
    }
    if(hasRunningCardAnimation())refresh();
  };
  const refresh=()=>{
    if(!events.signal.aborted&&!frame)frame=win.requestAnimationFrame(place);
  };
  if(typeof node.showPopover==='function'){
    node.setAttribute('popover','manual');
    node.showPopover();
  }
  place();
  if(!footerTracking.has(node))return;
  observer=new win.ResizeObserver(refresh);
  observer.observe(card);
  const modal=card.closest('dialog');
  modal?.addEventListener('close', refresh,{signal:events.signal});
  doc.addEventListener('scroll',refresh,{capture:true,passive:true,signal:events.signal});
  win.addEventListener('resize',refresh,{passive:true,signal:events.signal});
  win.visualViewport?.addEventListener('resize',refresh,{passive:true,signal:events.signal});
  win.visualViewport?.addEventListener('scroll',refresh,{passive:true,signal:events.signal});
  for(const animation of card.getAnimations()) animation.finished.then(refresh,()=>{}).catch(()=>{});
}

export function showFeedback(node,text,tone='info',{
  transient=tone==='success'||tone==='info',
  floating=transient,
  dismissible=!transient&&tone!=='pending',
  onDismiss,
  card=null,
  workspace=null,
}={}){
  if(!node)return;
  clearTimeout(timers.get(node));timers.delete(node);
  stopFooterTracking(node);
  restoreFeedback(node);
  node.replaceChildren();node.hidden=!text;
  const anchor=feedbackAnchor(node);
  const center=(text&&transient&&!card)?workspace:null;
  const footer=(text&&transient&&!center)?(card||(floating?transientCard(node,anchor):null)):null;
  for(const name of ['info','success','warning','error','pending'])node.classList.remove('is-'+name,name);
  node.classList.toggle('dl-toast',Boolean(text)&&Boolean(floating||footer||center));
  if(!text)return;
  if(center||footer||floating)moveFeedback(node,center||footer||anchor);
  node.classList.add('is-'+tone,'dl-feedback');
  const content=node.ownerDocument.createElement('span');content.className='dl-feedback-text';content.textContent=floating ? String(text).trimEnd().replace(/[。！？；，、：…!?;,. :]+$/u,'') : text;node.append(content);
  const dismiss=()=>{clearTimeout(timers.get(node));timers.delete(node);stopFooterTracking(node);restoreFeedback(node);node.hidden=true;node.replaceChildren();onDismiss?.();};
  if(dismissible){
    const close=node.ownerDocument.createElement('button');close.type='button';close.className='dl-feedback-close';close.setAttribute('aria-label','关闭提示');close.textContent='×';
    close.addEventListener('click',dismiss);node.append(close);
  }
  if(center||footer)showScopedToast(node,center||footer,Boolean(center));
  if(transient)timers.set(node,setTimeout(dismiss,2000));
}
