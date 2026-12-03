/** Read-only production admin page matrix; never modifies ordinary user data. */
const fs=require('node:fs'),path=require('node:path'),os=require('node:os'),assert=require('node:assert/strict');
const config=JSON.parse(fs.readFileSync(process.env.CHATSHARE_E2E_ADMIN_CONFIG || path.join(os.homedir(),'.chatshare-ops/session-isolation/environment.json')));
const creds=JSON.parse(fs.readFileSync(config.credentials_file));
const {launchBackgroundBrowser}=require(process.env.CHATSHARE_BACKGROUND_LAUNCHER || path.join(os.homedir(),'.codex/skills/playwright-skill/lib/background-browser.cjs'));
const OUT=path.resolve(process.env.CHATSHARE_E2E_OUTPUT || 'work/e2e/admin');fs.mkdirSync(OUT,{recursive:true,mode:0o700});
const paths=['','/users','/orders','/entitlement-ops','/usage','/pool','/nodes','/routing','/antiban','/logs','/payments','/catalog','/communications','/promotions','/config','/audit'];
const result={checks:[],passed:false};
(async()=>{const browser=await launchBackgroundBrowser();let page;try{
 const context=await browser.newContext({viewport:{width:1440,height:1000}});page=await context.newPage();page.setDefaultTimeout(30000);
 context.on('requestfailed',request=>{
  const url=new URL(request.url());
  (result.networkFailures ||= []).push({host:url.hostname,path:url.pathname,error:request.failure()?.errorText || 'unknown'});
 });
 const login=await page.goto(config.site+config.admin_root+'/login',{waitUntil:'domcontentloaded'});assert.equal(login.status(),200);
 await page.locator('#admin-password').fill(creds.password);await page.getByRole('button',{name:'登录后台',exact:true}).click();
 await page.locator('.admin-main').waitFor();
 const errors=[];page.on('pageerror',e=>errors.push(e.message));
 for(const width of [1440,390]){
  await page.setViewportSize({width,height:width===1440?1000:844});
  for(const uri of paths){
   const r=await page.goto(config.site+config.admin_root+uri,{waitUntil:'domcontentloaded'});assert.equal(r.status(),200,uri);
   await page.locator('.admin-main').waitFor();assert((await page.locator('.admin-main').innerText()).trim().length>0);
   assert(await page.evaluate(()=>document.documentElement.scrollWidth<=innerWidth+1),'admin overflow '+uri+' '+width);
   // Config/payment/log pages may contain sensitive operational values: no screenshots.
   if(uri==='/promotions')await page.screenshot({path:path.join(OUT,'promotions-'+width+'.png'),fullPage:true});
   result.checks.push({page:uri||'overview',width});console.log('PASS admin '+(uri||'overview')+' '+width);
  }
 }
 assert.deepEqual(errors,[]);result.passed=true;
}catch(e){result.error=e.message;console.error(e.message);process.exitCode=1;}finally{
 if(page)try{await page.goto(config.site+config.admin_root);await page.locator('form[action$="/admin/logout"] button').first().click();await page.locator('#admin-password').waitFor();}catch{result.cleanup='admin logout not verified';result.passed=false;process.exitCode=1;}
 await browser.close();fs.writeFileSync(path.join(OUT,'results.json'),JSON.stringify(result,null,2),{mode:0o600});}})();
