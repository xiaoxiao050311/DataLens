// Preserve native select values, validation and events; render a shared accessible menu.
let serial=0, current=null;
const enhanced=new WeakMap();
function closeMenu(restore=false){
  if(!current)return;
  const {button,menu}=current;current=null;
  button.setAttribute('aria-expanded','false');
  delete button.dataset.menuPlacement;
  button.removeAttribute('aria-activedescendant');button.removeAttribute('aria-controls');
  if(typeof menu.hidePopover==='function'&&menu.matches(':popover-open'))menu.hidePopover();
  menu.remove();
  if(restore&&button.isConnected&&!button.disabled)button.focus();
}
function enabled(opt){return !opt.disabled&&!opt.closest('optgroup')?.disabled&&!opt.hidden;}
function enhance(select){
  if(select.multiple||select.size>1||!select.isConnected)return;
  const existing=enhanced.get(select);
  if(existing){existing.connect();return;}
  const label=select.getAttribute('aria-label')||Array.from(select.labels||[]).map(l=>l.textContent.trim()).join(' ')||'选择';
  const wrapper=document.createElement('span');wrapper.className='dl-select';
  const button=document.createElement('button');button.type='button';button.className='dl-select-trigger';
  button.setAttribute('role','combobox');button.setAttribute('aria-haspopup','listbox');button.setAttribute('aria-expanded','false');button.setAttribute('aria-label',label);
  const value=document.createElement('span');value.className='dl-select-value';
  const arrow=document.createElement('span');arrow.className='dl-select-chevron';arrow.setAttribute('aria-hidden','true');
  button.append(value,arrow);select.before(wrapper);wrapper.append(select,button);
  select.tabIndex=-1;select.setAttribute('aria-hidden','true');
  function sync(){
    const option=select.selectedOptions[0];
    const text=option?.textContent||'请选择';
    if(value.textContent!==text)value.textContent=text;
    if(button.disabled!==select.disabled)button.disabled=select.disabled;
    const detail=select.dataset.selectPresentation==='model' ? option?.title : '';
    if(detail)button.setAttribute('aria-description',detail);else button.removeAttribute('aria-description');
    if(detail||select.title)button.title=detail||select.title;else button.removeAttribute('title');
    if(select.disabled&&current?.button===button)closeMenu();
  }
  function pick(index){
    const opt=select.options[index];if(!opt||!enabled(opt)||select.disabled)return;
    const changed=select.selectedIndex!==index;select.selectedIndex=index;closeMenu(true);
    if(changed){select.dispatchEvent(new Event('input',{bubbles:true}));select.dispatchEvent(new Event('change',{bubbles:true}));}
    sync();
  }
  function highlight(index){
    if(!current||current.button!==button)return;
    const item=current.items.find(x=>x.index===index&&x.enabled);if(!item)return;
    current.index=index;
    for(const x of current.items)x.node.classList.toggle('is-highlighted',x.index===index);
    button.setAttribute('aria-activedescendant',item.node.id);
    const menu=current.menu,top=item.node.offsetTop;
    if(top<menu.scrollTop)menu.scrollTop=top;
    if(top+item.node.offsetHeight>menu.scrollTop+menu.clientHeight)menu.scrollTop=top+item.node.offsetHeight-menu.clientHeight;
  }
  function openMenu(){
    if(select.disabled||select.hidden||!button.getClientRects().length)return;
    closeMenu();
    const menu=document.createElement('div');menu.className='dl-select-menu';menu.id='dl-select-options-'+(++serial);menu.setAttribute('role','listbox');menu.setAttribute('aria-label',label);
    const modelMenu=select.dataset.selectPresentation==='model';
    if(modelMenu)menu.classList.add('dl-select-model-menu');
    const items=[];
    for(const [index,opt] of Array.from(select.options).entries()){
      if(opt.hidden)continue;
      const node=document.createElement('div');node.className='dl-select-option';node.id=menu.id+'-'+index;node.setAttribute('role','option');node.setAttribute('aria-selected',String(opt.selected));
      const active=enabled(opt);node.setAttribute('aria-disabled',String(!active));
      const text=document.createElement('span');
      if(modelMenu){
        text.className='dl-select-option-label';
        const primary=document.createElement('span');primary.className='dl-select-option-primary';primary.textContent=opt.textContent;text.append(primary);
        if(opt.dataset.secondaryLabel){
          const secondary=document.createElement('span');secondary.className='dl-select-option-secondary';secondary.textContent=opt.dataset.secondaryLabel;text.append(secondary);
        }
        if(opt.title){node.title=opt.title;node.setAttribute('aria-label',opt.title);}
      }else text.textContent=opt.textContent;
      node.append(text);
      if(opt.selected){const mark=document.createElement('span');mark.className='dl-select-check';mark.textContent='✓';mark.setAttribute('aria-hidden','true');node.append(mark);}
      node.addEventListener('pointerdown',event=>{if(event.pointerType==='mouse')event.preventDefault();});
      node.addEventListener('click',event=>{event.stopPropagation();pick(index);});
      menu.append(node);items.push({index,node,enabled:active});
    }
    if(!items.length)return;
    const popover=typeof menu.showPopover==='function';if(popover)menu.setAttribute('popover','manual');
    (select.closest('dialog')||document.body).append(menu);if(popover)menu.showPopover();
    const rect=button.getBoundingClientRect(),viewport=window.visualViewport;
    const leftEdge=(viewport?.offsetLeft||0)+8, topEdge=(viewport?.offsetTop||0)+8;
    const rightEdge=(viewport?.offsetLeft||0)+(viewport?.width||innerWidth)-8;
    const bottomEdge=(viewport?.offsetTop||0)+(viewport?.height||innerHeight)-8;
    const width=Math.max(0,Math.min(rightEdge-leftEdge,Math.max(rect.width,modelMenu?280:180)));
    const below=bottomEdge-rect.bottom-5,above=rect.top-topEdge-5,upward=below<160&&above>below;
    const available=Math.max(0,upward?above:below);
    // Extremely short visual viewports use a bounded overlay instead of a clipped menu.
    const overlay=available<48;
    const maxHeight=Math.max(0,Math.min(280,overlay?bottomEdge-topEdge:available));
    Object.assign(menu.style,{width:width+'px',left:Math.max(leftEdge,Math.min(rect.left,rightEdge-width))+'px',maxHeight:maxHeight+'px',bottom:'auto'});
    menu.style.top=(overlay?topEdge:upward?Math.max(topEdge,rect.top-5-menu.offsetHeight):Math.max(topEdge,rect.bottom+5))+'px';
    menu.dataset.placement=overlay?'overlay':upward?'above':'below';
    button.dataset.menuPlacement=menu.dataset.placement;
    current={button,menu,items,index:-1};
    button.setAttribute('aria-expanded','true');button.setAttribute('aria-controls',menu.id);
    highlight(items.find(x=>x.enabled&&x.index===select.selectedIndex)?.index??items.find(x=>x.enabled)?.index);
  }
  button.addEventListener('click',event=>{event.preventDefault();event.stopPropagation();if(current?.button===button)closeMenu();else openMenu();});
  button.addEventListener('keydown',event=>{
    const open=current?.button===button;
    if(event.key==='Escape'&&open){event.preventDefault();event.stopPropagation();closeMenu(true);return;}
    if(event.key==='Tab'){if(open)closeMenu();return;}
    if(['ArrowDown','ArrowUp','Home','End','Enter',' '].includes(event.key)){
      event.preventDefault();if(!open){openMenu();return;}
      if(event.key==='Enter'||event.key===' '){pick(current.index);return;}
      const items=current.items.filter(x=>x.enabled);if(!items.length)return;
      const i=items.findIndex(x=>x.index===current.index);
      const next=event.key==='Home'?0:event.key==='End'?items.length-1:Math.max(0,Math.min(items.length-1,i+(event.key==='ArrowDown'?1:-1)));
      highlight(items[next].index);
    }else if(event.key.length===1&&!event.ctrlKey&&!event.metaKey&&!event.altKey){
      if(!open)openMenu();if(current?.button!==button)return;
      const match=current.items.find(x=>x.enabled&&select.options[x.index].textContent.trim().toLowerCase().startsWith(event.key.toLowerCase()));
      if(match){event.preventDefault();highlight(match.index);}
    }
  });
  select.addEventListener('focus',()=>{if(!button.disabled)button.focus();});
  select.addEventListener('input',sync);select.addEventListener('change',sync);
  select.addEventListener('invalid',()=>{button.focus();});
  for(const prop of ['value','selectedIndex']){
    const native=Object.getOwnPropertyDescriptor(HTMLSelectElement.prototype,prop);
    if(native?.get&&native?.set)Object.defineProperty(select,prop,{configurable:true,get(){return native.get.call(this);},set(v){native.set.call(this,v);sync();}});
  }
  const observer=new MutationObserver(()=>{sync();if(current?.button===button)closeMenu();});
  let observing=false;
  enhanced.set(select,{connect(){if(!observing){observer.observe(select,{attributes:true,childList:true,subtree:true,characterData:true});observing=true;sync();}},disconnect(){observer.disconnect();observing=false;}});
  enhanced.get(select).connect();
  sync();if(document.activeElement===select&&!button.disabled)button.focus();
}
function scan(root){
  if(root.nodeType!==1&&root.nodeType!==9)return;
  if(root.matches?.('select'))enhance(root);
  root.querySelectorAll?.('select').forEach(enhance);
}
function init(){
  scan(document);
  new MutationObserver(records=>{
    for(const record of records)for(const node of record.removedNodes){
      if(node.nodeType!==1)continue;
      for(const item of [...(node.matches?.('select')?[node]:[]),...node.querySelectorAll('select')])if(!item.isConnected)enhanced.get(item)?.disconnect();
    }
    for(const record of records)for(const node of record.addedNodes)scan(node);
    if(current&&(!current.button.isConnected||!current.button.getClientRects().length))closeMenu();
  }).observe(document.body,{childList:true,subtree:true});
  document.addEventListener('pointerdown',e=>{if(current&&!current.button.contains(e.target)&&!current.menu.contains(e.target))closeMenu();},true);
  document.addEventListener('focusin',e=>{if(current&&!current.button.contains(e.target)&&!current.menu.contains(e.target))closeMenu();});
  window.addEventListener('resize',()=>closeMenu());
  window.visualViewport?.addEventListener('resize',()=>closeMenu());
  window.visualViewport?.addEventListener('scroll',()=>closeMenu());
  document.addEventListener('scroll',e=>{if(current&&!current.menu.contains(e.target))closeMenu();},true);
}
if(document.readyState==='loading')document.addEventListener('DOMContentLoaded',init,{once:true});else init();
