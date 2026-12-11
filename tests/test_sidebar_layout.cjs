const {test}=require('node:test');
const assert=require('node:assert/strict');
const fs=require('node:fs');
const path=require('node:path');
const source=fs.readFileSync(path.join(__dirname,'../src/sql_agent/static/js/core/layout-state.js'),'utf8');
const mod=import('data:text/javascript;base64,'+Buffer.from(source).toString('base64'));
test('sidebar widths clamp and preserve expanded size on collapse',async()=>{
  const m=await mod;
  assert.equal(m.SIDEBAR_EXPANDED_WIDTH,294);
  assert.deepEqual(m.sidebarDragState(179,334),{width:334,collapsed:true});
  assert.deepEqual(m.sidebarDragState(180,334),{width:220,collapsed:false});
  assert.deepEqual(m.sidebarDragState(600,334),{width:420,collapsed:false});
});
test('docked layout accounts for the selected sidebar width',async()=>{
  const {computeLayout}=await mod;
  const layout=(viewportWidth,desiredSidebarWidth)=>computeLayout({viewportWidth,desiredSidebarWidth,inspectorOpen:true,manualCollapsed:false});
  assert.equal(layout(1258,294).sidebarEffective,'expanded');
  assert.equal(layout(1257,294).sidebarEffective,'collapsed');
  assert.equal(layout(1200,220).sidebarEffective,'expanded');
  assert.equal(layout(1300,420).sidebarEffective,'collapsed');
  assert.equal(layout(390,420).sidebarEffective,'drawer');
});
