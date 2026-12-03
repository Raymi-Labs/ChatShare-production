/** Stable two-actor, background-headful production acceptance. No account creation. */
const fs = require('node:fs');
const path = require('node:path');
const os = require('node:os');
const assert = require('node:assert/strict');
const ROOT = path.resolve(__dirname, '../..');
const cases = require('./fixtures/cases.json');
const credentialPath = process.env.CHATSHARE_E2E_ACCOUNTS || path.join(os.homedir(), '.chatshare-ops/session-isolation/accounts.json');
const actors = JSON.parse(fs.readFileSync(credentialPath, 'utf8'));
assert.deepEqual(actors.map(x => x.label).sort(), cases.actors, 'Use exactly the canonical A/B accounts');
assert(actors.every(x => x.email && x.password) && actors[0].email !== actors[1].email);
const SITE = process.env.CHATSHARE_E2E_SITE || 'https://chatshare.tv';
const runId = process.env.CHATSHARE_E2E_RUN || new Date().toISOString().replace(/[^0-9]/g, '');
assert(/^[a-zA-Z0-9_-]+$/.test(runId));
const OUT = path.resolve(process.env.CHATSHARE_E2E_OUTPUT || path.join(ROOT, 'work/e2e', runId));
fs.mkdirSync(OUT, { recursive: true, mode: 0o700 });
const selected = new Set((process.env.CHATSHARE_E2E_SUITES || 'pages,mirrors').split(','));
const tiers = (process.env.CHATSHARE_E2E_TIERS || cases.tiers.join(',')).split(',');
assert(tiers.every(x => cases.tiers.includes(x)));
const { launchBackgroundBrowser } = require(process.env.CHATSHARE_BACKGROUND_LAUNCHER || path.join(os.homedir(), '.codex/skills/playwright-skill/lib/background-browser.cjs'));
const entryKind = process.env.CHATSHARE_E2E_ENTRY_KIND || 'test';
assert(['test','promotion'].includes(entryKind));
const result = { entryKind, runId, startedAt: new Date().toISOString(), site: SITE, checks: [], tiers: {}, passed: false };
function save() { fs.writeFileSync(path.join(OUT, 'results.json'), JSON.stringify(result, null, 2), {mode:0o600}); }
function record(name, data={}) { result.checks.push({name, ...data}); save(); console.log(JSON.stringify({passed:name, ...data})); }
async function login(page, actor) {
  await page.goto(SITE+'/signin', {waitUntil:'domcontentloaded'});
  await page.locator('#email').fill(actor.email);
  await page.locator('#password').fill(actor.password);
  await page.getByRole('button', {name:'登录', exact:true}).click();
  await page.waitForURL('**/dashboard', {timeout:60000});
  await page.locator('main h1').waitFor();
}
async function signout(page) {
  await page.goto(SITE+'/dashboard', {waitUntil:'domcontentloaded',timeout:25000});
  await page.locator('form[action="/signout"] button').first().click();
  await page.waitForURL(url=>url.origin===SITE && (url.pathname==='/' || url.pathname==='/signin'), {waitUntil:'domcontentloaded',timeout:25000});
  // The public homepage is now a valid logout destination. Prove revocation
  // at the protected dashboard instead of assuming the old redirect chain.
  await page.goto(SITE+'/dashboard',{waitUntil:'domcontentloaded',timeout:25000});
  await page.waitForURL('**/signin**', {waitUntil:'domcontentloaded',timeout:25000});
  await page.locator('#password').waitFor();
}
async function api(page, uri) {
  return page.evaluate(async uri => {const r=await fetch(uri,{signal:AbortSignal.timeout(30000)});return {status:r.status,text:await r.text()};},uri);
}
async function history(page, query='') {
  const r=await api(page,'/backend-api/conversations?offset=0&limit=100'+query);
  assert.equal(r.status,200,'history must load');
  return JSON.parse(r.text).items || [];
}
async function enter(page, tier) {
  await page.goto(SITE+'/dashboard',{waitUntil:'domcontentloaded'});
  await page.locator('a[href="/chat/enter/'+(tier==='free'?'free':entryKind==='promotion'?'promotion-'+tier:'test:'+tier)+'"]').first().click();
  const origin = process.env['CHATSHARE_E2E_'+tier.toUpperCase()+'_ORIGIN'] || 'https://'+tier+'.chatshare.tv';
  await page.waitForURL(origin+'/**',{waitUntil:'domcontentloaded',timeout:120000});
  await page.locator('#prompt-textarea').waitFor({timeout:120000});
  await page.waitForFunction(()=>performance.getEntriesByName('chatshare-composer-ready').length>0,null,{timeout:120000});
  return origin;
}
(async()=>{
  const browser=await launchBackgroundBrowser();
  const sessions={};
  try {
    for(const actor of actors) {
      const context=await browser.newContext({viewport:cases.viewports[0]});
      context.on('requestfailed', request => {
        const url = new URL(request.url());
        const category = ['/backend-api/conversations','/backend-api/conversation','/backend-alt/conversation','/assets/','/cdn/assets/'].find(x => url.pathname.startsWith(x)) || 'other';
        (result.networkFailures ||= []).push({actor: actor.label, host: url.hostname, category, protocol: url.protocol,
          at: new Date().toISOString(),
          error: request.failure()?.errorText || 'unknown'});
      });
      if (process.env.CHATSHARE_E2E_CAPTURE_STREAMS === '1') {
        await context.exposeBinding('chatshareCaptureChunk', (_source, stream, chunk) => {
          assert(/^[a-f0-9-]+$/.test(stream));
          fs.appendFileSync(path.join(OUT, actor.label + '-' + stream + '.sse'), chunk, {mode: 0o600});
        });
        await context.addInitScript(() => {
          const original = window.fetch;
          window.fetch = async function(input, init) {
            const response = await original.call(this, input, init);
            const url = new URL(input instanceof Request ? input.url : input, location.href);
            if (/\/backend-(?:api|alt)\/(?:f\/)?conversation$/.test(url.pathname) && response.headers.get('content-type')?.includes('text/event-stream')) {
              const copy = response.clone(), stream = crypto.randomUUID();
              (async () => {
                const reader = copy.body.getReader(), decoder = new TextDecoder();
                while (true) {
                  const chunk = await reader.read();
                  await window.chatshareCaptureChunk(stream, decoder.decode(chunk.value || new Uint8Array(), {stream: !chunk.done}));
                  if (chunk.done) break;
                }
              })().catch(() => {}); // Partial captures remain useful after navigation/abort.
            }
            return response;
          };
        });
      }
      const page=await context.newPage(); page.setDefaultTimeout(45000);
      sessions[actor.label]={context,page,mirrors:{}};
      await login(page,actor); record('password-login',{actor:actor.label});
      if(selected.has('pages')) {
        const errors=[]; const onError=e=>errors.push(e.message); page.on('pageerror',onError);
        for(const viewport of cases.viewports) {
          await page.setViewportSize(viewport);
          for(const uri of cases.userPages) {
            const response=await page.goto(SITE+uri,{waitUntil:'domcontentloaded'});
            assert.equal(response.status(),200,uri);
            await page.locator('main h1').waitFor();
            assert(await page.locator('main').innerText(),uri+' has content');
            assert(await page.evaluate(()=>document.documentElement.scrollWidth<=innerWidth+1),uri+' overflow');
            assert(await page.locator('.nav-links a[href="/benefits"]').isVisible(),'visible first-class benefits nav');
            await page.screenshot({path:path.join(OUT,actor.label+'-'+viewport.width+'-'+uri.slice(1)+'.png'),fullPage:true});
            record('page',{actor:actor.label,uri,width:viewport.width});
          }
        }
        assert.deepEqual(errors,[],'website JS errors'); page.off('pageerror',onError);
        await page.setViewportSize(cases.viewports[0]);
      }
    }
    if(selected.has('mirrors')) {
      const prompt=fs.readFileSync(path.join(__dirname,'fixtures/message.txt'),'utf8');
      for(const tier of tiers) {
        const trial=result.tiers[tier]={actors:{}};
        for(const actor of actors) {
          const holder=sessions[actor.label]; const page=await holder.context.newPage();
          holder.mirrors[tier]=page;
          page.setDefaultTimeout(45000); console.log('ENTER '+tier+' '+actor.label);
          const origin=await enter(page,tier); console.log('READY '+tier+' '+actor.label);
          const marker='CS_'+tier.toUpperCase()+'_'+actor.label+'_'+runId;
          const before=new Set((await history(page)).map(x=>x.id));
          console.log('HISTORY '+tier+' '+actor.label);
          await page.locator('#prompt-textarea').fill(prompt.replace('{{marker}}',marker));
          const responseReady=page.waitForResponse(response => response.request().method()==='POST' &&
            /\/backend-(?:api|alt)\/(?:f\/)?conversation$/.test(new URL(response.url()).pathname), {timeout:120000});
          await page.getByTestId('send-button').click();
          const generationResponse=await responseReady;
          assert.equal(generationResponse.status(),200,'generation response must succeed');
          console.log('RESPONSE '+tier+' '+actor.label);
          await page.locator('[data-message-author-role="assistant"]').filter({hasText:marker}).waitFor({timeout:180000});
          await page.getByTestId('stop-button').waitFor({state:'hidden',timeout:120000});
          // Pro can render its reply before replacing the optimistic URL. Verify
          // ownership and wait for that canonical route, not an arbitrary delay.
          // SSE can remain open after completion, so transport EOF is not an oracle.
          const added=(await history(page)).filter(x=>!before.has(x.id));
          assert.equal(added.length,1,'one owned conversation must be recorded');
          const id=added[0].id;
          await page.waitForURL(url=>url.pathname==='/c/'+id,{timeout:30000});
          trial.actors[actor.label]={id,marker,origin}; save();
          const restored=await page.reload({waitUntil:'domcontentloaded'});
          assert.equal(restored.status(),200,'owned conversation HTML reload must succeed');
          await page.locator('[data-message-author-role="assistant"]').filter({hasText:marker}).waitFor({timeout:120000});
          await page.goto(origin+'/',{waitUntil:'domcontentloaded'});
          await page.locator('a[href="/c/'+id+'"]').first().click({timeout:90000});
          await page.locator('[data-message-author-role="assistant"]').filter({hasText:marker}).waitFor({timeout:90000});
          await page.screenshot({path:path.join(OUT,tier+'-'+actor.label+'-own.png')});
          record('real-reply-reload-history',{tier,actor:actor.label});
        }
        for(const actor of actors) {
          const other=actors.find(x=>x.label!==actor.label), own=trial.actors[actor.label], foreign=trial.actors[other.label];
          const page=sessions[actor.label].mirrors[tier];
          for(const q of ['', '&query='+encodeURIComponent(foreign.marker)]) assert(!(await history(page,q)).some(x=>x.id===foreign.id),'foreign history exposed');
          for(const prefix of ['/backend-api/conversation/','/backend-alt/conversation/']) {
            const r=await api(page,prefix+foreign.id); assert([403,404].includes(r.status),'foreign API read must be denied');assert(!r.text.includes(foreign.marker));
          }
          await page.goto(own.origin+'/c/'+foreign.id,{waitUntil:'domcontentloaded'});
          await page.waitForFunction(()=>!document.querySelector('[data-message-author-role="assistant"]'),null,{timeout:30000});
          assert(!(await page.locator('body').innerText()).includes(foreign.marker));
          const denial=await api(page,'/backend-api/conversation/'+foreign.id);assert([403,404].includes(denial.status));
          await page.screenshot({path:path.join(OUT,tier+'-'+actor.label+'-foreign-denied.png')});
          await page.goto(own.origin+'/c/'+own.id,{waitUntil:'domcontentloaded'});
          await page.locator('[data-message-author-role="assistant"]').filter({hasText:own.marker}).waitFor({timeout:90000});
          record('bidirectional-isolation',{tier,actor:actor.label});
        }
      }
      // One context retains browser cache/cookies while the site switches A to B.
      const page=sessions.A.page;
      await signout(page); await login(page,actors.find(x=>x.label==='B'));
      for(const tier of tiers) {
        await enter(page,tier);
        const items=await history(page);
        assert(items.some(x=>x.id===result.tiers[tier].actors.B.id));
        assert(!items.some(x=>x.id===result.tiers[tier].actors.A.id));
        record('same-browser-account-switch',{tier});
      }
    }
    result.passed=true;
  } catch(error) {
    for(const [label,holder] of Object.entries(sessions)) for(const [tier,p] of Object.entries(holder.mirrors)) {
      try {
        const diagnostic=await p.evaluate(()=>({path:location.pathname,assistant:[...document.querySelectorAll('[data-message-author-role="assistant"]')].map(x=>({text:x.textContent,html:x.innerHTML})),errors:[...document.querySelectorAll('[role="alert"]')].map(x=>x.textContent)}));
        if(diagnostic.path.startsWith('/c/')) diagnostic.history=await api(p,'/backend-api/conversation/'+diagnostic.path.slice(3));
        fs.writeFileSync(path.join(OUT,'failure-'+label+'-'+tier+'.json'),JSON.stringify(diagnostic),{mode:0o600});
      }catch{}
      await p.screenshot({path:path.join(OUT,'failure-'+label+'-'+tier+'.png'),timeout:5000}).catch(()=>{});
    }
    result.error=String(error.message).replaceAll(actors[0].email,'actor A').replaceAll(actors[1].email,'actor B');
    console.error(result.error); process.exitCode=1;
  } finally {
    for(const [label,holder] of Object.entries(sessions)) {
      try {await signout(holder.page);record('logout',{actor:label});} catch {record('logout-needs-verification',{actor:label});result.passed=false;process.exitCode=1;}
    }
    await browser.close();result.completedAt=new Date().toISOString();save();
  }
})();
