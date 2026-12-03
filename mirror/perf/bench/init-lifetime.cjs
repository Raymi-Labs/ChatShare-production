/** Paired, synthetic slow-bootstrap measurement through the real injected policy.
 * Documents are generated from baseline/candidate source. This is NOT a whole-site
 * speed estimate: the same 6s endpoint and 16s consumer delays isolate the defect.
 */
const fs=require('node:fs'),path=require('node:path'),os=require('node:os'),assert=require('node:assert/strict');
const {performance}=require('node:perf_hooks');
const {launchBackgroundBrowser}=require(path.join(os.homedir(),'.codex/skills/playwright-skill/lib/background-browser.cjs'));
const dir=process.env.INIT_FIXTURES,output=process.env.INIT_OUTPUT;
assert(dir&&output,'Set INIT_FIXTURES and INIT_OUTPUT to ignored local paths');
const n=Number(process.env.INIT_N||10),samples=[];
const delay=ms=>new Promise(r=>setTimeout(r,ms));
const save=()=>fs.writeFileSync(output,JSON.stringify({scope:'synthetic slow bootstrap, headful 390x844; not whole-site performance',samples},null,2));
(async()=>{let browser=await launchBackgroundBrowser();try{
 for(let i=0;i<n;i++)for(const variant of ['baseline','candidate']){
  const c=await browser.newContext({viewport:{width:390,height:844}}),p=await c.newPage();const calls={models:0,init:0};
  await c.addInitScript(()=>Object.defineProperty(document,'prerendering',{value:true}));
  await p.route('https://plus.chatshare.test/**',async route=>{
   const u=new URL(route.request().url());if(u.pathname==='/')return route.fulfill({contentType:'text/html; charset=utf-8',body:fs.readFileSync(path.join(dir,variant+'.html'),'utf8')});
   const kind=u.pathname.endsWith('/init')?'init':'models';calls[kind]++;await delay(6000);
   await route.fulfill({json:kind==='init'?{default_model_slug:'current'}:{models:[{slug:'current'}]}});
  });
  const t=performance.now();await p.goto('https://plus.chatshare.test/');await delay(16000);
  await p.evaluate(async()=>{
   const body={requested_default_model:null,conversation_id:null,timezone:Intl.DateTimeFormat().resolvedOptions().timeZone,timezone_offset_min:new Date().getTimezoneOffset(),conversation_origin:null};
   await Promise.all([
    fetch('/backend-api/models?iim=false&is_gizmo=false&supports_model_picker_upgrade_presets=true').then(r=>r.json()),
    fetch('/backend-api/conversation/init',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(body)}).then(r=>r.json())]);
  });
  const row={i,variant,ms:Math.round(performance.now()-t),...calls};samples.push(row);save();
  assert.equal(calls.models,variant==='baseline'?2:1);assert.equal(calls.init,variant==='baseline'?2:1);console.log(JSON.stringify(row));await c.close();
  if(variant==='candidate'&&i<n-1){await browser.close();browser=await launchBackgroundBrowser();}
 }
}finally{save();await browser.close();}})().catch(e=>{console.error(e);process.exitCode=1;});
