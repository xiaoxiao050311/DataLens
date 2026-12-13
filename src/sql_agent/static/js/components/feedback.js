const timers=new WeakMap();
const placements=new WeakMap();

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

export function showFeedback(node,text,tone='info',{
  transient=tone==='success'||tone==='info',
  floating=transient,
  dismissible=!transient&&tone!=='pending',
  onDismiss,
}={}){
  if(!node)return;
  clearTimeout(timers.get(node));timers.delete(node);
  node.replaceChildren();node.hidden=!text;
  for(const name of ['info','success','warning','error','pending'])node.classList.remove('is-'+name,name);
  node.classList.toggle('dl-toast',Boolean(text)&&floating);
  if(!text){restoreFeedback(node);return;}
  if(floating)moveFeedback(node,feedbackAnchor(node));
  else restoreFeedback(node);
  node.classList.add('is-'+tone,'dl-feedback');
  const content=node.ownerDocument.createElement('span');content.className='dl-feedback-text';content.textContent=floating ? String(text).trimEnd().replace(/[。！？；，、：…!?;,. :]+$/u,'') : text;node.append(content);
  const dismiss=()=>{clearTimeout(timers.get(node));timers.delete(node);restoreFeedback(node);node.hidden=true;node.replaceChildren();onDismiss?.();};
  if(dismissible){
    const close=node.ownerDocument.createElement('button');close.type='button';close.className='dl-feedback-close';close.setAttribute('aria-label','关闭提示');close.textContent='×';
    close.addEventListener('click',dismiss);node.append(close);
  }
  if(transient)timers.set(node,setTimeout(dismiss,2000));
}
