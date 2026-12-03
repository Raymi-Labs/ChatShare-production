/** Production campaign lifecycle on the canonical A/B actors only.
 * Private campaigns have a two-claim cap; finally pauses new redemption.
 * No clock changes, entitlement resets, account creation, or history deletion.
 */
const fs=require('node:fs'),path=require('node:path'),os=require('node:os'),assert=require('node:assert/strict');
const privateDir=path.join(os.homedir(),'.chatshare-ops/session-isolation');
const config=JSON.parse(fs.readFileSync(process.env.CHATSHARE_E2E_ADMIN_CONFIG||path.join(privateDir,'environment.json')));
const actors=JSON.parse(fs.readFileSync(process.env.CHATSHARE_E2E_ACCOUNTS||path.join(privateDir,'accounts.json')));
assert.deepEqual(actors.map(a=>a.label).sort(),['A','B']);
const run=process.env.CHATSHARE_E2E_RUN;assert(run&&/^[a-zA-Z0-9-]{1,35}$/.test(run),'Set a unique release run identifier');
const OUT=path.resolve(process.env.CHATSHARE_E2E_OUTPUT||'work/e2e/benefits-production-'+run);fs.mkdirSync(OUT,{recursive:true,mode:0o700});
const {launchBackgroundBrowser}=require(process.env.CHATSHARE_BACKGROUND_LAUNCHER||path.join(os.homedir(),'.codex/skills/playwright-skill/lib/background-browser.cjs'));
const resume=process.env.CHATSHARE_E2E_RESUME==='1';
const report={run,resume,attempt:Date.now(),checks:[],passed:false},codes={};let browser,admin;const sessions=[];
function save(){fs.writeFileSync(path.join(OUT,'results.json'),JSON.stringify(report,null,2),{mode:0o600});}
function done(check){report.checks.push(check);save();console.log('PASS '+check);}
const beijing=offset=>new Date(Date.now()+offset+8*3600000).toISOString().slice(0,16);
async function campaigns(){await admin.goto(config.site+config.admin_root+'/promotions',{waitUntil:'domcontentloaded'});}
function card(code){return admin.locator('.promo-campaign').filter({has:admin.getByText(code,{exact:true})});}
(async()=>{browser=await launchBackgroundBrowser();try{
 const ac=await browser.newContext();admin=await ac.newPage();admin.setDefaultTimeout(30000);
 await admin.goto(config.site+config.admin_root+'/login');await admin.locator('#admin-password').fill(JSON.parse(fs.readFileSync(config.credentials_file)).password);await admin.getByRole('button',{name:'登录后台',exact:true}).click();await admin.locator('.admin-main').waitFor();
 if(process.env.CHATSHARE_E2E_CLEANUP_ONLY==='1'){for(const tier of ['plus','pro'])codes[tier]=('QA-'+run+'-'+tier).toUpperCase();report.passed=true;return;}
 for(const tier of ['plus','pro']){
  const code=codes[tier]=('QA-'+run+'-'+tier).toUpperCase();await campaigns();
  if(resume&&await card(code).count()===1){const publish=card(code).getByRole('button',{name:'发布活动',exact:true});if(await publish.count())await publish.click();await card(code).getByText('已发布',{exact:true}).waitFor();done('admin-resume-private-'+tier);continue;}
  assert.equal(await card(code).count(),0,'Run already exists; inspect preserved records before retry');
  const form=admin.locator('form[action$="/promotions/create"]');
  await form.locator('[name=name]').fill('固定双账号验收 '+run+' '+tier);
  await form.locator('[name=code]').fill(code);await form.locator('[name=starts_at]').fill(beijing(-3600000));await form.locator('[name=ends_at]').fill(beijing(86400000));
  await form.locator('[name=max_claims]').fill('2');await form.locator('[name=welcome_tier]').selectOption(tier);await form.locator('[name=welcome_hours]').fill('4');await form.locator('[name=eligibility_group]').fill('e2e-'+run+'-'+tier);
  await form.locator('[name=public]').selectOption('false');await form.locator('[name=audience]').selectOption('all');await form.locator('[name=checkin_enabled]').selectOption(tier==='plus'?'true':'false');await form.locator('[name=first_purchase_enabled]').selectOption('false');
  await form.locator('button[type=submit]').click();await card(code).getByRole('button',{name:'发布活动',exact:true}).click();await card(code).getByText('已发布',{exact:true}).waitFor();done('admin-create-publish-private-'+tier);
 }
 for(const actor of actors){
  const context=await browser.newContext({viewport:{width:1440,height:1000}}),page=await context.newPage();sessions.push({page,label:actor.label});await require('./release/dialogs.cjs').install(page);page.setDefaultTimeout(45000);page.on('response',r=>{if(r.status()>=400){report.httpFailures??=[];report.httpFailures.push({actor:actor.label,host:new URL(r.url()).hostname,path:new URL(r.url()).pathname,status:r.status()});}});
  await page.goto(config.site+'/signin');await page.locator('#email').fill(actor.email);await page.locator('#password').fill(actor.password);await page.getByRole('button',{name:'登录',exact:true}).click();await page.waitForURL('**/dashboard');
  for(const tier of ['plus','pro']){
   await page.goto(config.site+'/benefits?code='+encodeURIComponent(codes[tier]));
   if(await page.locator('form[action="/benefits/redeem"] button[type=submit]:visible').count())await page.locator('form[action="/benefits/redeem"] button[type=submit]:visible').first().click();
   const activate=page.locator('.benefits-reward').filter({hasText:'固定双账号验收 '+run+' '+tier}).locator('form[action="/benefits/activate"]').first();
   if(resume&&await page.locator('.benefits-reward[data-tier="'+tier+'"] a[data-chat-entry]').count()){await page.locator('.benefits-reward[data-tier="'+tier+'"] a[data-chat-entry]').first().click();done(actor.label+'-'+tier+'-resume-existing-reward');}
   else {await activate.waitFor();await page.reload();await activate.waitFor();done(actor.label+'-'+tier+'-redeem-pending-after-reload');await activate.locator('button[type=submit]').click();}await page.waitForURL('https://'+tier+'.chatshare.tv/**',{waitUntil:'domcontentloaded',timeout:120000});
   await page.locator('#prompt-textarea').waitFor({timeout:120000});await page.waitForFunction(()=>performance.getEntriesByName('chatshare-composer-ready').length>0,null,{timeout:120000});
   try {
   const marker='BEN_'+actor.label+'_'+tier+'_'+run+'_'+report.attempt;await page.locator('#prompt-textarea').fill('只回复 '+marker);await page.getByTestId('send-button').click();
   await page.locator('[data-message-author-role="assistant"]').filter({hasText:marker}).waitFor({timeout:180000});await page.getByTestId('stop-button').waitFor({state:'hidden',timeout:120000});
   await page.waitForURL(u=>/^\/c\/[0-9a-f-]{36}$/.test(u.pathname),{timeout:30000,waitUntil:'domcontentloaded'});await page.reload({waitUntil:'domcontentloaded'});await page.locator('[data-message-author-role="assistant"]').filter({hasText:marker}).waitFor({timeout:120000});done(actor.label+'-'+tier+'-reward-handoff-reply-reload');
   } catch(e){report.failures??=[];report.failures.push({actor:actor.label,tier,error:String(e.message)});await page.screenshot({path:path.join(OUT,'failure-'+actor.label+'-'+tier+'.png'),timeout:5000}).catch(()=>{});save();}
   if(tier==='plus'){
    await page.goto(config.site+'/benefits?code='+encodeURIComponent(codes[tier]));const checkin=page.locator('form[action="/benefits/checkin"] button:not([disabled])');if(await checkin.count()){await checkin.first().click();await page.getByRole('status').filter({hasText:/签到成功/}).first().waitFor();}else {assert(resume,'First run must perform a real check-in');await page.getByText(/今日已签到/).first().waitFor();}
    await page.reload();assert.equal(await page.locator('form[action="/benefits/checkin"] button:not([disabled])').count(),0);done(actor.label+'-production-checkin-persisted');
   }
  }
 }
 for(const tier of ['plus','pro']){await campaigns();await card(codes[tier]).getByRole('link',{name:'领取记录'}).click();await admin.locator('#records tbody tr').first().waitFor();assert.equal(await admin.locator('#records tbody tr').count(),2);done('admin-'+tier+'-two-claim-records');}
 report.passed=!(report.failures?.length);if(!report.passed)process.exitCode=1;
}catch(e){for(const {page,label} of sessions)try{await page.screenshot({path:path.join(OUT,'failure-'+label+'.png'),fullPage:true,timeout:10000});fs.writeFileSync(path.join(OUT,'failure-'+label+'.txt'),await page.locator('body').innerText(),{mode:0o600});}catch{}report.error=actors.reduce((s,a)=>s.replaceAll(a.email,'actor '+a.label),String(e.message));console.error(report.error);process.exitCode=1;}finally{
 if(admin)for(const [tier,code] of Object.entries(codes))try{await campaigns();await card(code).waitFor({state:'visible'});const pause=card(code).getByRole('button',{name:'暂停新兑换',exact:true});if(await pause.count())await pause.click();await card(code).getByText('已暂停',{exact:true}).waitFor();done('private-'+tier+'-paused');}catch{report.passed=false;report.cleanupError='Campaign pause needs verification';process.exitCode=1;}
 for(const {page,label} of sessions)try{await page.goto(config.site+'/dashboard');await page.locator('form[action="/signout"] button').first().click();await page.waitForURL(u=>u.pathname==='/'||u.pathname==='/signin');await page.goto((typeof site==='string'?site:config.site)+'/dashboard',{waitUntil:'domcontentloaded'});await page.waitForURL('**/signin**');done(label+'-logout');}catch{report.passed=false;report.cleanupError='User logout needs verification';process.exitCode=1;}
 if(admin)try{await admin.goto(config.site+config.admin_root);await admin.locator('form[action$="/admin/logout"] button').click();await admin.locator('#admin-password').waitFor();}catch{report.passed=false;report.cleanupError='Admin logout needs verification';process.exitCode=1;}
 if(browser)await browser.close();save();}})();
