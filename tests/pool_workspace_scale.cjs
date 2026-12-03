/** Headful scale evidence against isolated SQLite; never production accounts. */
const fs=require('node:fs'),path=require('node:path'),assert=require('node:assert/strict'),{spawn}=require('node:child_process');
const {launchBackgroundBrowser}=require('/Users/Zhuanz/.codex/skills/playwright-skill/lib/background-browser.cjs');
const root=path.resolve(__dirname,'..'),out=path.join(root,'work/pool-experience/scale'),base='http://127.0.0.1:8801';
fs.mkdirSync(out,{recursive:true});
(async()=>{const browser=await launchBackgroundBrowser(),results=[];let server;try{
 for(const count of [20,100,500]){
  const log=fs.openSync(path.join(out,'server-'+count+'.log'),'w');
  server=spawn(path.join(root,'.venv/bin/python'),['tests/pool_workspace_server.py'],{cwd:root,env:{...process.env,PYTHON_DOTENV_DISABLED:'1',POOL_TEST_ACCOUNTS:String(count),POOL_TEST_PORT:'8801'},stdio:['ignore',log,log]});
  let ready=false;for(let i=0;i<200;i++){if(server.exitCode!==null)throw Error('fixture exited '+server.exitCode);try{const r=await fetch(base+'/admin/login');if(r.ok){ready=true;break;}}catch{}await new Promise(r=>setTimeout(r,150));}assert(ready,'fixture timeout');
  const context=await browser.newContext({viewport:{width:1440,height:1000}}),page=await context.newPage();page.setDefaultTimeout(15000);
  await page.goto(base+'/admin/login');await page.locator('#admin-password').fill('test-admin-password');await page.getByRole('button',{name:'登录后台',exact:true}).click();
  const sample={accounts:count};let start=performance.now();await page.goto(base+'/admin/pool?view=fleet');await page.locator('.fleet-card').first().waitFor();sample.first_ms=Math.round(performance.now()-start);
  assert.equal(await page.locator('.fleet-card').count(),Math.min(20,count-1));await page.locator('#inventory-auto').click();
  start=performance.now();await page.getByRole('link',{name:'筛选 Plus 账号',exact:true}).click();await page.waitForFunction(()=>JSON.parse(document.querySelector('#inventory-state').textContent).query.plan==='plus');sample.filter_ms=Math.round(performance.now()-start);
  start=performance.now();await page.locator('.fleet-card .account-email').first().click();await page.locator('.inventory-drawer').waitFor();sample.detail_ms=Math.round(performance.now()-start);
  await page.getByRole('link',{name:'关闭账号详情',exact:true}).last().click();await page.locator('.inventory-drawer').waitFor({state:'hidden'});
  await page.locator('#inventory-select-page').check();if(await page.locator('#inventory-select-all').isVisible())await page.locator('#inventory-select-all').click();
  const frozen=await page.evaluate(()=>window.poolSelection().ids.length);const total=await page.evaluate(()=>JSON.parse(document.querySelector('#inventory-state').textContent).total);assert.equal(frozen,total);
  start=performance.now();await page.locator('[data-inventory-batch="pause"]').click();await page.locator('#pool-batch-submit:not([disabled])').waitFor();sample.batch_preview_ms=Math.round(performance.now()-start);
  assert((await page.locator('#pool-batch-impact').innerText()).includes(String(total)));await page.locator('#pool-batch-dialog [data-pool-close]').click();
  await page.screenshot({path:path.join(out,'fleet-'+count+'.png')});results.push(sample);console.log(JSON.stringify(sample));
  await context.close();await new Promise(resolve=>{server.once('exit',resolve);server.kill('SIGTERM');});server=null;fs.closeSync(log);
 }
} catch(e){console.error(e.stack);process.exitCode=1;}finally{if(server)server.kill('SIGTERM');await browser.close();fs.writeFileSync(path.join(out,'results.json'),JSON.stringify(results,null,2));}})();
