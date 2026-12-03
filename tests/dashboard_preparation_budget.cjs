const fs=require('node:fs'),path=require('node:path'),os=require('node:os'),assert=require('node:assert/strict');
const {launchBackgroundBrowser}=require(path.join(os.homedir(),'.codex/skills/playwright-skill/lib/background-browser.cjs'));
(async()=>{const browser=await launchBackgroundBrowser();try{
 for(const mode of ['normal','save-data','slow-network','3g']){
  const c=await browser.newContext({viewport:{width:390,height:844},isMobile:true,hasTouch:true}),p=await c.newPage();
  await c.addInitScript(mode=>{Object.defineProperty(navigator,'connection',{value:{saveData:mode==='save-data',effectiveType:mode==='slow-network'?'2g':mode==='3g'?'3g':'4g'}});},mode);
  const prepared=[];let entries=0;
  const script=fs.readFileSync(path.join(__dirname,'../templates/chat_preparation.js'),'utf8');
  await p.route('https://**/*',async route=>{
   const u=new URL(route.request().url());
   if(u.pathname.startsWith('/chat/prepare/')){
    prepared.push(u.pathname);const tier=u.pathname.endsWith('free')?'free':u.pathname.endsWith('paid-pro')?'pro':'plus';
    return route.fulfill({json:{assets:[`https://evil.test/assets/no.js`,`https://${tier}.chatshare.test/assets/no.js?secret=x`,...Array.from({length:256},(_,i)=>`https://${tier}.chatshare.test/assets/${i}.js`)]}});
   }
   if(u.pathname.startsWith('/chat/enter/')){entries++;return route.fulfill({body:'entered'});}
   await route.fulfill({contentType:'text/html; charset=utf-8',body:`<body data-navigation-session="A"><main>${['paid-pro','promotion-plus','trial','free'].map(id=>`<a data-chat-entry href="/chat/enter/${id}">${id}</a>`).join('')}</main><script>${script}</script><script>window.hints=[];window.maxActive=0;new MutationObserver(ms=>ms.forEach(m=>m.addedNodes.forEach(n=>{if(n.rel==='prefetch'){hints.push(n.href);maxActive=Math.max(maxActive,document.querySelectorAll('link[rel=prefetch]').length);setTimeout(function finish(){if(document.querySelectorAll('link[rel=prefetch]').length<6&&hints.length<6)return setTimeout(finish,10);n.dispatchEvent(new Event('load'));},10);}}))).observe(document.head,{childList:true});ChatsharePreparation.refresh(document.querySelector('main'));</script></body>`});
  });
  await p.goto('https://chatshare.test/dashboard');
  if(mode==='save-data'){
   await p.waitForTimeout(700);await p.getByRole('link',{name:'free',exact:true}).focus();assert.equal(prepared.length,0);assert.deepEqual(await p.evaluate(()=>hints),[]);
  }else{
   await p.waitForFunction(()=>hints.length>=96);
   assert.equal(new Set(prepared).size,4,'Every eligible route must be prepared, including trial and benefits');
   await p.getByRole('link',{name:'promotion-plus',exact:true}).focus();
   await p.waitForFunction(()=>hints.length===128);
   await p.evaluate(()=>ChatsharePreparation.refresh(document.querySelector('main')));await p.waitForFunction(()=>new Set(hints.slice(0,24).map(u=>new URL(u).hostname)).size===3,{timeout:5000});
   const proof=await p.evaluate(()=>({hints,maxActive}));assert.equal(proof.hints.length,128);assert.equal(new Set(proof.hints).size,128);assert.equal(new Set(proof.hints.slice(0,24).map(u=>new URL(u).hostname)).size,3,'All available tiers must receive early bandwidth, not only the first card');assert(proof.maxActive<=6);assert(proof.hints.some(u=>u.startsWith('https://free.')));assert(proof.hints.every(u=>!u.includes('evil')&&!u.includes('?')));assert.equal(prepared.length,4);assert.equal(entries,0);
   await p.screenshot({path:process.env.PREPARATION_SCREENSHOT||'/tmp/chatshare-preparation-mobile.png'});
   await p.evaluate(()=>{document.body.dataset.navigationSession='B';ChatsharePreparation.refresh(document.querySelector('main'));});
   await p.waitForFunction(()=>hints.length>=224);assert.equal(prepared.length,8,'Identity change must not reuse the previous preparation');
  }
  console.log('PASS '+mode);await c.close();
 }
}finally{await browser.close();}})().catch(e=>{console.error(e);process.exitCode=1;});
