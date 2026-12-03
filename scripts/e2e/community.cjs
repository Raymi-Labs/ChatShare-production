/** Run against isolated benefits_server, or production with COMMUNITY_PRODUCTION=1. */
const fs=require('node:fs'), os=require('node:os'),path=require('node:path'), assert=require('node:assert/strict');
const {launchBackgroundBrowser}=require(path.join(os.homedir(),'.codex/skills/playwright-skill/lib/background-browser.cjs'));
const actors=JSON.parse(fs.readFileSync(path.join(os.homedir(),'.chatshare-ops/session-isolation/accounts.json'),'utf8'));
const SITE=process.env.CHATSHARE_E2E_SITE||'http://127.0.0.1:8893';
const PROD=process.env.COMMUNITY_PRODUCTION==='1';
const OUT=path.resolve(process.env.CHATSHARE_E2E_OUTPUT||'work/community');fs.mkdirSync(OUT,{recursive:true});
const results=[];
function pass(name){results.push(name);console.log('PASS '+name);}
async function retire(context){
 const cookies=await context.cookies(SITE);
 if(cookies.some(c=>c.name==='user_session')){
  const csrf=cookies.find(c=>c.name==='user_csrf')?.value;
  const r=await context.request.post(SITE+'/signout',{form:{csrf_token:csrf||''},maxRedirects:0});
  assert.equal(r.status(),303,'revoke only this test session');
 }
 await context.close();
}
async function login(page,actor){
 await page.goto(SITE+'/signin');await page.locator('#email').fill(actor.email);await page.locator('#password').fill(actor.password);
 await page.getByRole('button',{name:'登录',exact:true}).click();await page.waitForURL('**/dashboard');
}
(async()=>{
 const browser=await launchBackgroundBrowser();
 try{
  let context=await browser.newContext({viewport:{width:1440,height:1000}}),page=await context.newPage();
  const errors=[];page.on('pageerror',e=>errors.push(e.message));
  if(!PROD){const r=await context.request.post(SITE+'/__e2e/scenario/new');assert(r.ok());}
  await login(page,actors[0]);
  const dialog=page.locator('#community-join-dialog');await dialog.waitFor({state:'visible',timeout:15000});
  assert.equal(await dialog.locator('#community-number').inputValue(),'1126584370');
  assert.equal(await dialog.locator('[data-community-event=open]').getAttribute('href'),'https://qm.qq.com/q/ihirlYlh7O');
  await page.waitForFunction(()=>document.querySelector('[data-community-qr]').naturalWidth>0);
  await page.screenshot({path:OUT+'/desktop.png',mask:[page.locator('.user-badge')]});pass('login modal and real QR/link');
  await context.grantPermissions(['clipboard-read','clipboard-write']);
  await dialog.locator('[data-community-copy]').click();
  assert.equal(await page.evaluate(()=>navigator.clipboard.readText()),'1126584370');pass('copy group number');
  const download=page.waitForEvent('download');await dialog.locator('[data-community-event=download]').click();
  const dl=await download;assert((await dl.suggestedFilename()).includes('QQ群'));await dl.saveAs(OUT+'/downloaded-qr.png');pass('QR download');
  await page.keyboard.press('Escape');await page.reload();await page.waitForTimeout(1800);assert(!await dialog.isVisible());pass('ESC and reload do not repeat');
  await page.locator('[data-community-open]').first().click();await dialog.waitFor({state:'visible'});
  for(const width of [390,320]){
   await page.setViewportSize({width,height:844});
   assert(await dialog.evaluate(d=>d.scrollWidth<=d.clientWidth+1));
   await page.screenshot({path:OUT+'/mobile-'+width+'.png',mask:[page.locator('.user-badge')]});
  }pass('mobile 390/320 and permanent entry');
  await dialog.locator('[data-community-close]').last().click();
  await retire(context);
  context=await browser.newContext();page=await context.newPage();await login(page,actors[0]);
  await page.locator('#community-join-dialog').waitFor({state:'visible',timeout:15000});pass('second login reminder');
  await page.locator('[data-community-joined]').click();await page.locator('#community-join-dialog').waitFor({state:'hidden'});
  await retire(context);context=await browser.newContext();page=await context.newPage();await login(page,actors[0]);
  await page.waitForTimeout(1800);assert(!await page.locator('#community-join-dialog').isVisible());pass('joined persists across devices');
  await page.goto(SITE+'/help');await page.locator('[data-community-open]').click();await page.locator('#community-join-dialog').waitFor({state:'visible'});pass('authenticated help permanent entry');
  await retire(context);context=await browser.newContext();page=await context.newPage();await login(page,actors[1]);
  await page.locator('#community-join-dialog').waitFor({state:'visible',timeout:15000});pass('B not affected by A');
  await page.locator('[data-community-close]').last().click();await retire(context);
  if(!PROD){
   // Two dismissed logins -> the third should stay quiet (B is never marked joined).
   for(let i=2;i<=3;i++){
    context=await browser.newContext();page=await context.newPage();await login(page,actors[1]);await page.waitForTimeout(1800);
    assert.equal(await page.locator('#community-join-dialog').isVisible(),i===2);await retire(context);
   }pass('maximum two login reminders');
  }
  context=await browser.newContext({viewport:{width:390,height:844}});page=await context.newPage();
  await page.goto(SITE+'/help');await page.locator('[data-community-open]').click();
  await page.locator('#community-join-dialog').waitFor({state:'visible'});assert.equal(await page.locator('[data-community-joined]').count(),0);pass('guest help works without login');
  await retire(context);
  if(!PROD){
   context=await browser.newContext();page=await context.newPage();
   await page.route('**/api/user/community',r=>r.fulfill({status:503,body:'unavailable'}));
   await login(page,actors[0]);await page.waitForTimeout(1800);assert(!await page.locator('#community-join-dialog').isVisible());
   await page.locator('[data-community-open]').first().click();await page.locator('#community-join-dialog').waitFor({state:'visible'});
   await page.locator('[data-community-joined]').click();await page.getByText('未能保存“不再提醒”。请稍后重试，或先关闭弹窗。').waitFor();
   await page.locator('[data-community-close]').last().click();assert(await page.locator('main h1').isVisible());pass('API failure is nonblocking and manual entry works');
   await retire(context);
  }
  assert.deepEqual(errors,[]);pass('no page errors');
 }finally{await browser.close();fs.writeFileSync(OUT+'/results.json',JSON.stringify({site:SITE,checks:results},null,2));}
})().catch(e=>{console.error(e);process.exitCode=1});
