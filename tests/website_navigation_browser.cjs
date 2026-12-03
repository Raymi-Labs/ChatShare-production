/** NAV1–5, real isolated website acceptance (never run against production).
 * QA_BASE_URL=http://127.0.0.1:PORT
 * QA_CREDENTIALS_FILE=/private/local-device.json ({password} + QA_EMAIL, {cookie_name,token}, or {cookies:[...]})
 * QA_OUTPUT_DIR=work/navigation-browser
 * PLAYWRIGHT_MODULE=/absolute/path/to/playwright
 * The final scenario signs this temporary device out. No purchases are made.
 */
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const {chromium} = require(process.env.PLAYWRIGHT_MODULE || 'playwright');
const base = new URL(process.env.QA_BASE_URL || 'http://127.0.0.1:8837');
assert(['127.0.0.1', 'localhost', '[::1]', 'chatshare.test'].includes(base.hostname), 'Isolated local host only');
const credentials = JSON.parse(fs.readFileSync(process.env.QA_CREDENTIALS_FILE, 'utf8'));
const output = process.env.QA_OUTPUT_DIR || 'work/navigation-browser';
fs.mkdirSync(output, {recursive:true});
const paths = ['/dashboard', '/store', '/wallet', '/usage'];
const headings = {'/dashboard':'你的套餐','/store':'选择你的套餐','/wallet':'套餐与订单','/usage':'使用记录'};
const url = p => new URL(p, base).href;
const delay = ms => new Promise(resolve => setTimeout(resolve, ms));
const routeErrors=[];
function intercept(handler) {
 return async route=>{
  try {await handler(route);} catch(error) {
   routeErrors.push(String(error.message).split('\n')[0]);
   await route.abort().catch(()=>{});
  }
 };
}
async function localFetch(route) {
 const original=new URL(route.request().url());
 const target=new URL(original);target.hostname='127.0.0.1';
 return route.fetch({url:target.href,headers:{...await route.request().allHeaders(),host:original.host}});
}
async function until(fn, label, timeout=10000) {
 const end=Date.now()+timeout;
 while(Date.now()<end) {if(routeErrors.length) throw new Error(routeErrors[0]);if(await fn()) return; await delay(30);}
 throw new Error(`Timed out: ${label}`);
}
function gate() {let release; const promise=new Promise(r=>release=r); return {promise,release};}
const results=[];
let browser;
(async()=>{
 browser=await chromium.launch({headless:false,args:['--no-proxy-server','--host-resolver-rules=MAP chatshare.test 127.0.0.1']});
 const context=await browser.newContext({viewport:{width:1440,height:1000},ignoreHTTPSErrors:true});
 if(credentials.cookies || credentials.token) await context.addCookies(credentials.cookies || [{name:credentials.cookie_name, value:credentials.token, url:base.origin}]);
 const page=await context.newPage();
 if(credentials.password) {
  assert(process.env.QA_EMAIL,'QA_EMAIL required for password login');
  await page.goto(url('/signin'));
  await page.locator('input[name="email"]').fill(process.env.QA_EMAIL);
  await page.locator('input[name="password"]').fill(credentials.password);
  await page.locator('form button[type="submit"]').click();
  await page.waitForURL('**/dashboard');
  // Start measurement on a fresh document, excluding login's first Dashboard.
  await page.goto('about:blank');
 }
 const errors=[];
 page.on('pageerror',error=>errors.push(error.message));
 const requests=[];
 page.on('request',r=>{const u=new URL(r.url()); if(u.origin===base.origin) requests.push({path:u.pathname,query:u.search,type:r.resourceType(),method:r.method()});});
 async function shell() {return page.evaluate(()=>window.__navTestShell===document.querySelector('nav.nav'));}
 async function markShell() {await page.evaluate(()=>window.__navTestShell=document.querySelector('nav.nav'));}
 async function contentReady(p) {
  return new URL(page.url()).pathname===p && await page.locator('#website-content h1').textContent({timeout:1000}).then(text=>text.trim()===headings[p],()=>false);
 }
 async function click(p) {
  await page.locator(`.nav-links a[href="${p}"]`).click();
  await until(()=>contentReady(p), `visible ${p}`);
 }
 async function scenario(name,fn) {
  const start=Date.now(); await fn(); results.push({name,status:'passed',ms:Date.now()-start});
  fs.writeFileSync(path.join(output,'results.json'),JSON.stringify({results,errors},null,2));
 }
 await scenario('dashboard idle prefetch and request concurrency',async()=>{
  let active=0,maxActive=0;const seen=new Set();const firstDone=new Set();
  await page.route('**/*',intercept(async route=>{
   const req=route.request(),u=new URL(req.url());
   if(req.method()==='GET' && paths.slice(1).includes(u.pathname) && req.resourceType()!=='document' && !u.search){
    seen.add(u.pathname);active++;maxActive=Math.max(maxActive,active);
    try {await delay(120);const response=await localFetch(route);await route.fulfill({response});} finally {active--;firstDone.add(u.pathname);}
   } else await route.continue();
  }));
  await page.goto(url('/dashboard'),{waitUntil:'domcontentloaded'});
  await page.locator('#website-content h1').waitFor();
  await markShell();
  await until(()=>seen.size===3 && firstDone.size===3,'Dashboard prepares all three pages');
  assert(maxActive<=2,`background requests exceeded 2: ${maxActive}`);
  assert(!requests.some(r=>r.path.startsWith('/chat/') || r.path==='/checkout' || r.path==='/signout'),'prefetch must not invoke actions');
  await page.unroute('**/*');
 });
 await scenario('persistent shell, warmed navigation and catalog script reentry',async()=>{
  const documents=requests.filter(r=>r.type==='document').length;
  for(let cycle=0;cycle<2;cycle++) {
   await click('/store');
   await page.locator('#tier-choices button[data-tier="pro"]').click();
   assert.match(await page.locator('#sel-name').innerText(),/^Pro/);
   await page.locator('#catalog-vehicle').selectOption({index:0});
   await page.locator('#catalog-offer').selectOption({index:0});
   assert((await page.locator('#plan-id').inputValue()).split('-').includes('pro'),'checkout selection must retain Pro tier');
   await click('/wallet');await click('/usage');await click('/dashboard');
   assert(await shell(),'navigation bar DOM identity must survive switching');
  }
  assert.equal(requests.filter(r=>r.type==='document').length,documents,'internal clicks must not reload document');
 });
 await scenario('filter URL, history, full URL cache and direct links',async()=>{
  await click('/usage');
  await page.locator('#usage-request').fill('navigation-acceptance-id');
  await page.locator('form.usage-filter button[type="submit"]').click();
  await until(()=>new URL(page.url()).searchParams.get('request_id')==='navigation-acceptance-id','filter URL');
  assert.equal(await page.locator('#usage-request').inputValue(),'navigation-acceptance-id');
  assert(await shell());
  await click('/wallet');
  await page.goBack();
  await until(()=>contentReady('/usage'),'history back content');
  assert.equal(await page.locator('#usage-request').inputValue(),'navigation-acceptance-id');
  await page.goForward();
  await until(()=>contentReady('/wallet'),'history forward content');
  const direct=await context.newPage();
  try {await direct.goto(url('/usage?request_id=direct-open'));assert.equal(await direct.locator('#usage-request').inputValue(),'direct-open');}
  finally {await direct.close();}
 });
 await scenario('late response cannot replace newer destination',async()=>{
  const blocked=gate(),captured=gate();let served=false;
  await page.route('**/usage?**',intercept(async route=>{
   if(!route.request().url().includes('race-pending')) return route.continue();
   const response=await localFetch(route);captured.release();await blocked.promise;
   try {await route.fulfill({response});} catch(error) {if(!/closed|cancel|abort/i.test(error.message)) throw error;}
   served=true;
  }));
  await click('/usage');
  await page.locator('#usage-request').fill('race-pending');
  await page.locator('form.usage-filter button[type="submit"]').click();
  try {
   await Promise.race([captured.promise,delay(10000).then(()=>{throw new Error('Missing delayed request');})]);
   await click('/store');
   blocked.release();await until(()=>served,'delayed response released');await delay(150);
   assert.equal(new URL(page.url()).pathname,'/store');
   assert(await page.locator('#catalog-tier').count());
  } finally {blocked.release();await page.unroute('**/usage?**');}
 });
 await scenario('content request failure remains local and navigation retries',async()=>{
  let intercepted=false;
  await page.route('**/usage?**',intercept(route=>{
   if(!route.request().url().includes('failure-test')) return route.continue();
   intercepted=true;return route.fulfill({status:503,contentType:'text/plain',body:'Temporary acceptance fixture'});
  }));
  await click('/usage');await page.locator('#usage-request').fill('failure-test');
  await page.locator('form.usage-filter button[type="submit"]').click();
  await until(()=>intercepted,'503 injection');await delay(100);
  assert(await page.locator('nav.nav').isVisible());assert(await shell(),'503 must not replace whole document');
  await page.unroute('**/usage?**');
  await click('/wallet');await click('/usage');
  assert(await page.locator('#usage-request').isVisible());
 });
 await scenario('private page snapshots never persist in Web Storage',async()=>{
  const stored=await page.evaluate(()=>({local:{...localStorage},session:{...sessionStorage}}));
  assert(!JSON.stringify(stored).includes('navigation-acceptance-id'));
  assert(!JSON.stringify(stored).includes('<!DOCTYPE') && !JSON.stringify(stored).includes('website-content'));
 });
 await scenario('desktop and mobile shell screenshots',async()=>{
  await click('/store');await page.screenshot({path:path.join(output,'desktop.png'),fullPage:true});
  await page.setViewportSize({width:390,height:844});
  await page.screenshot({path:path.join(output,'mobile.png'),fullPage:true});
  assert(await page.evaluate(()=>document.documentElement.scrollWidth<=innerWidth+1),'mobile must not overflow');
  await page.setViewportSize({width:1440,height:1000});
 });
 await scenario('payment method control cannot turn a POST form into client navigation',async()=>{
  const errorCount=errors.length,requestCount=requests.length;
  const observed=await page.evaluate(()=>{
   const form=document.createElement('form');form.method='post';form.action='/api/checkout';
   form.innerHTML='<input type="radio" name="method" value="mock" checked><button type="submit">Acceptance payment fixture</button>';
   document.querySelector('#website-content').append(form);
   let result;
   // Window sees the real document handler first; stop only the browser's final POST.
   const preventPayment=event=>{
    if(event.target!==form) return;
    result={alreadyPrevented:event.defaultPrevented,methodAttribute:form.getAttribute('method')};
    event.preventDefault();
   };
   window.addEventListener('submit',preventPayment);
   try {form.requestSubmit();return result;}
   finally {window.removeEventListener('submit',preventPayment);form.remove();}
  });
  await delay(75);
  assert.deepEqual(observed,{alreadyPrevented:false,methodAttribute:'post'},'POST must reach native submission unchanged');
  assert.equal(errors.length,errorCount,'named method control must not break the document submit handler');
  assert(!requests.slice(requestCount).some(request=>request.path==='/api/checkout'),'fixture must perform no checkout request');
 });
 await scenario('cross-tab logout clears cached private content and blocks history resurrection',async()=>{
  const other=await context.newPage();
  try {
   await other.goto(url('/dashboard'));await other.locator('#website-content h1').waitFor();
   await other.locator('form[action="/signout"] button').click();
   await until(()=>['/','/signin'].includes(new URL(other.url()).pathname),'logout completes');
   await page.bringToFront();
   await until(async()=>new URL(page.url()).pathname==='/signin' || !await page.locator('#website-content h1').count(),'other tab invalidates private content');
   await page.goto(url('/dashboard'));
   await until(()=>new URL(page.url()).pathname==='/signin','server denies revoked device');
   await page.goBack();await delay(250);
   assert(!await page.locator('#catalog-tier').count(),'back must not restore cached private catalog');
  } finally {await other.close();}
 });
 assert.deepEqual(errors,[],'page scripts must not redeclare variables or fail on reentry');
 console.log(JSON.stringify({status:'passed',scenarios:results.length,output}));
})().catch(error=>{
 const message=String(error.message).split('\n')[0];
 fs.writeFileSync(path.join(output,'failure.json'),JSON.stringify({error:message,results},null,2));
 console.error(message);process.exitCode=1;
}).finally(async()=>{if(browser) await browser.close();});
