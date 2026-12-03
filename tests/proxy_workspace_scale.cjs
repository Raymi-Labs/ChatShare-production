const {spawn}=require('node:child_process'),fs=require('node:fs'),assert=require('node:assert/strict');
const {launchBackgroundBrowser}=require('/Users/Zhuanz/.codex/skills/playwright-skill/lib/background-browser.cjs');
const root='/Users/Zhuanz/chat-mirror',out=root+'/work/proxy-workspace/scale';fs.mkdirSync(out,{recursive:true});
(async()=>{const browser=await launchBackgroundBrowser();const results=[];try{
 for(const count of [20,100,500]){const log=fs.openSync(out+`/${count}.log`,'w'),child=spawn(root+'/.venv/bin/python',['tests/proxy_workspace_server.py'],{cwd:root,env:{...process.env,PYTHON_DOTENV_DISABLED:'1',PROXY_TEST_NODES:String(count),PROXY_TEST_PORT:'8847'},stdio:['ignore',log,log]});let context;
 try {for(let i=0;i<100;i++){try{if((await fetch('http://127.0.0.1:8847/admin/login')).ok)break;}catch{}await new Promise(r=>setTimeout(r,100));}
 context=await browser.newContext({viewport:{width:1440,height:1000}});const page=await context.newPage();await page.goto('http://127.0.0.1:8847/admin/login');await page.locator('#admin-password').fill('test-admin-password');await page.getByRole('button',{name:'登录后台',exact:true}).click();
 const started=Date.now();await page.goto('http://127.0.0.1:8847/admin/nodes');await page.locator('.px-card').first().waitFor();const elapsed=Date.now()-started;assert.equal(await page.locator('.px-card').count(),20);assert.match(await page.locator('#px-count').innerText(),new RegExp('全池 '+count));assert(elapsed<10000,`initial render ${elapsed}ms`);
 await page.locator('#px-size').selectOption('100');assert.equal(await page.locator('.px-card').count(),Math.min(100,count));await page.locator('[data-action=select-all]').click();assert.match(await page.locator('#px-selection strong').innerText(),new RegExp(String(count)));await page.locator('#px-search').fill('no-such-node');assert.equal(await page.locator('#px-selection').isVisible(),false);assert.equal(await page.locator('.px-card').count(),0);results.push({count,initial_ms:elapsed,paged:true});
 } finally {if(context)await context.close();child.kill('SIGTERM');await new Promise(r=>child.once('exit',r));fs.closeSync(log);}}
 fs.writeFileSync(out+'/results.json',JSON.stringify(results,null,2));console.log(JSON.stringify(results));
}finally{await browser.close();}})().catch(e=>{console.error(e);process.exitCode=1});
