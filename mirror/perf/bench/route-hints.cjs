/** Live paired route-hint probe. State/output are private; use a pre-hint baseline server. */
const fs=require('node:fs'),path=require('node:path'),os=require('node:os');
const cp=require('node:child_process');
const {performance}=require('node:perf_hooks');
const {launchBackgroundBrowser}=require(path.join(os.homedir(),'.codex/skills/playwright-skill/lib/background-browser.cjs'));
const out=process.env.ENTRY_OUT||'work/route-hints-paired.json';const result=fs.existsSync(out)?JSON.parse(fs.readFileSync(out,'utf8')):{started:new Date().toISOString(),samples:[]};
function save(){fs.writeFileSync(out,JSON.stringify(result,null,2),{mode:0o600});}
(async()=>{const browser=await launchBackgroundBrowser();process.once('SIGINT',async()=>{result.interruptedAt=new Date().toISOString();save();await browser.close();process.exit(130);});try{
 for(let iteration=0;iteration<Number(process.env.PERF_N||10);iteration++)for(const variant of (process.env.PERF_VARIANTS||'baseline,candidate').split(','))for(const kind of (process.env.ENTRY_KINDS||'paid-pro,benefits-plus,free').split(',')){
  if((process.env.PERF_CACHE_STATES||'cold,warm').split(',').every(state=>result.samples.some(s=>s.iteration===iteration&&s.variant===variant&&s.kind===kind&&s.cacheState===state&&s.ok)))continue;
  const c=await browser.newContext({viewport:{width:390,height:844},isMobile:true,hasTouch:true,storageState:process.env.PERF_STORAGE_STATE});
  await c.addInitScript({content:cp.execFileSync('.venv/bin/python',['-c','from gateway.chat_ui_policy import _COMPOSER_ICONS; print(_COMPOSER_ICONS)'],{encoding:'utf8'})});
  await c.addInitScript(()=>{performance.setResourceTimingBufferSize(5000);window.__tasks=[];new PerformanceObserver(l=>window.__tasks.push(...l.getEntries().map(e=>({start:e.startTime,duration:e.duration})))).observe({type:'longtask',buffered:true});});const p=await c.newPage();p.setDefaultTimeout(120000);const rows=[],errors=[],net=new Map();let clicked,lastHtml='';
  p.on('pageerror',e=>errors.push(e.message));
  const cd=await c.newCDPSession(p);await cd.send('Network.enable'); if(process.env.PERF_WEAK==='1')await cd.send('Network.emulateNetworkConditions',{offline:false,latency:150,downloadThroughput:500000,uploadThroughput:125000});cd.on('Network.requestWillBeSent',e=>net.set(e.requestId,{host:new URL(e.request.url).hostname,path:new URL(e.request.url).pathname,start:e.timestamp,type:e.type,wallTime:e.wallTime,priority:e.request.initialPriority,initiator:{type:e.initiator.type,frames:e.initiator.stack?.callFrames?.map(f=>({url:f.url.split('?')[0],line:f.lineNumber}))}}));cd.on('Network.responseReceived',e=>{const v=net.get(e.requestId);if(v)Object.assign(v,{timing:e.response.timing,protocol:e.response.protocol,status:e.response.status,encoding:e.response.headers['content-encoding']||e.response.headers['Content-Encoding'],cacheControl:e.response.headers['cache-control'],mime:e.response.mimeType,fromDiskCache:e.response.fromDiskCache,serverTiming:e.response.headers['server-timing']||e.response.headers['Server-Timing']});});cd.on('Network.loadingFinished',e=>{const v=net.get(e.requestId);if(v)Object.assign(v,{bytes:e.encodedDataLength,end:e.timestamp});});cd.on('Network.loadingFailed',e=>{const v=net.get(e.requestId);if(v)v.error=e.errorText;});
  p.on('response',r=>{const u=new URL(r.url());if(r.request().resourceType()==='document'||u.pathname.startsWith('/chat/')||u.pathname.includes('/models')||u.pathname.includes('/conversation/init')){
   const v={path:u.pathname,host:u.host,status:r.status(),msAfterClick:clicked?Math.round(performance.now()-clicked):null,serverTiming:r.headers()['server-timing']||'',timing:r.request().timing()};rows.push(v);
  }});
  let sample;
  await cd.send('Fetch.enable',{patterns:[{resourceType:'Document',requestStage:'Response'},...(process.env.PERF_PREPARE==='1'?[{urlPattern:'https://chatshare.tv/website-assets/navigation-*',requestStage:'Response'},{urlPattern:'https://chatshare.tv/chat/prepare/*',requestStage:'Response'}]:[])]});
  cd.on('Fetch.requestPaused',async e=>{
   try {
    const headers=e.responseHeaders||[];
    const requested=new URL(e.request.url);
    if(process.env.PERF_PREPARE==='1'&&requested.hostname==='chatshare.tv'&&e.responseStatusCode===200&&(requested.pathname.startsWith('/website-assets/navigation-')||requested.pathname.startsWith('/chat/prepare/'))){
      const data=await cd.send('Fetch.getResponseBody',{requestId:e.requestId});let body=data.base64Encoded?Buffer.from(data.body,'base64').toString():data.body;
      if(variant==='candidate'){
        if(requested.pathname.startsWith('/website-assets/')){const old=cp.execFileSync('git',['show','1b88c22:templates/chat_preparation.js'],{encoding:'utf8'});if(!body.includes(old))throw Error('Preparation baseline mismatch');body=body.replace(old,fs.readFileSync('templates/chat_preparation.js','utf8'));}
        else {const data=JSON.parse(body);if(Array.isArray(data.assets)){const paths=data.assets.map(u=>new URL(u).pathname);const extra=JSON.parse(cp.execFileSync('.venv/bin/python',['-c','import sys,json; from gateway.chat_module_hints import chinese_dependencies; print(json.dumps(chinese_dependencies(json.loads(sys.stdin.read()))))'],{input:JSON.stringify(paths),encoding:'utf8'}));if(data.assets.length){const origin=new URL(data.assets[0]).origin;data.assets.push(...extra.map(x=>origin+x));}data.assets=[...new Set(data.assets)].sort((a,b)=>Number(!/\.(js|css)$/.test(a))-Number(!/\.(js|css)$/.test(b)));}body=JSON.stringify(data);}
      }
      await cd.send('Fetch.fulfillRequest',{requestId:e.requestId,responseCode:200,responseHeaders:headers.filter(h=>!['content-length','content-encoding'].includes(h.name.toLowerCase())),body:Buffer.from(body).toString('base64')});return;
    }

    if(!['plus.chatshare.tv','pro.chatshare.tv','free.chatshare.tv'].includes(new URL(e.request.url).hostname)||e.responseStatusCode!==200||!headers.some(h=>h.name.toLowerCase()==='content-type'&&h.value.includes('text/html'))){await cd.send('Fetch.continueRequest',{requestId:e.requestId});return;}
    const data=await cd.send('Fetch.getResponseBody',{requestId:e.requestId});
    let body=data.base64Encoded?Buffer.from(data.body,'base64').toString():data.body;lastHtml=body;
    if(body.includes('id="chatshare-route-hints"'))throw Error('Baseline server already includes route hints');
    const hint=cp.execFileSync('.venv/bin/python',['-c','import sys; from gateway.chat_module_hints import route_hints; print(route_hints(sys.stdin.read()))'],{input:body,encoding:'utf8'}).trim();sample.hintFound=!!hint;sample.localeHintFound=hint.startsWith('<link');sample.interceptedPath=new URL(e.request.url).pathname;
    if(variant==='candidate'||process.env.PERF_PREPARE==='1')body=body.replace(/<head\b[^>]*>/i,m=>m+hint);
    await cd.send('Fetch.fulfillRequest',{requestId:e.requestId,responseCode:200,responseHeaders:headers.filter(h=>!['content-length','content-encoding'].includes(h.name.toLowerCase())),body:Buffer.from(body).toString('base64')});
   }catch(error){sample.interceptionError=error.message;await cd.send('Fetch.continueRequest',{requestId:e.requestId}).catch(()=>{});}
  });
  for(const cacheState of (process.env.PERF_CACHE_STATES||'cold,warm').split(',')){
  sample={kind,ok:false,variant,iteration,cacheState,networkProfile:process.env.PERF_WEAK==='1'?'4Mbps down / 1Mbps up / 150ms CDP latency':'unthrottled'}; rows.length=0;errors.length=0;net.clear();clicked=undefined;lastHtml='';
  try{
   await p.goto('https://chatshare.tv/dashboard',{waitUntil:'domcontentloaded',timeout:120000});await p.locator('main h1').waitFor();
   sample.environment=await p.evaluate(()=>({visibility:document.visibilityState,connection:navigator.connection?{type:navigator.connection.effectiveType,rtt:navigator.connection.rtt,downlink:navigator.connection.downlink,saveData:navigator.connection.saveData}:null}));sample.choices=await p.locator('a[data-chat-entry]').evaluateAll(els=>els.map(a=>({path:new URL(a.href).pathname,label:a.textContent.trim()})));
   let selector=kind==='benefits-plus'?'a[href="/chat/enter/promotion-plus"]':kind==='free'?'a[href="/chat/enter/free"]':'article[data-tier="pro"] a[data-chat-entry]';
   await p.locator(selector).first().waitFor();await p.waitForTimeout(Number(process.env.PERF_DWELL_MS||1000));sample.dashboardDwellMs=Number(process.env.PERF_DWELL_MS||1000);sample.preparedNetwork=structuredClone([...net.values()]);
   clicked=performance.now();await p.locator(selector).first().click();await p.locator('#prompt-textarea').waitFor();sample.composerSeenMs=Math.round(performance.now()-clicked);
   await p.waitForFunction(()=>performance.getEntriesByName('chatshare-composer-ready').length>0);sample.readyMs=Math.round(performance.now()-clicked);
   await p.locator('#prompt-textarea').fill('诊断加载速度，不发送');await p.waitForFunction(()=>{const b=document.querySelector('[data-testid="send-button"]'),i=b?.querySelector('use,path');return b&&!b.disabled&&i&&i.getBBox().width>0;});sample.totalMs=Math.round(performance.now()-clicked);sample.ok=true;
   sample.startup=await p.evaluate(()=>({timeOrigin:performance.timeOrigin,tasks:window.__tasks,routes:Object.values(window.__reactRouterManifest?.routes||{}).map(r=>({id:r.id,parentId:r.parentId,module:r.module,imports:r.imports,css:r.css})),links:[...document.querySelectorAll('link[rel=modulepreload],link[rel=stylesheet]')].map(l=>({rel:l.rel,path:new URL(l.href).pathname}))}));sample.resources=await p.evaluate(()=>performance.getEntriesByType('resource').map(r=>({path:new URL(r.name).pathname,start:r.startTime,fetch:r.fetchStart,request:r.requestStart,response:r.responseStart,end:r.responseEnd,size:r.transferSize,encoded:r.encodedBodySize,decoded:r.decodedBodySize,initiator:r.initiatorType})));sample.marks=await p.evaluate(()=>performance.getEntriesByType('mark').filter(x=>x.name.startsWith('chatshare')).map(x=>({name:x.name,at:x.startTime})));
  }catch(e){sample.error=e.message.split('\n')[0];sample.totalMs=clicked?Math.round(performance.now()-clicked):null;fs.writeFileSync(out.replace('.json','-failed-'+iteration+'-'+variant+'-'+kind+'-'+cacheState+'.html'),lastHtml,{mode:0o600});sample.failureState=await p.evaluate(()=>({path:location.pathname,title:document.title,body:document.body.innerText.slice(0,1500),scripts:[...document.scripts].filter(s=>s.type==='module').map(s=>({src:s.src,converted:s.textContent.includes('routes/_conversation'),hints:s.id==='chatshare-route-hints'}))})).catch(()=>null);}
  sample.stages=structuredClone(rows);sample.pageErrors=[...errors];sample.network=structuredClone([...net.values()]);if(iteration===0||!sample.ok)await p.screenshot({timeout:5000,path:out.replace('.json','-'+kind+'-'+variant+'-'+cacheState+'.png')}).catch(()=>{});result.samples.push(sample);save();console.log(JSON.stringify({kind,variant,iteration,cacheState,ok:sample.ok,composerSeenMs:sample.composerSeenMs,readyMs:sample.readyMs,totalMs:sample.totalMs,error:sample.error,stages:rows.map(x=>({path:x.path,status:x.status,ms:x.msAfterClick,serverTiming:x.serverTiming}))}));await p.goto('about:blank');}
  await c.close();
 }
}finally{save();await browser.close();}})().catch(e=>{console.error(e.message);process.exitCode=1});
