/** Real-user lifecycle: normal Dashboard entry, persistent history, and isolation. */
const fs=require('node:fs'),path=require('node:path'),os=require('node:os'),assert=require('node:assert/strict');
const {launchBackgroundBrowser}=require(path.join(os.homedir(),'.codex/skills/playwright-skill/lib/background-browser.cjs'));
const input=JSON.parse(fs.readFileSync(process.argv[2],'utf8'));
const out=path.resolve(input.output);fs.mkdirSync(out,{recursive:true,mode:0o700});
assert(Array.isArray(input.actors)&&input.actors.length>=1&&input.actors.length<=2,'one or two concrete actors required');
const report={run:input.run,version:input.version,case:input.case,startedAt:new Date().toISOString(),checks:[],timings:[],passed:false};
const sessions=[],site=input.site||'https://chatshare.tv';let browser;
function save(){fs.writeFileSync(path.join(out,'results.json'),JSON.stringify(report,null,2),{mode:0o600});}
async function check(name,fn){const start=Date.now();try{const detail=await fn();report.checks.push({name,status:'PASS',durationMs:Date.now()-start,detail});save();return detail;}catch(e){report.checks.push({name,status:'FAIL',durationMs:Date.now()-start,error:String(e.message).slice(0,1000)});save();throw e;}}
async function login(page,actor){await page.goto(site+'/signin',{waitUntil:'domcontentloaded'});await page.locator('#email').fill(actor.email);await page.locator('#password').fill(actor.password);await page.getByRole('button',{name:'登录',exact:true}).click();await page.waitForURL('**/dashboard');}
async function logout(page){await page.goto(site+'/dashboard',{waitUntil:'domcontentloaded'});await page.locator('form[action="/signout"] button').click();await page.goto(site+'/dashboard',{waitUntil:'domcontentloaded'});await page.waitForURL('**/signin**');}
async function ready(page){const acknowledge=page.getByRole('button',{name:'知道了',exact:true});if(await acknowledge.isVisible().catch(()=>false))await acknowledge.click();await page.locator('#prompt-textarea').waitFor({timeout:120000});await page.waitForFunction(()=>performance.getEntriesByName('chatshare-composer-ready').length>0,null,{timeout:120000});}
async function enter(page,actor){await page.goto(site+'/dashboard',{waitUntil:'domcontentloaded'});const t=Date.now();await page.locator('a[href="'+actor.entry+'"]').first().click();await page.waitForURL(u=>u.hostname===input.tier+'.chatshare.tv',{timeout:120000,waitUntil:'domcontentloaded'});const visibleMs=Date.now()-t;await ready(page);report.timings.push({actor:actor.label,visibleMs,entryMs:Date.now()-t,network:input.network||'normal',viewport:page.viewportSize()});save();return new URL(page.url()).origin;}
async function api(page,uri){return page.evaluate(async uri=>{const r=await fetch(uri,{signal:AbortSignal.timeout(30000)});return {status:r.status,text:await r.text()};},uri);}
async function history(page){const r=await api(page,'/backend-api/conversations?offset=0&limit=100');assert.equal(r.status,200,'owned history response');return JSON.parse(r.text).items||[];}
async function contains(page,marker){await page.locator('[data-message-author-role="assistant"]').filter({hasText:marker}).first().waitFor({timeout:120000});}
async function send(page,text,marker){await ready(page);const sentAt=Date.now();const before=await page.locator('[data-message-author-role="assistant"]').count();const response=page.waitForResponse(r=>r.request().method()==='POST'&&/\/backend-(api|alt)\/(f\/)?conversation$/.test(new URL(r.url()).pathname),{timeout:120000});response.catch(()=>{});await page.locator('#prompt-textarea').fill(text);await page.getByTestId('send-button').click();assert.equal((await response).status(),200,'generation HTTP');await page.waitForFunction(n=>document.querySelectorAll('[data-message-author-role="assistant"]').length>n,before,{timeout:180000});await page.locator('[data-message-author-role="assistant"]').last().filter({hasText:marker}).waitFor({timeout:120000});report.timings.push({kind:'reply-visible',elapsedMs:Date.now()-sentAt,actor:report.currentActor});save();await page.getByTestId('stop-button').waitFor({state:'hidden',timeout:180000});}
(async()=>{save();try{browser=await launchBackgroundBrowser();
for(const actor of input.actors){report.currentActor=actor.label;const context=await browser.newContext({viewport:{width:1440,height:1000},acceptDownloads:true});const page=await context.newPage();await require('./dialogs.cjs').install(page,name=>{report.dialogs??=[];report.dialogs.push(name);save();});if(input.network==='slow'){const cdp=await context.newCDPSession(page);await cdp.send('Network.enable');await cdp.send('Network.emulateNetworkConditions',{offline:false,latency:150,downloadThroughput:200000,uploadThroughput:93750});}page.setDefaultTimeout(45000);page.on('response',r=>{if(r.status()>=400){report.httpFailures??=[];report.httpFailures.push({actor:actor.label,route:new URL(r.url()).pathname,status:r.status(),requestId:r.headers()['x-request-id'],at:new Date().toISOString()});save();}});const s={actor,context,page};sessions.push(s);
try{
await check(actor.label+':login',()=>login(page,actor));
s.origin=await check(actor.label+':LIFE-01',()=>enter(page,actor));
await check(actor.label+':chinese-and-work-policy',async()=>{
 assert.equal(await page.locator('html').getAttribute('lang'),'zh-CN');
 assert.equal(await page.locator('#client-bootstrap').first().evaluate(e=>JSON.parse(e.textContent).locale),'zh-CN');
 await page.locator('#prompt-textarea').fill('验收草稿');
 await page.locator('[data-tpp-toggle-value=work]').click();
 await page.locator('#chatshare-work-notice').waitFor();
 await page.getByRole('button',{name:'返回 Chat',exact:true}).click();
 assert.equal(await page.locator('#prompt-textarea').innerText(),'验收草稿');
 await page.getByTestId('send-button').waitFor();await page.locator('#prompt-textarea').fill('');
});
await check(actor.label+':account-surface-policy',async()=>{
 await page.locator('[data-testid="accounts-profile-button"]:visible').last().click();
 if(input.exclusive){await page.getByRole('menuitem',{name:/设置|Settings/}).waitFor();await page.keyboard.press('Escape');}
 else {await page.locator('#chatshare-account-notice').waitFor();await page.getByRole('button',{name:'继续聊天',exact:true}).click();
  for(const route of ['/settings','/projects','/backend-api/projects'])assert.equal((await api(page,route)).status,403,route);
 }
});
if(input.entryOnly){for(let i=0;i<(input.samples||3);i++)await check(actor.label+':warm-entry-'+i,()=>enter(page,actor));await page.setViewportSize({width:390,height:844});await check(actor.label+':mobile-entry',()=>enter(page,actor));continue;}
const marker='QA_'+input.run+'_'+input.case+'_'+actor.label;
s.marker=marker;const prior=new Set((await history(page)).map(r=>r.id));
await check(actor.label+':LIFE-02',()=>send(page,'这是字符串原样输出测试。请只输出以下字符串，不要增加其他内容：'+marker,marker));
await check(actor.label+':LIFE-03',()=>send(page,'上一条用户消息要求输出的字符串是什么？只原样输出该字符串。',marker));
const items=await history(page);const added=items.filter(r=>!prior.has(r.id));assert.equal(added.length,1,'exactly one new canonical conversation');s.id=added[0].id;
await page.waitForURL(u=>u.pathname==='/c/'+s.id,{timeout:30000});
await check(actor.label+':LIFE-04',async()=>{await page.goto(s.origin+'/',{waitUntil:'domcontentloaded'});await page.locator('a[href="/c/'+s.id+'"]').first().click();await contains(page,marker);});
await check(actor.label+':LIFE-05',async()=>{const r=await page.reload({waitUntil:'domcontentloaded'});assert.equal(r.status(),200);await contains(page,marker);await send(page,'再次输出本对话第一条用户消息中的测试字符串，不要附加内容。',marker);assert(new URL(page.url()).pathname==='/c/'+s.id);});
await check(actor.label+':LIFE-06',async()=>{await page.close();s.page=await context.newPage();await require('./dialogs.cjs').install(s.page);s.page.setDefaultTimeout(45000);await enter(s.page,actor);await s.page.goto(s.origin+'/c/'+s.id,{waitUntil:'domcontentloaded'});await contains(s.page,marker);await logout(s.page);await login(s.page,actor);await enter(s.page,actor);await s.page.goto(s.origin+'/c/'+s.id,{waitUntil:'domcontentloaded'});await contains(s.page,marker);await send(s.page,'只输出本对话第一条用户消息中的测试字符串。',marker);});
const sentinelDir=input.sentinelDirectory;const key=input.case+'-'+actor.label+(actor.label==='T'||actor.label==='U'?'-'+input.run:'');const sentinel=path.join(sentinelDir,key+'.json');fs.mkdirSync(sentinelDir,{recursive:true,mode:0o700});
if(fs.existsSync(sentinel)){const old=JSON.parse(fs.readFileSync(sentinel));await check(actor.label+':LIFE-07',async()=>{assert.equal(old.email,actor.email,'sentinel actor must match');await s.page.goto(s.origin+'/c/'+old.id,{waitUntil:'domcontentloaded'});await contains(s.page,old.marker);await send(s.page,'请只输出本对话第一条用户消息中的测试字符串。',old.marker);return {sourceVersion:old.version,currentVersion:input.version};});if(old.validBaseline!==true||old.version===input.version){report.checks.at(-1).status='BASELINE';report.checks.at(-1).reason='Historical content restored, but no verified earlier-release provenance';save();}}
else{report.checks.push({name:actor.label+':LIFE-07',status:'BASELINE',reason:'First persistent sentinel; cross-version proof starts with the next release'});}
// Preserve the first historical sentinel, not overwrite it with a new chat.
if(!fs.existsSync(sentinel)||JSON.parse(fs.readFileSync(sentinel)).validBaseline!==true)fs.writeFileSync(sentinel,JSON.stringify({email:actor.email,id:s.id,marker,version:input.version,run:input.run,validBaseline:false}),{mode:0o600});
if(input.extraEntries){
 await check(actor.label+':multi-entitlement-switch',async()=>{for(const entry of input.extraEntries){const alternate={...actor,entry:entry.entry};await s.page.goto(site+'/dashboard',{waitUntil:'domcontentloaded'});await s.page.locator('a[href="'+alternate.entry+'"]').first().click();await s.page.waitForURL(u=>u.hostname===entry.tier+'.chatshare.tv',{timeout:120000});await ready(s.page);assert.equal(new URL(s.page.url()).hostname,entry.tier+'.chatshare.tv');}await enter(s.page,actor);await s.page.goto(s.origin+'/c/'+s.id,{waitUntil:'domcontentloaded'});await contains(s.page,s.marker);});
}
if(input.legacySentinel){
 const legacy=JSON.parse(fs.readFileSync(input.legacySentinel));
 await check(actor.label+':trial-to-paid-continuation',async()=>{assert.equal(legacy.email,actor.email);const oldPage=await context.newPage();try{await oldPage.goto(s.origin+'/c/'+legacy.id,{waitUntil:'domcontentloaded'});await contains(oldPage,legacy.marker);await send(oldPage,'只输出本对话第一条用户消息中的测试字符串。',legacy.marker);await s.page.goto(s.origin+'/c/'+s.id,{waitUntil:'domcontentloaded'});await send(s.page,'只输出本对话第一条用户消息中的测试字符串。',s.marker);await contains(oldPage,legacy.marker);}finally{await oldPage.close();}});
}
await check(actor.label+':mobile',async()=>{await s.page.setViewportSize({width:390,height:844});await enter(s.page,actor);assert(await s.page.locator('#prompt-textarea').isVisible());assert(await s.page.evaluate(()=>document.documentElement.scrollWidth<=innerWidth+1));await s.page.screenshot({path:path.join(out,actor.label+'-mobile.png')});});
for(let i=0;i<3;i++)await check(actor.label+':warm-entry-'+i,()=>enter(s.page,actor));
if(input.full)await check(actor.label+':LIFE-08-network-recovery',async()=>{
 await s.page.goto(s.origin+'/c/'+s.id,{waitUntil:'domcontentloaded'});await contains(s.page,marker);
 await context.setOffline(true);
 try {await api(s.page,'/backend-api/conversation/'+s.id);throw new Error('Offline request unexpectedly succeeded');}
 catch(error){assert(!String(error).includes('unexpectedly succeeded'));}
 finally{await context.setOffline(false);}
 await s.page.reload({waitUntil:'domcontentloaded'});await contains(s.page,marker);await ready(s.page);
});

report.actors??=[];report.actors.push({label:actor.label,id:s.id,marker});save();
}catch(error){report.actorFailures??=[];report.actorFailures.push({label:actor.label,error:String(error.message)});await s.page.screenshot({path:path.join(out,actor.label+'-failure.png'),timeout:5000}).catch(()=>{});save();}
}
assert(!report.actorFailures?.length,'One or more actor lifecycles failed; inspect actorFailures');
if(input.mountProbe){const {execFileSync}=require('node:child_process');execFileSync(input.mountProbe.command,input.mountProbe.args,{timeout:90000,stdio:'pipe'});const receipt=JSON.parse(fs.readFileSync(input.mountProbe.receipt));const ids=receipt.actors.map(a=>a.mounts[input.mountProbe.entitlement||a.entitlements.find(e=>e.tier===input.tier)?.entitlement_id]);input.sameUpstreamVerified=ids.length===2&&ids.every(Boolean)&&new Set(ids).size===1;}
if(input.nonOwner){await check('ISO-04',async()=>{
 const victim=sessions[0],context=await browser.newContext(),other=await context.newPage();
 try{await login(other,input.nonOwner);await enter(other,input.nonOwner);await other.goto(victim.origin+'/c/'+victim.id,{waitUntil:'domcontentloaded'});
 const response=await api(other,'/backend-api/conversation/'+victim.id);assert([401,403,404].includes(response.status));
 assert(!response.text.includes(victim.marker));assert(!(await other.locator('body').innerText()).includes(victim.marker));
 }finally{await context.close();}
});}
if(input.isolation&&!input.entryOnly){assert.equal(sessions.length,2);assert(input.sameUpstreamVerified,'same upstream prerequisite must be verified from the resource receipt');
for(const own of sessions){const other=sessions.find(s=>s!==own);await check(own.actor.label+':ISO-01-02',async()=>{assert(!(await history(own.page)).some(r=>r.id===other.id));const search=await api(own.page,'/backend-api/conversations?offset=0&limit=100&query='+encodeURIComponent(other.marker));assert.equal(search.status,200);assert(!search.text.includes(other.id));for(const prefix of ['/backend-api/conversation/','/backend-alt/conversation/']){const r=await api(own.page,prefix+other.id);assert([403,404].includes(r.status));assert(!r.text.includes(other.marker));}await own.page.goto(own.origin+'/c/'+other.id,{waitUntil:'domcontentloaded'});assert(!(await own.page.locator('body').innerText()).includes(other.marker));await own.page.goto(own.origin+'/c/'+own.id,{waitUntil:'domcontentloaded'});await contains(own.page,own.marker);});}
await check('ISO-03',async()=>{const [a,b]=sessions;const stale=await a.context.newPage();await stale.goto(a.origin+'/c/'+a.id,{waitUntil:'domcontentloaded'});await contains(stale,a.marker);await logout(a.page);await login(a.page,b.actor);await enter(a.page,b.actor);const rows=await history(a.page);assert(rows.some(r=>r.id===b.id));assert(!rows.some(r=>r.id===a.id));await stale.reload({waitUntil:'domcontentloaded'});assert(!(await stale.locator('body').innerText()).includes(a.marker));const denied=await api(a.page,'/backend-api/conversation/'+a.id);assert([403,404].includes(denied.status));assert(!denied.text.includes(a.marker));await stale.close();});
}
report.passed=true;
}catch(e){report.error=String(e.message).slice(0,1600);process.exitCode=1;for(const s of sessions){await s.page.screenshot({path:path.join(out,s.actor.label+'-failure.png'),timeout:5000}).catch(()=>{});}}
finally{for(const s of sessions){try{await logout(s.page);}catch(e){report.cleanupError=true;report.passed=false;process.exitCode=1;}}if(browser)await browser.close();report.completedAt=new Date().toISOString();const samples=report.timings.filter(x=>Number.isFinite(x.entryMs)).map(x=>x.entryMs).sort((a,b)=>a-b);report.performance={samples:samples.length,maximumMs:samples.length?Math.max(...samples):null,medianMs:samples.length?samples[Math.floor(samples.length/2)]:null};if(samples.length>=30)report.performance.p95Ms=samples[Math.ceil(samples.length*.95)-1];save();console.log(JSON.stringify({case:input.case,passed:report.passed,error:report.error,checks:report.checks.length}));}
})();
