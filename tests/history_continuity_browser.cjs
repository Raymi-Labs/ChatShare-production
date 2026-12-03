const fs=require('node:fs'),assert=require('node:assert/strict'),path=require('node:path'),os=require('node:os');
const {launchBackgroundBrowser}=require(path.join(os.homedir(),'.codex/skills/playwright-skill/lib/background-browser.cjs'));
const base='http://127.0.0.1:8856',out=path.resolve(process.env.CHATSHARE_E2E_OUTPUT||'work/history-continuity/browser');fs.mkdirSync(out,{recursive:true});
(async()=>{const browser=await launchBackgroundBrowser(),checks=[];try{
 const context=await browser.newContext({viewport:{width:1440,height:1000}}),page=await context.newPage(),errors=[];page.on('pageerror',e=>errors.push(e.message));
 async function actor(value){await context.addCookies([{name:'fixture-session',value,url:base}]);}
 await actor('A-trial');await page.goto(base);await page.getByRole('link',{name:'A trial notes'}).click();const old=page.url();
 await actor('A-paid');await page.goto(base);await page.getByRole('link',{name:'【试用】A trial notes'}).click();await page.locator('#chatshare-continuation-notice').waitFor();
 await page.getByRole('button',{name:'发送',exact:true}).click();await page.waitForFunction(()=>document.querySelector('#result').textContent.includes('welfare'));
 await page.getByRole('button',{name:'文件',exact:true}).click();await page.waitForFunction(()=>document.querySelector('#result').textContent.includes('welfare'));
 checks.push('trial to paid retains old thread and routes send/files to original account');
 await page.screenshot({path:out+'/desktop.png'});await page.setViewportSize({width:390,height:844});await page.screenshot({path:out+'/mobile.png'});assert.equal(await page.evaluate(()=>document.documentElement.scrollWidth>innerWidth),false);
 const fresh=await context.newPage();await fresh.goto(base);await fresh.getByRole('button',{name:'发送',exact:true}).click();await fresh.waitForFunction(()=>document.querySelector('#result').textContent.includes('formal'));
 await page.getByRole('button',{name:'发送',exact:true}).click();await page.waitForFunction(()=>document.querySelector('#result').textContent.includes('welfare'));checks.push('concurrent old/new tabs retain separate accounts');
 await page.getByRole('link',{name:'新对话',exact:true}).click();await page.waitForURL(base+'/');assert.equal(await page.locator('#chatshare-continuation-notice').count(),0);
 await actor('B-paid');await page.goto(base);assert.equal(await page.getByRole('link',{name:/A trial notes/}).count(),0);const cid=old.split('/').pop();assert.equal(await page.evaluate(async cid=>(await fetch('/backend-api/conversation/'+cid)).status,cid),404);checks.push('foreign list and detail denied after same-browser switch');
 assert.deepEqual(errors,[]);checks.push('desktop/mobile notice, new-chat reset and no JS errors');fs.writeFileSync(out+'/results.json',JSON.stringify({passed:true,checks},null,2));console.log(JSON.stringify({passed:true,checks}));
}finally{await browser.close();}})().catch(e=>{console.error(e.message);process.exitCode=1});
