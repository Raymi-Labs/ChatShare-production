/** Background-headful live comparison; baseline server must predate bundled icons. */
const fs=require('node:fs'),path=require('node:path'),os=require('node:os');
const {performance}=require('node:perf_hooks');
const {launchBackgroundBrowser}=require(path.join(os.homedir(),'.codex/skills/playwright-skill/lib/background-browser.cjs'));
const out=process.env.ENTRY_OUT||'work/composer-icons-paired.json';
const storage=process.env.PERF_STORAGE_STATE;if(!storage)throw Error('PERF_STORAGE_STATE is required');
const policy=require('node:child_process').execFileSync('.venv/bin/python',['-c','from gateway.chat_ui_policy import _COMPOSER_ICONS; print(_COMPOSER_ICONS)'],{encoding:'utf8'});const result=fs.existsSync(out)?JSON.parse(fs.readFileSync(out,'utf8')):{started:new Date().toISOString(),samples:[]};
function save(){fs.writeFileSync(out,JSON.stringify(result,null,2),{mode:0o600});}
(async()=>{const browser=await launchBackgroundBrowser();try{
 for(let iteration=0;iteration<Number(process.env.PERF_N||10);iteration++)for(const variant of ['baseline','candidate'])for(const kind of (process.env.ENTRY_KINDS||'benefits-plus').split(',')){
  if(result.samples.some(s=>s.kind===kind&&s.variant===variant&&s.iteration===iteration&&s.ok))continue;
  const c=await browser.newContext({viewport:{width:390,height:844},isMobile:true,hasTouch:true,storageState:storage});
  if(variant==='candidate')await c.addInitScript({content:policy});const p=await c.newPage();p.setDefaultTimeout(120000);const rows=[],errors=[],net=new Map();let clicked;
  p.on('pageerror',e=>errors.push(e.message));
  const cd=await c.newCDPSession(p);await cd.send('Network.enable');cd.on('Network.requestWillBeSent',e=>net.set(e.requestId,{path:new URL(e.request.url).pathname,start:e.timestamp,type:e.type}));cd.on('Network.responseReceived',e=>{const v=net.get(e.requestId);if(v)Object.assign(v,{timing:e.response.timing,protocol:e.response.protocol,status:e.response.status,fromDiskCache:e.response.fromDiskCache,serverTiming:e.response.headers['server-timing']||e.response.headers['Server-Timing']});});cd.on('Network.loadingFinished',e=>{const v=net.get(e.requestId);if(v)Object.assign(v,{bytes:e.encodedDataLength,end:e.timestamp});});cd.on('Network.loadingFailed',e=>{const v=net.get(e.requestId);if(v)v.error=e.errorText;});
  p.on('response',r=>{const u=new URL(r.url());if(r.request().resourceType()==='document'||u.pathname.startsWith('/chat/')||u.pathname.includes('/models')||u.pathname.includes('/conversation/init')){
   const v={path:u.pathname,host:u.host,status:r.status(),msAfterClick:clicked?Math.round(performance.now()-clicked):null,serverTiming:r.headers()['server-timing']||'',timing:r.request().timing()};rows.push(v);
  }});
  const sample={kind,variant,iteration,ok:false};
  try{
   await p.goto('https://chatshare.tv/dashboard',{waitUntil:'domcontentloaded',timeout:120000});await p.locator('main h1').waitFor();
   sample.choices=await p.locator('a[data-chat-entry]').evaluateAll(els=>els.map(a=>({path:new URL(a.href).pathname,label:a.textContent.trim()})));
   let selector=kind==='benefits-plus'?'a[href="/chat/enter/promotion-plus"]':kind==='free'?'a[href="/chat/enter/free"]':'article[data-tier="pro"] a[data-chat-entry]';
   await p.locator(selector).first().waitFor();await p.waitForTimeout(1000);
   clicked=performance.now();await p.locator(selector).first().click();await p.locator('#prompt-textarea').waitFor();if(variant==='baseline'&&await p.evaluate(()=>!!window.__chatshareComposerIcons))throw Error('Baseline already includes candidate');sample.composerSeenMs=Math.round(performance.now()-clicked);
   await p.waitForFunction(()=>performance.getEntriesByName('chatshare-composer-ready').length>0);sample.readyMs=Math.round(performance.now()-clicked);
   await p.locator('#prompt-textarea').fill('诊断加载速度，不发送');await p.waitForFunction(()=>{const b=document.querySelector('[data-testid="send-button"]'),i=b?.querySelector('use,path');return b&&!b.disabled&&i&&i.getBBox().width>0;});sample.totalMs=Math.round(performance.now()-clicked);sample.ok=true;
   sample.resources=await p.evaluate(()=>performance.getEntriesByType('resource').map(r=>({path:new URL(r.name).pathname,start:r.startTime,fetch:r.fetchStart,request:r.requestStart,response:r.responseStart,end:r.responseEnd,size:r.transferSize,initiator:r.initiatorType})));sample.marks=await p.evaluate(()=>performance.getEntriesByType('mark').filter(x=>x.name.startsWith('chatshare')).map(x=>({name:x.name,at:x.startTime})));
  }catch(e){sample.error=e.message.split('\n')[0];sample.totalMs=clicked?Math.round(performance.now()-clicked):null;}
  sample.stages=rows;sample.pageErrors=errors;sample.network=[...net.values()];if(iteration===0)await p.screenshot({timeout:5000,path:out.replace('.json','-'+kind+'-'+variant+'.png')}).catch(()=>{});result.samples.push(sample);save();console.log(JSON.stringify({kind,variant,iteration,ok:sample.ok,composerSeenMs:sample.composerSeenMs,readyMs:sample.readyMs,totalMs:sample.totalMs,error:sample.error}));await c.close();
 }
}finally{save();await browser.close();}})().catch(e=>{console.error(e.message);process.exitCode=1});
