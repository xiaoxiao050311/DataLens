const {test} = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const source = fs.readFileSync(path.join(__dirname, '../src/sql_agent/static/js/core/spa-page-scope.js'), 'utf8');
const mod = import('data:text/javascript;base64,' + Buffer.from(source).toString('base64'));
function setup() {
  const doc = new EventTarget(), main = {id:'main'}, dialog = {id:'dialog'}, item = {id:'same'}, other = {id:'same'};
  const root = (node, children) => Object.assign(node, {
    matches: selector => selector === '#' + node.id,
    contains: node => children.includes(node),
    querySelectorAll: selector => children.filter(n => selector === '#' + n.id),
  });
  root(main,[item]); root(dialog,[]);
  let open = null, timerId = 0;
  const timers = new Map();
  const win = {CSS:{escape: x=>x}, setInterval(fn) {timers.set(++timerId,fn);return timerId;}, clearInterval(id){timers.delete(id);}};
  doc.defaultView = win; doc.querySelector = () => open; doc.querySelectorAll = () => [other];
  doc.createElement = tag => ({tag});
  return {doc,win,main,dialog,item,other,timers,view:{main,dialogs:[dialog]}, setOpen: value=>{open=value;}};
}
test('scoped lookups use page roots, not other pages or shell',async()=>{
  const {createPageScope}=await mod, h=setup(), scope=createPageScope(h);
  assert.equal(scope.document.getElementById('same'),h.item);
  assert.equal(scope.document.getElementById('dialog'),h.dialog);
  assert.equal(scope.document.getElementById('sidebar'),null);
  scope.destroy();
});
test('listeners pause and resume without duplication; destroy removes them',async()=>{
  const {createPageScope}=await mod,h=setup(),scope=createPageScope(h);let n=0;
  scope.document.addEventListener('test',()=>n++);
  h.doc.dispatchEvent(new Event('test')); scope.deactivate();h.doc.dispatchEvent(new Event('test'));
  scope.activate();scope.activate();h.doc.dispatchEvent(new Event('test'));
  scope.destroy();h.doc.dispatchEvent(new Event('test'));assert.equal(n,2);
});
test('intervals pause, resume and clear',async()=>{
  const {createPageScope}=await mod,h=setup(),scope=createPageScope(h);let n=0;
  const id=scope.setInterval(()=>n++,100);assert.equal(h.timers.size,1);
  for(const fn of h.timers.values())fn();scope.deactivate();assert.equal(h.timers.size,0);
  scope.activate();assert.equal(h.timers.size,1);for(const fn of h.timers.values())fn();
  scope.clearInterval(id);assert.equal(h.timers.size,0);scope.destroy();assert.equal(n,2);
});
test('destroy aborts reads and rejects late results',async()=>{
  const {createPageScope}=await mod,h=setup(),scope=createPageScope(h);let signal,release;
  const p=scope.run(opts=>{signal=opts.signal;return new Promise(resolve=>release=resolve);});
  scope.destroy();assert.equal(signal.aborted,true);release('stale');await assert.rejects(p,{name:'AbortError'});
  await assert.rejects(scope.run(()=>assert.fail('should not run')),{name:'AbortError'});
});
test('writes counted, never cancelled by read abort signal',async()=>{
  const {createPageScope}=await mod,h=setup(),scope=createPageScope(h);let release;
  const p=scope.run(opts=>{assert.equal(opts.signal,undefined);return new Promise(resolve=>release=resolve);},'PUT');
  assert.equal(scope.pendingWrites,1);release('ok');assert.equal(await p,'ok');assert.equal(scope.pendingWrites,0);scope.destroy();
});
test('guard rejects busy, modal and denied draft; approval invalidates on edits',async()=>{
  const {createPageScope,createLeaveGuard}=await mod,h=setup(),scope=createPageScope(h);
  let busy=false,dirty=true,allow=false;
  const guard=createLeaveGuard({scope,busy:()=>busy,dirty:()=>dirty,confirm:async()=>allow});
  assert.equal(await guard.canLeave(),false);allow=true;busy=true;assert.equal(await guard.canLeave(),false);
  busy=false;h.setOpen({});assert.equal(await guard.canLeave(),false);h.setOpen(null);
  assert.equal(await guard.canLeave(),true);assert.equal(guard.canDeactivate(),true);
  const event=new Event('input');Object.defineProperty(event,'target',{value:h.item});h.doc.dispatchEvent(event);
  assert.equal(guard.canDeactivate(),false);dirty=false;assert.equal(guard.canDeactivate(),true);scope.destroy();
});

test('write guard remains locked until asynchronous response body is parsed',async()=>{
  const {createPageScope,createLeaveGuard}=await mod,h=setup(),scope=createPageScope(h);
  let releaseBody, headersReceived=false;
  const guard=createLeaveGuard({scope});
  const result=scope.run(async()=>{
    headersReceived=true;
    return await new Promise(resolve=>releaseBody=resolve);
  },'POST');
  assert.equal(headersReceived,true);
  assert.equal(scope.pendingWrites,1);
  assert.equal(await guard.canLeave(),false);
  assert.equal(guard.canDeactivate(),false);
  releaseBody({ok:true});
  assert.deepEqual(await result,{ok:true});
  assert.equal(scope.pendingWrites,0);
  assert.equal(await guard.canLeave(),true);
  scope.destroy();
});

test('settings host dialog does not block its own leave guard but nested dialogs do',async()=>{
  const {createPageScope,createLeaveGuard}=await mod,h=setup(),host={id:'settings-modal'};
  h.view.hostDialog=host;
  let dialogs=[host];
  h.doc.querySelectorAll=()=>dialogs;
  const scope=createPageScope(h),guard=createLeaveGuard({scope});
  assert.equal(await guard.canLeave(),true);
  assert.equal(guard.canDeactivate(),true);
  dialogs=[host,h.dialog];
  assert.equal(await guard.canLeave(),false);
  assert.equal(guard.canDeactivate(),false);
  dialogs=[host];
  assert.equal(await guard.canLeave(),true);
  scope.destroy();
});
