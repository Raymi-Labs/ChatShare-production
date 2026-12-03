/** Production referral UI proof with existing A/B only; no synthetic registrations. */
const fs=require('node:fs'),path=require('node:path'),os=require('node:os'),assert=require('node:assert/strict');
const root=path.join(os.homedir(),'.chatshare-ops/session-isolation');
const actors=JSON.parse(fs.readFileSync(path.join(root,'accounts.json')));
const config=JSON.parse(fs.readFileSync(path.join(root,'environment.json')));
const credentials=JSON.parse(fs.readFileSync(config.credentials_file));
const {launchBackgroundBrowser}=require(path.join(os.homedir(),'.codex/skills/playwright-skill/lib/background-browser.cjs'));
const site=config.site,output=path.resolve(process.env.CHATSHARE_E2E_OUTPUT || 'work/referrals/production');
(async()=>{
 fs.mkdirSync(output,{recursive:true,mode:0o700});
 const browser=await launchBackgroundBrowser(),checks=[],errors=[],sessions=[];let adminPage;
 try {
  const codes=[];
  for(const actor of actors){
   const context=await browser.newContext({viewport:{width:1440,height:1000}});
   const page=await context.newPage();page.setDefaultTimeout(30000);page.on('pageerror',e=>errors.push(e.message));
   await page.goto(site+'/signin');await page.locator('#email').fill(actor.email);await page.locator('#password').fill(actor.password);await page.getByRole('button',{name:'登录',exact:true}).click();await page.waitForURL('**/dashboard');sessions.push(page);
   await page.getByRole('link',{name:'邀请好友 →',exact:true}).click();await page.waitForURL('**/benefits?tab=invite');
   const link=await page.locator('#referral-link').inputValue();assert.equal(new URL(link).origin,new URL(site).origin);
   codes.push(new URL(link).searchParams.get('ref'));
   await page.getByRole('button',{name:'复制邀请链接',exact:true}).click();await page.locator('[data-referral-status]').filter({hasText:/已复制|手动复制/}).waitFor();
   await page.getByText('二维码、分享文案与个人码',{exact:true}).click();await page.waitForFunction(()=>{const i=document.querySelector('.referral-qr');return i.complete&&i.naturalWidth>0;});
   for(const width of [1440,390]){await page.setViewportSize({width,height:900});assert(await page.evaluate(()=>document.documentElement.scrollWidth<=innerWidth+1));await page.screenshot({path:path.join(output,actor.label+'-invite-'+width+'.png'),fullPage:true});}
   await page.getByRole('link',{name:'领取福利',exact:true}).click();await page.getByRole('link',{name:'邀请好友',exact:true}).click();assert.equal(await page.locator('#referral-link').inputValue(),link);
   const preview=await(await page.request.get(site+'/referrals/preview?ref='+codes.at(-1))).json();assert(preview.friend.valid);assert(!JSON.stringify(preview).includes(actor.email));
   checks.push(actor.label+': login, sharing, QR, mobile, tab return, private preview');
  }
  assert.equal(new Set(codes).size,2);
  const anon=await browser.newContext({viewport:{width:390,height:844}}),page=await anon.newPage();
  await page.goto(site+'/register?ref='+codes[0]);await page.getByText('好友邀请已识别 · 修改',{exact:true}).waitFor();assert.equal(await page.locator('#friend-code').inputValue(),codes[0]);
  await page.getByText('还有活动码？',{exact:true}).click();await page.locator('#campaign-code').fill('E2E-NOT-A-CAMPAIGN');await page.getByRole('button',{name:'核对福利',exact:true}).click();await page.locator('#campaign-feedback').filter({hasText:'活动码无效'}).waitFor();assert((await page.locator('#friend-feedback').innerText()).includes('已识别'));
  assert(await page.evaluate(()=>document.documentElement.scrollWidth<=innerWidth+1));await page.screenshot({path:path.join(output,'register-mobile.png'),fullPage:true});
  const response=await page.request.get(site+'/benefits/referral-qr.svg',{maxRedirects:0});assert.equal(response.status(),303);checks.push('anonymous registration preserves friend code beside invalid campaign; QR requires login');
  const adminContext=await browser.newContext({viewport:{width:1440,height:1000}});adminPage=await adminContext.newPage();
  await adminPage.goto(site+config.admin_root+'/login');await adminPage.locator('#admin-password').fill(credentials.password);await adminPage.getByRole('button',{name:'登录后台',exact:true}).click();await adminPage.locator('.admin-main').waitFor();
  await adminPage.goto(site+config.admin_root+'/promotions');await adminPage.getByRole('link',{name:'好友邀请规则与记录 →',exact:true}).click();await adminPage.locator('#invitee-hours').waitFor();assert.equal(await adminPage.locator('#invitee-hours').inputValue(),'24');assert.equal(await adminPage.locator('#inviter-hours').inputValue(),'6');
  for(const width of [1440,390]){await adminPage.setViewportSize({width,height:900});assert(await adminPage.evaluate(()=>document.documentElement.scrollWidth<=innerWidth+1));await adminPage.screenshot({path:path.join(output,'admin-'+width+'.png'),fullPage:true});}
  checks.push('admin referral settings and records, desktop/mobile, no rule changes');assert.deepEqual(errors,[]);
 } finally {
  try { for(const page of sessions){await page.goto(site+'/dashboard');await page.locator('form[action="/signout"] button').first().click();await page.waitForURL(u=>u.pathname==='/'||u.pathname==='/signin');await page.goto((typeof site==='string'?site:config.site)+'/dashboard',{waitUntil:'domcontentloaded'});await page.waitForURL('**/signin**');}
  if(adminPage){await adminPage.goto(site+config.admin_root);await adminPage.locator('form[action$="/admin/logout"] button').first().click();}
  } catch(e) { errors.push('cleanup: '+e.message); process.exitCode=1; }
  await browser.close();fs.writeFileSync(path.join(output,'results.json'),JSON.stringify({checks,errors},null,2),{mode:0o600});
 }
 console.log(JSON.stringify({checks,errors},null,2));
})().catch(e=>{console.error(e);process.exitCode=1;});
