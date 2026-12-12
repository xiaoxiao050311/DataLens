// Short feedback uses a shared floating toast; actionable errors and progress remain inline.
const timers=new WeakMap();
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
  if(!text)return;
  node.classList.add('is-'+tone,'dl-feedback');
  const content=node.ownerDocument.createElement('span');content.className='dl-feedback-text';content.textContent=floating ? String(text).trimEnd().replace(/[。！？；，、：…!?;,. :]+$/u,'') : text;node.append(content);
  const dismiss=()=>{clearTimeout(timers.get(node));timers.delete(node);node.hidden=true;node.replaceChildren();onDismiss?.();};
  if(dismissible){
    const close=node.ownerDocument.createElement('button');close.type='button';close.className='dl-feedback-close';close.setAttribute('aria-label','关闭提示');close.textContent='×';
    close.addEventListener('click',dismiss);node.append(close);
  }
  if(transient)timers.set(node,setTimeout(dismiss,2000));
}
