/** Cold-context background-headful benchmark. Never logs cookies or private payloads. */
const fs=require('node:fs'),path=require('node:path'),os=require('node:os');
const {performance:clock}=require('node:perf_hooks');
const {launchBackgroundBrowser}=require(path.join(os.homedir(),'.codex/skills/playwright-skill/lib/background-browser.cjs'));
const SITE=process.env.PERF_SITE||'https://chatshare.tv';
const OUT=path.resolve(process.env.PERF_OUT||'perf/artifacts/pilot.json');
const N=Number(process.env.PERF_N||1), CPU=Number(process.env.PERF_CPU||1), LATENCY=Number(process.env.PERF_LATENCY||20);
const WARM=process.env.PERF_WARM==='1';
const CASES=(process.env.PERF_CASES||'home,dashboard,free,plus,pro').split(',');
const samples=[];
fs.mkdirSync(path.dirname(OUT),{recursive:true,mode:0o700});
function save(){fs.writeFileSync(OUT,JSON.stringify({site:SITE,profile:{width:390,height:844,downMbps:4,upMbps:3,latency:LATENCY,cpu:CPU,coldContext:!WARM},samples},null,2),{mode:0o600});}
async function capture(context, kind){
 const jobs=[]; const dir=path.join(path.dirname(OUT),'capture',kind);fs.mkdirSync(dir,{recursive:true,mode:0o700});const index=[];
 context.on('response',response=>{jobs.push((async()=>{
  try{const req=response.request(),url=new URL(req.url());if(!url.hostname.endsWith('chatshare.tv'))return;
   const body=await response.body(), headers=await response.allHeaders();
   const file=String(index.length)+'.body';index.push({url:req.url(),method:req.method(),status:response.status(),type:headers['content-type']||'',headers:Object.fromEntries(['x-navigation-session','x-website-version'].filter(k=>headers[k]).map(k=>[k,headers[k]])),file});fs.writeFileSync(path.join(dir,file),body,{mode:0o600});
  }catch{} // Navigations can deliberately cancel speculative responses; omissions stay visible in replay.
 })());});
 return async()=>{await Promise.allSettled(jobs);fs.writeFileSync(path.join(dir,'index.json'),JSON.stringify(index),{mode:0o600});};
}
async function observe(context){await context.addInitScript(()=>{
  window.__perf={longtasks:[],lcp:0};
  new PerformanceObserver(list=>list.getEntries().forEach(e=>window.__perf.longtasks.push({start:e.startTime,duration:e.duration}))).observe({type:'longtask',buffered:true});
  new PerformanceObserver(list=>list.getEntries().forEach(e=>window.__perf.lcp=e.startTime)).observe({type:'largest-contentful-paint',buffered:true});
});}
async function siteReady(page){
 await page.locator('main h1').waitFor();
 await page.waitForFunction(()=>[...document.styleSheets].some(s=>s.href?.includes('/website-assets/theme-')) && document.querySelector('main').getBoundingClientRect().width>0);
}
(async()=>{const browser=await launchBackgroundBrowser();let state;
 try{
  if(CASES.some(x=>x!=='home')){
   const actor=JSON.parse(fs.readFileSync(path.join(os.homedir(),'.chatshare-ops/session-isolation/accounts.json'))).find(x=>x.label==='A');
   const context=await browser.newContext(); const page=await context.newPage();
   await page.goto(SITE+'/signin',{waitUntil:'domcontentloaded',timeout:60000});
   await page.locator('#email').fill(actor.email);await page.locator('#password').fill(actor.password);
   await page.getByRole('button',{name:'登录',exact:true}).click();await page.waitForURL('**/dashboard',{timeout:60000});
   state=await context.storageState();
   await context.close();
  }
  for(let i=0;i<N;i++) for(const kind of CASES){
   const context=await browser.newContext({viewport:{width:390,height:844},deviceScaleFactor:1,isMobile:true,hasTouch:true,storageState:kind==='home'?undefined:state});
   const finishCapture=process.env.PERF_CAPTURE==='1'?await capture(context,kind):null;
   await observe(context);const page=await context.newPage();page.setDefaultTimeout(90000);
   if(WARM){
    await page.goto(SITE+(kind==='home'?'/':'/dashboard'),{waitUntil:'domcontentloaded',timeout:90000});await siteReady(page);
    if(!['home','dashboard'].includes(kind)){
     await page.locator('a[href="/chat/enter/'+(kind==='free'?'free':'test:'+kind)+'"]').first().click();
     await page.locator('#prompt-textarea').waitFor();
     await page.waitForFunction(()=>performance.getEntriesByName('chatshare-composer-ready').length>0);
    }
   }
   const cdp=await context.newCDPSession(page);await cdp.send('Network.enable');
   await cdp.send('Network.emulateNetworkConditions',{offline:false,latency:LATENCY,downloadThroughput:4e6/8,uploadThroughput:3e6/8,connectionType:'cellular4g'});
   await cdp.send('Emulation.setCPUThrottlingRate',{rate:CPU});
   const network=new Map();let start;
   cdp.on('Network.requestWillBeSent',e=>network.set(e.requestId,{path:new URL(e.request.url).pathname,type:e.type,start:e.timestamp}));
   cdp.on('Network.responseReceived',e=>{const r=network.get(e.requestId);if(r)Object.assign(r,{status:e.response.status,mime:e.response.mimeType,cache:e.response.fromDiskCache||false,timing:e.response.timing});});
   cdp.on('Network.loadingFinished',e=>{const r=network.get(e.requestId);if(r)Object.assign(r,{bytes:e.encodedDataLength,end:e.timestamp});});
   cdp.on('Network.loadingFailed',e=>{const r=network.get(e.requestId);if(r)r.error=e.errorText;});
   const sample={kind,i,at:new Date().toISOString(),ok:false,pageErrors:[]};
   page.on('pageerror',e=>sample.pageErrors.push(e.message));
   try{
    if(['home','dashboard'].includes(kind)){
     start=clock.now();await page.goto(SITE+(kind==='home'?'/':'/dashboard'),{waitUntil:'domcontentloaded',timeout:90000});await siteReady(page);
     if(kind==='dashboard')await page.locator('[data-chat-entry]').first().waitFor();
    }else{
     await page.goto(SITE+'/dashboard',{waitUntil:'domcontentloaded',timeout:60000});await siteReady(page);
     const a=page.locator('a[href="/chat/enter/'+(kind==='free'?'free':'test:'+kind)+'"]').first();
     await a.waitFor();network.clear();start=clock.now();await a.click();
     await page.locator('#prompt-textarea').waitFor();
     await page.waitForFunction(()=>performance.getEntriesByName('chatshare-composer-ready').length>0);
     await page.locator('#prompt-textarea').fill('测速草稿，不发送');
     await page.getByTestId('send-button').waitFor();
     await page.waitForFunction(()=>{const b=document.querySelector('[data-testid="send-button"]');const icon=b?.querySelector('use,path');return b&&!b.disabled&&icon&&icon.getBBox().width>0;});
    }
    sample.ms=Math.round(clock.now()-start);sample.ok=true;
   }catch(e){sample.ms=Math.round(clock.now()-start);sample.error=e.message.split('\n')[0];}
   sample.metrics=await page.evaluate(()=>({lcp:window.__perf?.lcp,longtasks:window.__perf?.longtasks,nav:performance.getEntriesByType('navigation').map(n=>({ttfb:n.responseStart,dom:n.domContentLoadedEventEnd,load:n.loadEventEnd,bytes:n.transferSize,decoded:n.decodedBodySize})),resources:performance.getEntriesByType('resource').map(r=>({path:new URL(r.name).pathname,type:r.initiatorType,start:r.startTime,end:r.responseEnd,bytes:r.transferSize,decoded:r.decodedBodySize}))})).catch(()=>null);
   sample.network=[...network.values()];
   if(i===0)await page.screenshot({path:OUT.replace(/\.json$/,'')+'-'+kind+'.png'}).catch(()=>{});
   samples.push(sample);save();console.log(JSON.stringify({kind,i,ok:sample.ok,ms:sample.ms,error:sample.error,requests:sample.network.length,bytes:sample.network.reduce((s,r)=>s+(r.bytes||0),0)}));
   if(finishCapture)await page.waitForTimeout(2000);
   await context.close();
   if(finishCapture)await finishCapture();
  }
 }finally{save();await browser.close();}
})().catch(e=>{console.error(e.message);process.exitCode=1;});
