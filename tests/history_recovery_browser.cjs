// IR-05: only the requested history failure gets a manual same-origin recovery.
const fs = require('node:fs'), path = require('node:path'), os = require('node:os');
const http = require('node:http'), assert = require('node:assert/strict');
const {execFileSync} = require('node:child_process');
const {launchBackgroundBrowser} = require(path.join(os.homedir(), '.codex/skills/playwright-skill/lib/background-browser.cjs'));
const dir = process.argv[2], cid = '11111111-2222-4333-8444-555555555555';
const other = '99999999-2222-4333-8444-555555555555';
const canonical = '/c/' + cid, body = '{"detail":"synthetic history rate limit"}';
const fixtures = new Map();
const server = http.createServer((req, res) => {
  const f = fixtures.get(req.headers.cookie?.match(/fixture=([^;]+)/)?.[1]);
  if (!f) {res.writeHead(404).end();return;}
  if (req.url.startsWith('/c/') || req.url === '/' || req.url === '/other-page') {
    f.documents.push(req.url);res.writeHead(200, {'Content-Type':'text/html; charset=utf-8'});
    res.end(fs.readFileSync(path.join(dir, 'index.html')));return;
  }
  if (/^\/backend-(api|alt)\/(models|conversation\/init)(\?|$)/.test(req.url)) {
    res.writeHead(200, {'Content-Type':'application/json'});res.end(req.url.includes('/models') ? '{"models":[{"slug":"example-chat"}]}' : '{"default_model_slug":"example-chat"}');return;
  }
  if (req.url === '/backend-api/chatshare/feature-quotas') {res.writeHead(200, {'Content-Type':'application/json'});res.end('{}');return;}
  if (req.url.startsWith('/backend-')) {
    f.calls.push({method:req.method,path:req.url});
    const headers = {'Content-Type':'application/json'};
    if (f.hint !== null) headers['Retry-After'] = f.hint;
    const reply = () => {res.writeHead(f.status,headers);res.end(f.status === 200 ? JSON.stringify({conversation_id:req.url.split('/').pop(),conversation_origin:null,mapping:{}}) : body);};
    if (f.slow) setTimeout(reply,250);else reply();
    return;
  }
  res.writeHead(204).end();
});
const rows = () => execFileSync('/bin/ps', ['-axo','pid=,command='], {encoding:'utf8'})
  .split('\n').map(line => line.trim().match(/^(\d+)\s+(.+)$/)).filter(Boolean)
  .filter(row => /Chrome|Chromium/.test(row[2]) && /codex-background-chrome-/.test(row[2]));
const sleep = ms => new Promise(resolve => setTimeout(resolve,ms));
(async () => {
  await new Promise(resolve => server.listen(0,'127.0.0.1',resolve));
  const origin = 'http://127.0.0.1:' + server.address().port;
  const before = new Set(rows().map(row => row[1]));
  let browser, owned=[]; const failures=[]; let passed=0;
  try {
    browser = await launchBackgroundBrowser();
    owned = rows().filter(row => !before.has(row[1])).map(row => row[1]);
    async function scenario(name, options, run) {
      const f = {status:429,hint:'30',calls:[],documents:[],...options};fixtures.set(name,f);
      const context = await browser.newContext({viewport:options.mobile ? {width:390,height:844} : {width:1440,height:1000}});
      try {
        await context.addCookies([{name:'fixture',value:name,url:origin}]);
        const p=await context.newPage(); await p.clock.install();
        // Audit scheduling without depending on production timer variable names.
        await p.addInitScript(() => {
          const active=new Set();window.activeRecoveryTestTimers=active;
          for (const [setName,clearName,repeat] of [['setTimeout','clearTimeout',false],['setInterval','clearInterval',true]]) {
            const set=window[setName].bind(window),clear=window[clearName].bind(window);
            window[setName]=(fn,ms,...args)=>{let id;id=set(()=>{if(!repeat)active.delete(id);if(typeof fn==='function')fn(...args);else (0,eval)(fn);},ms);active.add(id);return id;};
            window[clearName]=id=>{active.delete(id);clear(id);};
          }
        });
        await p.goto(origin+canonical);
        await p.clock.runFor(1000);
        await run(p,f);
        passed++;console.log('PASS '+name);
      } catch(error) {failures.push(name+': '+error.message);console.error('FAIL '+name+': '+error.message+' calls='+JSON.stringify(f.calls));}
      finally {await context.close();fixtures.delete(name);}
    }
    async function failHistory(p,url,{redirect=true,method='GET'}={}) {
      return p.evaluate(async ({url,redirect,method})=>{
        const r=await fetch(url,{method});const result={status:r.status,body:await r.text(),hint:r.headers.get('Retry-After')};
        if(redirect){history.replaceState({},'', '/');document.querySelector('#root').replaceChildren();}
        return result;
      },{url,redirect,method});
    }
    const recovery = p => p.getByText('重新打开此会话',{exact:true});
    for(const prefix of ['backend-api/conversation','backend-api/conversations','backend-alt/conversation','backend-alt/conversations']) {
      await scenario('recover-'+prefix.replace('/','-'),{mobile:prefix==='backend-alt/conversations'},async(p,f)=>{
        const r=await failHistory(p,'/'+prefix+'/'+cid);
        assert.equal(r.status,429);assert.equal(r.body,body);assert.equal(r.hint,'30');
        assert.equal(new URL(p.url()).pathname,'/');
        const link=recovery(p);assert.equal(await link.count(),1,'original conversation recovery survives official root replacement');
        assert.match(await p.locator('body').innerText(),/30\s*秒/);
        await link.evaluate(el=>el.click());
        assert.equal(f.documents.length,1,'waiting action cannot navigate early');
        await p.screenshot({path:path.join(dir,prefix.replace('/','-')+'.png'),fullPage:true});
        await p.clock.fastForward(31_000);await sleep(30);
        assert.equal(f.calls.length,1,'countdown cannot automatically read history or generate');
        assert.equal(f.documents.length,1,'countdown cannot automatically navigate');
        assert.equal(await p.evaluate(()=>document.documentElement.scrollWidth<=innerWidth),true);
        await link.click();await p.waitForURL(origin+canonical);
        assert.deepEqual(f.documents,[canonical,canonical],'only user click reopens original same-origin URL');
        assert.equal(f.calls.length,1);
      });
    }
    await scenario('503-valid-wait', {status:503,hint:'30'}, async(p,f)=>{
      const r=await failHistory(p,'/backend-api/conversation/'+cid);
      assert.equal(r.status,503);assert.equal(r.body,body);
      assert.equal(await recovery(p).count(),1);
      await p.clock.fastForward(31_000);assert.equal(f.calls.length,1);
      await recovery(p).click();await p.waitForURL(origin+canonical);
    });
    for(const [name,options,url,method] of [
      ...[401,403,404].map(status=>['status-'+status,{status},'/backend-api/conversation/'+cid]),
      ['503-no-hint',{status:503,hint:null},'/backend-api/conversation/'+cid],
      ['503-invalid-hint',{status:503,hint:'NaN'},'/backend-api/conversation/'+cid],
      ['other-conversation',{},'/backend-api/conversation/'+other],
      ['list',{},'/backend-api/conversations'],
      ['stream-status',{},'/backend-api/conversation/'+cid+'/stream_status'],
      ['detail-post',{},'/backend-api/conversation/'+cid,'POST'],
    ]) await scenario(name,options,async(p,f)=>{
      const r=await failHistory(p,url,{redirect:false,method});
      assert.equal(r.status,f.status);assert.equal(r.body,body);
      await p.clock.fastForward(31_000);
      assert.equal(await recovery(p).count(),0,'non-target error cannot offer conversation recovery');
      assert.equal(f.calls.length,1);assert.deepEqual(f.documents,[canonical]);
    });
    await scenario('cross-origin',{},async(p,f)=>{
      await p.route('https://other.invalid/**',route=>route.fulfill({status:429,headers:{'Access-Control-Allow-Origin':'*','Access-Control-Expose-Headers':'Retry-After','Retry-After':'30'},body}));
      const r=await failHistory(p,'https://other.invalid/backend-api/conversation/'+cid,{redirect:false});
      assert.equal(r.status,429);assert.equal(r.body,body);
      await p.clock.fastForward(31_000);assert.equal(await recovery(p).count(),0);assert.equal(f.calls.length,0);
    });
    await scenario('cancelled-fetch',{slow:true},async(p,f)=>{
      const result=await p.evaluate(async url=>{const c=new AbortController();const pending=fetch(url,{signal:c.signal}).catch(e=>e.name);c.abort();return await pending;},'/backend-api/conversation/'+cid);
      assert.equal(result,'AbortError');await sleep(300);await p.clock.fastForward(31_000);
      assert.equal(await recovery(p).count(),0);assert.deepEqual(f.documents,[canonical]);
    });
    await scenario('same-conversation-fallback-clears-notice',{},async(p,f)=>{
      await failHistory(p,'/backend-api/conversations/'+cid,{redirect:false});
      assert.equal(await recovery(p).count(),1);
      f.status=200;f.hint=null;
      await failHistory(p,'/backend-api/conversation/'+other,{redirect:false});
      assert.equal(await recovery(p).count(),1,'another conversation success cannot clear original recovery');
      await failHistory(p,'/backend-api/conversation/'+cid,{redirect:false});
      assert.equal(await recovery(p).count(),0,'successful same-CID fallback removes obsolete wait notice');
      await p.clock.fastForward(31_000);assert.equal(f.calls.length,3);assert.deepEqual(f.documents,[canonical]);
    });
    for(const action of ['close','pagehide']) await scenario('cleanup-'+action,{},async(p,f)=>{
      const baseline=await p.evaluate(()=>Array.from(activeRecoveryTestTimers));
      await failHistory(p,'/backend-api/conversation/'+cid);
      assert.equal(await recovery(p).count(),1);
      const added=await p.evaluate(base=>Array.from(activeRecoveryTestTimers).filter(id=>!base.includes(id)),baseline);
      if(action==='close') await p.getByRole('button',{name:'关闭',exact:true}).click();
      else await p.evaluate(()=>window.dispatchEvent(new PageTransitionEvent('pagehide')));
      const remaining=await p.evaluate(ids=>ids.filter(id=>activeRecoveryTestTimers.has(id)),added);
      assert.deepEqual(remaining,[],'dismissal/leaving must release recovery timers');
      await p.clock.fastForward(31_000);assert.equal(await recovery(p).count(),0);
      assert.equal(f.calls.length,1);assert.deepEqual(f.documents,[canonical]);
    });
  } finally {
    if(browser)await browser.close();server.closeAllConnections();await new Promise(resolve=>server.close(resolve));
    for(let n=0;n<20&&rows().some(row=>owned.includes(row[1]));n++)await sleep(100);
    assert.deepEqual(rows().filter(row=>owned.includes(row[1])).map(row=>row[1]),[],'task browser cleanup');
    console.log('CLEAN browser processes');
  }
  console.log('RESULT '+passed+' passed, '+failures.length+' failed');
  assert.equal(failures.length,0,failures.join('\n'));
})().catch(error=>{console.error(error);process.exitCode=1;});
