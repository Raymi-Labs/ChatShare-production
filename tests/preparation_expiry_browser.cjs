const fs=require('node:fs'),path=require('node:path'),os=require('node:os'),assert=require('node:assert/strict');
const {launchBackgroundBrowser}=require(path.join(os.homedir(),'.codex/skills/playwright-skill/lib/background-browser.cjs'));
const delay=ms=>new Promise(r=>setTimeout(r,ms));
async function until(fn,page){for(let i=0;i<100;i++){if(page)await page.clock.runFor(10);if(await fn())return;await delay(20);}throw Error('Browser condition not reached');}
(async()=>{const browser=await launchBackgroundBrowser();try{
 for(const mode of (process.env.INIT_MODES || 'late-consumer,expired-result,failed-response,inflight-timeout,cancelled-caller,concurrent-consumers').split(',')){
  const c=await browser.newContext(),p=await c.newPage();p.on('pageerror',e=>console.error(e.message));
  await c.addInitScript(()=>Object.defineProperty(document,'prerendering',{value:true}));
  const calls={models:0,init:0};let release;const gate=new Promise(r=>release=r);
  await p.route('https://plus.chatshare.test/**',async route=>{
   const url=new URL(route.request().url());if(url.pathname==='/')return route.fulfill({contentType:'text/html; charset=utf-8',body:fs.readFileSync(process.argv[2],'utf8')});
   const name=url.pathname.endsWith('/init')?'init':'models',first=++calls[name]===1;
   if(first)await gate;
   await route.fulfill({json:first&&mode==='failed-response'?{}:name==='init'?{default_model_slug:'current'}:{models:[{slug:'current'}]}}).catch(()=>{});
  });
  await p.goto('https://plus.chatshare.test/');await until(()=>calls.models===1&&calls.init===1);
  if(mode==='cancelled-caller'){
   await p.evaluate(async()=>{const ctrl=new AbortController();const request=fetch('/backend-api/models?iim=false&is_gizmo=false&supports_model_picker_upgrade_presets=true',{signal:ctrl.signal}).catch(()=>{});setTimeout(()=>ctrl.abort(),50);await request;});
  }
  await delay(mode==='inflight-timeout'?16000:['late-consumer','expired-result'].includes(mode)?6000:100);release();
  if(['late-consumer','expired-result'].includes(mode)){
   await until(()=>p.evaluate(()=>performance.getEntriesByName('chatshare-early-init-end').length&&performance.getEntriesByName('chatshare-early-models-end').length));
   await delay(mode==='expired-result'?16000:10000);
  }else await delay(100);
  await p.evaluate(async mode=>{
   const body={requested_default_model:null,conversation_id:null,timezone:Intl.DateTimeFormat().resolvedOptions().timeZone,timezone_offset_min:new Date().getTimezoneOffset(),conversation_origin:null};
   await(await fetch('/backend-api/models?iim=false&is_gizmo=false&supports_model_picker_upgrade_presets=true')).json();
   const init=()=>fetch('/backend-api/conversation/init',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(body)}).then(r=>r.json());
   await Promise.all(mode==='concurrent-consumers'?[init(),init()]:[init()]);
  },mode);
  assert.equal(calls.models,['late-consumer','concurrent-consumers'].includes(mode)?1:2,mode);
  assert.equal(calls.init,['late-consumer','cancelled-caller'].includes(mode)?1:2,mode);
  if(mode==='late-consumer'){
   await p.evaluate(()=>fetch('/backend-api/models?iim=false&is_gizmo=false&supports_model_picker_upgrade_presets=true'));
   assert.equal(calls.models,2,'Success is consumed at most once');
  }
  console.log('PASS '+mode);await c.close();
 }
}finally{await browser.close();}})().catch(e=>{console.error(e);process.exitCode=1;});
