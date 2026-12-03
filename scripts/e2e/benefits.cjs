/** Isolated A/B welfare flows. Real website browser; synthetic supply only. */
const fs=require('node:fs'),path=require('node:path'),os=require('node:os'),assert=require('node:assert/strict');
const {launchBackgroundBrowser}=require(process.env.CHATSHARE_BACKGROUND_LAUNCHER || path.join(os.homedir(),'.codex/skills/playwright-skill/lib/background-browser.cjs'));
const SITE=process.env.CHATSHARE_E2E_SITE || 'http://127.0.0.1:8877';
assert(['127.0.0.1','localhost'].includes(new URL(SITE).hostname),'Fixture runner is local-only');
const actors=JSON.parse(fs.readFileSync(process.env.CHATSHARE_E2E_ACCOUNTS || path.join(os.homedir(),'.chatshare-ops/session-isolation/accounts.json')));
assert.deepEqual(actors.map(a=>a.label).sort(),['A','B']);
const OUT=path.resolve(process.env.CHATSHARE_E2E_OUTPUT || 'work/e2e/benefits-local');fs.mkdirSync(OUT,{recursive:true});
const report={checks:[],passed:false};
function done(name){report.checks.push(name);fs.writeFileSync(path.join(OUT,'results.json'),JSON.stringify(report,null,2));console.log('PASS '+name);}
(async()=>{const browser=await launchBackgroundBrowser();const context=await browser.newContext({viewport:{width:1440,height:1000}});const page=await context.newPage();page.setDefaultTimeout(20000);const errors=[];page.on('pageerror',e=>errors.push(e.message));
async function login(label='A'){const u=actors.find(x=>x.label===label);await page.goto(SITE+'/signin');await page.locator('#email').fill(u.email);await page.locator('#password').fill(u.password);await page.getByRole('button',{name:'登录',exact:true}).click();await page.waitForURL('**/dashboard');}
async function scenario(name,label='A'){await page.goto('about:blank');const r=await context.request.post(SITE+'/__e2e/scenario/'+name);assert.equal(r.status(),200);await context.clearCookies();await login(label);return r.json();}
async function state(label='A'){return (await context.request.get(SITE+'/__e2e/state/'+label)).json();}
async function postForm(action){const form=page.locator('form[action="/benefits/'+action+'"]').first();await form.locator('button[type="submit"]').click();}
async function waitState(predicate,label='A'){await assert.doesNotReject(async()=>{for(let i=0;i<80;i++){if(predicate(await state(label)))return;await new Promise(r=>setTimeout(r,100));}throw Error('Authoritative reward state not reached');});}
try{
 await scenario('new');assert(await page.locator('#dashboard-benefits').isVisible());
 assert.equal(await page.locator('.nav-links a').nth(1).getAttribute('href'),'/benefits');
 await page.locator('.nav-links a[href="/benefits"]').click();await page.waitForURL('**/benefits');
 await page.locator('input[name="code"]').fill('INVALID-FIXED-CODE');await postForm('redeem');
 await page.getByRole('alert').first().waitFor();assert.equal(await page.locator('input[name="code"]').inputValue(),'INVALID-FIXED-CODE');done('wrong-code-preserved');
 await page.locator('input[name="code"]').fill('E2E-WELCOME');await postForm('redeem');
 await waitState(s=>s.participating);assert.equal((await state()).rewards[0].status,'pending');
 await page.reload();assert.equal((await state()).rewards[0].status,'pending');done('redeem-reload-does-not-start');
 // The local fixture has synthetic supply: stop at the returned chat entry.
 // Real four-hop handoff and upstream replies are verified by run.cjs on production.
 await context.route(SITE+'/chat/enter/**',route=>route.fulfill({contentType:'text/html',body:'<h1>合成镜像入口</h1>'}));
 await postForm('activate');await waitState(s=>s.rewards.some(r=>r.status==='active'));
 await page.waitForURL(u=>u.pathname==='/chat/enter/promotion-plus');done('explicit-activation-enters-chat');
 await scenario('daily');await page.locator('#dashboard-benefits form[action="/benefits/checkin"] button').click();
 await waitState(s=>s.signins===1);assert.equal(new URL(page.url()).pathname,'/dashboard');
 await page.locator('#dashboard-benefits').getByText(/已签到|已到账|增加/).first().waitFor();done('dashboard-inline-checkin');
 for(const [name,count,hours] of [['third',3,6],['seventh',7,24]]){
  await scenario(name);await page.goto(SITE+'/benefits');await postForm('checkin');await waitState(s=>s.signins===count);
  assert((await state()).rewards.some(r=>r.tier==='pro'&&r.seconds===hours*3600));
  const pro=page.locator('form[action="/benefits/activate"]').filter({has:page.getByRole('button',{name:/Pro/})}).first();await pro.waitFor();
  await page.screenshot({path:path.join(OUT,name+'.png'),fullPage:true});
  await pro.locator('button').click();await waitState(s=>s.rewards.some(r=>r.tier==='pro'&&r.status==='active'));
  await page.waitForURL(u=>u.pathname==='/chat/enter/promotion-pro');done(name+'-reward-and-start');
 }
 await scenario('paid');await page.goto(SITE+'/benefits');
 assert.match(await page.locator('main').innerText(),/保留|付费/);
 assert.equal(await page.locator('form[action="/benefits/activate"] button:not([disabled])').count(),0);done('paid-rewards-blocked-honestly');
 await scenario('empty');await page.goto(SITE+'/benefits');assert.match(await page.locator('main').innerText(),/暂无|没有.*活动/);assert(await page.locator('input[name="code"]').isVisible());done('empty-state-code-still-available');
 await scenario('custom');await page.goto(SITE+'/benefits');assert.match(await page.locator('main').innerText(),/12/);assert.equal(await page.locator('#checkin-heading').count(),0);done('custom-reward-no-false-checkin');
 await scenario('multiple');await page.goto(SITE+'/benefits');assert.match(await page.locator('main').innerText(),/后续推广活动/);done('later-campaign-old-rewards-preserved');
 await scenario('unavailable');await page.goto(SITE+'/benefits');await page.locator('input[name="code"]').fill('E2E-WELCOME');await postForm('redeem');await waitState(s=>s.participating);await postForm('activate');await page.getByRole('alert').first().waitFor();assert.equal((await state()).rewards[0].status,'pending');done('unavailable-does-not-start');
 for(const name of ['pending','third','seventh','paid','ended','expired','empty','custom','multiple']){
  await scenario(name);
  for(const width of [1440,390,320]){
   await page.setViewportSize({width,height:width===1440?1000:844});await page.goto(SITE+'/benefits');
   assert(await page.evaluate(()=>document.documentElement.scrollWidth<=innerWidth+1),name+' overflow '+width);
   await page.screenshot({path:path.join(OUT,name+'-'+width+'.png'),fullPage:true});
  }
 }
 await page.emulateMedia({reducedMotion:'reduce'});await page.goto(SITE+'/dashboard');await page.screenshot({path:path.join(OUT,'reduced-motion.png'),fullPage:true});
 await scenario('new','B');assert(!(await state('B')).participating);done('second-canonical-actor-independent');
 await scenario('new');await page.goto(SITE+'/benefits');
 await page.locator('input[name="code"]').fill('E2E-WELCOME');
 const redeemURL=SITE+'/benefits/redeem';
 await context.route(redeemURL,route=>route.abort('internetdisconnected'));
 await postForm('redeem');await page.getByText('暂时无法确认操作结果，请先核对；重复提交不会重复发奖。',{exact:false}).waitFor();
 assert.equal(await page.locator('input[name="code"]').inputValue(),'E2E-WELCOME');assert(!(await state()).participating);
 await context.unroute(redeemURL);done('network-failure-keeps-input-and-no-award');
 let release;const gate=new Promise(resolve=>release=resolve);
 await context.route(redeemURL,async route=>{await gate;await route.continue();});
 const submit=page.locator('form[action="/benefits/redeem"] button[type=submit]').first();
 await submit.focus();await page.keyboard.press('Enter');
 await page.locator('[data-benefits-region][aria-busy="true"]').waitFor();assert(await submit.isDisabled());
 release();await waitState(s=>s.participating);await context.unroute(redeemURL);
 assert.equal((await state()).rewards.length,1);done('keyboard-slow-submit-prevents-duplicates');
 await page.reload();await page.setViewportSize({width:720,height:900});
 await page.evaluate(()=>{const nodes=[...document.querySelectorAll('main *')];const sizes=nodes.map(n=>parseFloat(getComputedStyle(n).fontSize));nodes.forEach((n,i)=>n.style.fontSize=sizes[i]*2+'px');});
 assert(await page.evaluate(()=>document.documentElement.scrollWidth<=innerWidth+1),'200% text resize overflow');
 await page.screenshot({path:path.join(OUT,'text-200-percent.png'),fullPage:true});done('text-200-percent-reflow');
 await page.reload();await page.emulateMedia({reducedMotion:'reduce'});
 const motion=await page.locator('.benefits-gift').first().evaluate(e=>{e.closest('[data-benefits-region]').classList.add('benefits-glow');return getComputedStyle(e,'::after').animationName;});
 assert.equal(motion,'none');done('reduced-motion-no-ring-animation');
 assert.deepEqual(errors,[]);report.passed=true;done('responsive-states-no-js-errors');
}catch(e){report.error=e.message;await page.screenshot({path:path.join(OUT,'failure.png'),fullPage:true}).catch(()=>{});console.error(e.message);process.exitCode=1;}finally{await browser.close();fs.writeFileSync(path.join(OUT,'results.json'),JSON.stringify(report,null,2));}})();
