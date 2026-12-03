const assert=require('node:assert/strict'),path=require('node:path'),fs=require('node:fs'),os=require('node:os');
const {launchBackgroundBrowser}=require(path.join(os.homedir(),'.codex/skills/playwright-skill/lib/background-browser.cjs'));
(async()=>{
 const browser=await launchBackgroundBrowser(),site='http://127.0.0.1:8897',out=process.env.CHATSHARE_E2E_OUTPUT||'work/announcement-badge';fs.mkdirSync(out,{recursive:true});
 const errors=[];
 try{
  const ca=await browser.newContext({viewport:{width:1440,height:1000}}),cb=await browser.newContext({viewport:{width:390,height:844}});
  const a=await ca.newPage(),b=await cb.newPage();for(const p of [a,b]){p.on('pageerror',e=>errors.push(e.message));await require('../scripts/e2e/release/dialogs.cjs').install(p);}
  const dot=p=>p.locator('[data-announcement-dot]');
  for(const [p,actor] of [[a,'a'],[b,'b']]){await p.goto(site+'/fixture/login/'+actor);await dot(p).waitFor({state:'hidden'});}
  const first=(await(await a.request.post(site+'/fixture/publish/首条公告')).json()).id;
  for(const p of [a,b]){await p.reload();await dot(p).waitFor({state:'visible'});}
  assert(!(await a.locator('main').innerText()).includes(' · 置顶'));
  await a.screenshot({path:out+'/desktop-unread.png',fullPage:true});await b.screenshot({path:out+'/mobile-unread.png',fullPage:true});
  // A GET/prefetch cannot acknowledge. Only visible page execution posts rendered IDs.
  await a.request.get(site+'/announcements',{headers:{'sec-purpose':'prefetch;prerender'}});
  assert((await(await a.request.get(site+'/api/user/announcements/unread')).json()).unread);
  await a.locator('.nav-links a[href="/announcements"]').click();await dot(a).waitFor({state:'hidden'});await dot(b).waitFor({state:'visible'});
  await a.goto(site+'/dashboard');await dot(a).waitFor({state:'hidden'});
  await a.locator('.nav-links a[href="/store"]').click();await a.waitForURL('**/store');await dot(a).waitFor({state:'hidden'});
  // Ensure publication has a later timestamp; no read reset or historic deletion.
  await new Promise(r=>setTimeout(r,1100));
  const second=(await(await a.request.post(site+'/fixture/publish/最新公告')).json()).id;
  // Real production timer should surface new posts without a full reload.
  await dot(a).waitFor({state:'visible',timeout:40000});await dot(b).waitFor({state:'visible'});
  await a.locator('.nav-links a[href="/announcements"]').click();await dot(a).waitFor({state:'hidden'});
  assert.deepEqual(await a.locator('main article[data-announcement-id]').evaluateAll(ns=>ns.map(n=>n.dataset.announcementId)),[second,first]);
  assert(!(await a.locator('main').innerText()).includes('置顶'));
  await b.locator('.nav-links a[href="/announcements"]').click();await dot(b).waitFor({state:'hidden'});
  await b.screenshot({path:out+'/mobile-timeline.png',fullPage:true});assert(await b.evaluate(()=>document.documentElement.scrollWidth<=innerWidth+1));
  await a.goto(site+'/dashboard');await dot(a).waitFor({state:'hidden'});
  // Cross-tab read propagation for the same user, without touching B's state.
  const tab=await ca.newPage();await tab.goto(site+'/dashboard');
  await a.request.post(site+'/fixture/publish/第三条公告');await a.reload();await tab.reload();await dot(tab).waitFor({state:'visible'});
  await a.goto(site+'/announcements');await dot(a).waitFor({state:'hidden'});await dot(tab).waitFor({state:'hidden'});
  assert.deepEqual(errors,[]);console.log('PASS: refresh, actual read, A/B isolation, cached navigation, timed new-post alert, chronological feed, mobile, cross-tab');
 }finally{await browser.close();}
})().catch(e=>{console.error(e);process.exitCode=1;});
