/** Production quota read/sync smoke. Uses the existing operator, no entitlement edits. */
const fs=require('node:fs'),path=require('node:path'),os=require('node:os'),assert=require('node:assert/strict');
const config=JSON.parse(fs.readFileSync(process.env.CHATSHARE_E2E_ADMIN_CONFIG||path.join(os.homedir(),'.chatshare-ops/session-isolation/environment.json')));
const creds=JSON.parse(fs.readFileSync(config.credentials_file));
const {launchBackgroundBrowser}=require(path.join(os.homedir(),'.codex/skills/playwright-skill/lib/background-browser.cjs'));
const out=path.resolve(process.env.CHATSHARE_E2E_OUTPUT||'work/e2e/feature-quotas');fs.mkdirSync(out,{recursive:true,mode:0o700});
(async()=>{const browser=await launchBackgroundBrowser();const result={checks:[],passed:false};let page;try{
 page=await browser.newPage({viewport:{width:1440,height:1000}});page.setDefaultTimeout(60000);
 await page.goto(config.site+config.admin_root+'/login');await page.locator('#admin-password').fill(creds.password);await page.getByRole('button',{name:'登录后台',exact:true}).click();await page.locator('.admin-main').waitFor();
 for(const tier of ['plus','pro']){
  await page.goto(config.site+config.admin_root+'/pool?plan='+tier);
  if(process.env.CHATSHARE_E2E_QUOTA_SELECTION){
    const selected=JSON.parse(fs.readFileSync(process.env.CHATSHARE_E2E_QUOTA_SELECTION));
    assert(typeof selected[tier]==='string' && selected[tier].trim(), 'Missing selected account for '+tier);
    await page.goto(config.site+config.admin_root+'/pool?plan='+tier+'&account='+encodeURIComponent(selected[tier])+'&tab=quotas');
  }else{
    const occupied=page.locator('.fleet-card:has(.seat-active) .account-email');
    const card=await occupied.count()?occupied.first():page.locator('.fleet-card .account-email').first();
    await card.click();await page.getByRole('tab',{name:'功能额度',exact:true}).click();
  }
  const reply=page.waitForResponse(r=>r.request().method()==='POST'&&r.url().includes('/pool/'),{timeout:65000});
  await page.getByRole('button',{name:'重新同步额度',exact:true}).click();
  const response=await reply;if(!response.ok()){const body=await response.json();throw new Error('quota sync '+response.status()+': '+body.detail);}
  await page.waitForFunction(()=>/额度已同步|暂时无法同步/.test(document.querySelector('#inventory-message')?.textContent||''),null,{timeout:65000});
  assert.match(await page.locator('#inventory-message').innerText(),/额度已同步/);
  assert.match(await page.locator('#detail-quotas').innerText(),/深度研究/);
  const text=await page.locator('#detail-quotas').innerText();assert.match(text,/深度研究 · \d+ 次/);assert.match(text,/最近实测/);
  result.checks.push({tier,measured:true,slots:(text.match(/车位 \d+/g)||[]).length});
 }
 result.passed=true;
}catch(e){result.error=e.message;process.exitCode=1;}finally{
 if(page)try{await page.goto(config.site+config.admin_root);await page.locator('form[action$="/admin/logout"] button').first().click();await page.locator('#admin-password').waitFor();}catch{result.cleanup='logout not verified';result.passed=false;process.exitCode=1;}
 await browser.close();fs.writeFileSync(path.join(out,'results.json'),JSON.stringify(result,null,2),{mode:0o600});console.log(JSON.stringify(result));}})();
