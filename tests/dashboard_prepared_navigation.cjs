/** Prepared navigation preserves fallback links and never starts a login exchange. */
const fs=require('node:fs'),path=require('node:path'),os=require('node:os'),assert=require('node:assert/strict');
const {launchBackgroundBrowser}=require(path.join(os.homedir(),'.codex/skills/playwright-skill/lib/background-browser.cjs'));
(async()=>{const browser=await launchBackgroundBrowser();try{
 for(const mode of ['supported','unsupported','foreign','save-data']){
  const context=await browser.newContext(),page=await context.newPage();let entries=0,starts=0;const errors=[];page.on('pageerror',e=>errors.push(e.message));
  await context.addInitScript(mode=>{if(mode==='unsupported')HTMLScriptElement.supports=()=>false;if(mode==='save-data')Object.defineProperty(navigator,'connection',{value:{saveData:true}});},mode);
  const source=fs.readFileSync(path.join(__dirname,'../templates/chat_preparation.js'),'utf8');
  await page.route('https://**/*',async route=>{const url=new URL(route.request().url());
   if(url.pathname.startsWith('/chat/prepare/'))return route.fulfill({json:{assets:[],prepared_url:`https://${mode==='foreign'?'attacker.test':'plus.chatshare.test'}/chat/start?entitlement_id=trial&entry_proof=fixture&prepare_only=1`}});
   if(url.pathname==='/chat/start'){starts++;return route.fulfill({contentType:'text/html',body:'Existing session only'});}
   if(url.pathname.startsWith('/chat/enter/')){entries++;return route.fulfill({contentType:'text/html',body:'Normal entry'});}
   return route.fulfill({contentType:'text/html',body:`<body data-navigation-session="A"><main><button>Copy group</button><a data-chat-entry href="/chat/enter/trial">Chat</a></main><script>${source}</script><script>ChatsharePreparation.refresh(document.querySelector('main'))</script></body>`});
  });
  await page.goto('https://chatshare.test/dashboard');
  if(mode==='supported')await page.waitForFunction(()=>document.querySelector('script[type=speculationrules]'));
  else await page.waitForTimeout(800);
  await page.getByRole('button',{name:'Copy group'}).click();assert.deepEqual(errors,[]);
  assert.equal(await page.locator('a').getAttribute('href'),'/chat/enter/trial');
  assert.equal(entries,0);
  if(mode==='supported'){
   const rule=JSON.parse(await page.locator('script[type=speculationrules]').textContent());
   assert.equal(rule.prerender.length,1);assert(rule.prerender[0].urls[0].includes('prepare_only=1'));
   await page.evaluate(()=>{document.body.dataset.navigationSession='B';ChatsharePreparation.refresh(document.querySelector('main'));});
   assert.equal(await page.locator('script[type=speculationrules]').count(),0,'Identity change must remove old navigation');
   await page.waitForFunction(()=>document.querySelector('script[type=speculationrules]'));
  }else assert.equal(await page.locator('script[type=speculationrules]').count(),0);
  await page.getByRole('link',{name:'Chat',exact:true}).click();
  await page.waitForURL(mode==='supported'?'**/chat/start?**':'**/chat/enter/trial');
  assert.equal(entries,mode==='supported'?0:1);
  if(mode==='supported')assert(starts>=1);
  console.log('PASS prepared navigation '+mode);await context.close();
 }
}finally{await browser.close();}})().catch(e=>{console.error(e);process.exitCode=1;});
