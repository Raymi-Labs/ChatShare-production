/** A/B replay: alternate baseline/candidate in the same run, every request throttled. */
const fs=require('fs'),path=require('path'),os=require('os');
const {performance:clock}=require('perf_hooks');
const {launchBackgroundBrowser}=require(path.join(os.homedir(),'.codex/skills/playwright-skill/lib/background-browser.cjs'));
const WIDTH=Number(process.env.PERF_WIDTH||390);
const N=Number(process.env.PERF_N||10),CPU=Number(process.env.PERF_CPU||1),LATENCY=Number(process.env.PERF_LATENCY||20);
const cases=(process.env.PERF_CASES||'home,dashboard,free,plus,pro').split(',');
const OUT=process.env.PERF_OUT||'perf/artifacts/paired.json';
const START=Number(process.env.PERF_START||0),samples=START?JSON.parse(fs.readFileSync(OUT)).samples.filter(s=>s.i<START):[];
const save=()=>fs.writeFileSync(OUT,JSON.stringify({profile:{CPU,LATENCY,downMbps:4,upMbps:3,width:WIDTH,coldContext:true,fixtureReplay:true},samples},null,2),{mode:0o600});
(async()=>{let browser=await launchBackgroundBrowser();
try{
 for(let i=START;i<N;i++)for(const kind of cases)for(const variant of ['baseline','candidate']){
  const port=variant==='baseline'?8870:8871,site='http://127.0.0.1:'+port;
  const context=await browser.newContext({viewport:{width:WIDTH,height:844},isMobile:WIDTH<600,hasTouch:WIDTH<600});
  await context.routeWebSocket(/.*/,socket=>socket.close());
  await context.route(/^https?:/,route=>new URL(route.request().url()).hostname==='127.0.0.1'?route.continue():route.abort('blockedbyclient'));
  await context.addCookies([{name:'perf_case',value:kind,url:site}]);
  await context.addInitScript(()=>{window.__perf={longtasks:[],lcp:0};
   new PerformanceObserver(l=>l.getEntries().forEach(e=>window.__perf.longtasks.push(e.duration))).observe({type:'longtask',buffered:true});
   new PerformanceObserver(l=>l.getEntries().forEach(e=>window.__perf.lcp=e.startTime)).observe({type:'largest-contentful-paint',buffered:true});});
  const page=await context.newPage();page.setDefaultTimeout(45000);const errors=[],missing=[],network=[];
  page.on('pageerror',e=>errors.push(e.message));
  page.on('response',r=>{if(r.status()>=400)missing.push({path:new URL(r.url()).pathname,status:r.status()});});
  const cdp=await context.newCDPSession(page);await cdp.send('Network.enable');
  await cdp.send('Network.emulateNetworkConditions',{offline:false,latency:LATENCY,downloadThroughput:4e6/8,uploadThroughput:3e6/8,connectionType:'cellular4g'});
  await cdp.send('Emulation.setCPUThrottlingRate',{rate:CPU});
  cdp.on('Network.loadingFinished',e=>network.push(e.encodedDataLength));
  const sample={kind,variant,i,ok:false};let t=clock.now();
  try{
   await page.goto(site+(kind==='dashboard'?'/dashboard':'/'),{waitUntil:'domcontentloaded',timeout:45000});
   if(['home','dashboard'].includes(kind)){
    await page.locator('main h1').waitFor();
    await page.waitForFunction(()=>[...document.styleSheets].some(s=>s.href?.includes('/website-assets/theme-')));
    if(kind==='dashboard')await page.locator('[data-chat-entry]').first().waitFor();
   }else{
    await page.locator('#prompt-textarea').waitFor();
    await page.waitForFunction(()=>performance.getEntriesByName('chatshare-composer-ready').length>0);
    await page.locator('#prompt-textarea').fill('测速草稿，不发送');
    await page.waitForFunction(()=>{const b=document.querySelector('[data-testid="send-button"]');const icon=b?.querySelector('use,path');return b&&!b.disabled&&icon&&icon.getBBox().width>0;});
   }
   sample.ms=Math.round(clock.now()-t);sample.ok=true;
  }catch(e){sample.ms=Math.round(clock.now()-t);sample.error=e.message.split('\n')[0];}
  sample.metrics=await page.evaluate(()=>({nav:performance.getEntriesByType('navigation').map(n=>({ttfb:n.responseStart,dom:n.domContentLoadedEventEnd})),marks:performance.getEntriesByType('mark').filter(e=>e.name.startsWith('chatshare')).map(e=>({name:e.name,start:e.startTime})),...window.__perf}));
  sample.bytes=network.reduce((a,b)=>a+b,0);sample.requests=network.length;sample.errors=errors;sample.missing=missing;
  if(i===0){await page.waitForTimeout(700);await page.screenshot({animations:'disabled',path:OUT.replace('.json','')+'-'+kind+'-'+variant+'.png'});sample.content=await page.locator('body').innerText();}
  samples.push(sample);save();console.log(JSON.stringify({kind,variant,i,ok:sample.ok,ms:sample.ms,bytes:sample.bytes,missing:missing.length,errors:errors.length}));
  await context.close();
  if(kind===cases.at(-1)&&variant==='candidate'&&i<N-1){await browser.close();browser=await launchBackgroundBrowser();}
 }
}finally{save();await browser.close();}
})().catch(e=>{console.error(e.message);process.exitCode=1;});
