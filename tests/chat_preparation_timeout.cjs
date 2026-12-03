const fs = require('node:fs'), path = require('node:path'), os = require('node:os');
const http = require('node:http'), assert = require('node:assert/strict');
const {launchBackgroundBrowser} = require(path.join(os.homedir(), '.codex/skills/playwright-skill/lib/background-browser.cjs'));
const sleep = ms => new Promise(resolve => setTimeout(resolve, ms));
async function until(fn, timeout = 4200) {
  const end = Date.now() + timeout;
  while (Date.now() < end) { if (await fn()) return; await sleep(25); }
  throw new Error('request did not settle within bounded initialization budget');
}
const fixtures = new Map();
const server = http.createServer((req, res) => {
  const u = new URL(req.url, 'http://localhost'), id = req.headers.cookie?.match(/fixture=([^;]+)/)?.[1];
  const f = fixtures.get(id);
  if (!f) { res.writeHead(404).end(); return; }
  if (['/favicon.ico','/diagnostics/client'].includes(u.pathname)) { res.writeHead(204).end(); return; }
  if (u.pathname === '/') { res.setHeader('Content-Type', 'text/html; charset=utf-8'); res.end(f.html); return; }
  const kind = u.pathname.endsWith('/init') ? 'init' : u.pathname.endsWith('/models') ? 'models' : 'other';
  const targeted = u.searchParams.has('probe');
  const call = {url:req.url, kind, targeted, closed:false, at:Date.now()}; f.calls.push(call);
  res.on('close', () => { call.closed = true; });
  const ok = () => {res.setHeader('Content-Type', 'application/json');res.setHeader('X-Probe', 'preserved');res.end(JSON.stringify(kind === 'init' ? {default_model_slug:'current'} : {models:[{slug:'current'}]}));};
  if (!targeted || f.mode === 'ok') { ok(); return; }
  if (f.mode === 'headers') return;
  if (f.mode === 'body') {res.writeHead(200, {'Content-Type':'application/json'});res.write('{');return;}
  if (typeof f.mode === 'number') {res.writeHead(f.mode, {'Content-Type':'application/json'});res.end('{"error":"denied"}');return;}
  if (f.mode === 'slow') {
    res.writeHead(200, {'Content-Type':'text/event-stream'});res.write('data: first\n\n');
    setTimeout(() => res.end('data: last\n\n'), 650);return;
  }
});
async function start(page, kind, extra = {}) {
  await page.evaluate(({kind,extra}) => {
    window.outcome = {state:'pending'}; window.ctrl = new AbortController();
    const url = '/backend-api/' + (kind === 'init' ? 'conversation/init' : kind) + '?probe=1';
    fetch(url, {signal:ctrl.signal, ...(kind === 'init' ? {method:'POST',body:'{}'} : {}), ...extra})
      .then(async r => {const text = await r.text(); window.outcome={state:'success',text,status:r.status,header:r.headers.get('X-Probe')};})
      .catch(e => {window.outcome={state:'error',name:e.name};});
  }, {kind,extra});
}
(async () => {
  await new Promise(resolve => server.listen(0, '127.0.0.1', resolve));
  const origin = 'http://127.0.0.1:' + server.address().port;
  let browser; const failures = [];
  try {
    browser = await launchBackgroundBrowser();
    async function scenario(name, contextName, mode, run) {
      if (process.env.PREPARATION_CASE && name !== process.env.PREPARATION_CASE) return;
      const context = await browser.newContext();
      const fixture = {html:fs.readFileSync(path.join(process.argv[2], contextName + '.html'), 'utf8'), mode, calls:[]};
      fixtures.set(name, fixture);
      try {
        await context.addCookies([{name:'fixture',value:name,url:origin}]);
        // Change only the initialization budget's clock, not network behavior, retry delay or generation.
        await context.addInitScript(accelerate => {
          const set = window.setTimeout.bind(window);
          window.setTimeout = (fn, ms, ...args) => set(fn, accelerate && ms === 15000 ? 300 : ms, ...args);
        }, name !== 'normal-and-single-reuse');
        const p = await context.newPage(); await p.goto(origin);
        await run(p, fixture);
        console.log('PASS ' + name);
      } catch (e) { failures.push(name + ': ' + e.message); console.error('FAIL ' + name + ': ' + e.message); }
      finally { await context.close(); fixtures.delete(name); }
    }
    for (const contextName of ['direct','prepared']) for (const kind of ['models','init']) for (const mode of ['headers','body']) {
      await scenario(`${contextName}-${kind}-${mode}`, contextName, mode, async (p,f) => {
        await start(p, kind);
        await until(() => p.evaluate(() => outcome.state !== 'pending'));
        assert.equal(await p.evaluate(() => outcome.state), 'error');
        const calls = f.calls.filter(c => c.targeted);
        assert.equal(calls.length, 3, 'exactly three bounded attempts');
        await until(() => calls.every(c => c.closed));
        assert.equal(await p.evaluate(() => performance.getEntriesByName('chatshare-composer-ready').length), 0);
        assert.match(await p.locator('#chatshare-composer-status').innerText({timeout:500}), /准备未完成/, 'failure must be visible without user attempting send');
        assert.equal(await p.locator('#prompt-textarea').inputValue(), '保留这份草稿');
        await p.evaluate(() => document.querySelector('form').requestSubmit());
        assert.equal(await p.evaluate(() => sent), 0, 'failed preparation cannot submit');
        f.mode = 'ok';
        for (const part of ['models','init']) {await start(p,part);await until(() => p.evaluate(() => outcome.state !== 'pending'));}
        await until(() => p.evaluate(() => performance.getEntriesByName('chatshare-composer-ready').length === 1));
        assert.equal(await p.evaluate(() => sent), 0, 'recovery must not replay draft');
        await p.evaluate(() => document.querySelector('form').requestSubmit());
        assert.equal(await p.evaluate(() => sent), 1);
      });
    }
    for (const mode of ['headers','body']) await scenario('abort-' + mode, 'direct', mode, async (p,f) => {
      await start(p,'models'); await until(() => f.calls.some(c => c.targeted));
      await p.evaluate(() => ctrl.abort());
      await until(() => p.evaluate(() => outcome.state !== 'pending'), 700);
      assert.equal(await p.evaluate(() => outcome.name), 'AbortError');
      await sleep(1400);assert.equal(f.calls.filter(c => c.targeted).length,1,'user cancel must never retry');
    });
    for (const status of [401,403,429]) await scenario('denied-' + status, 'direct', status, async (p,f) => {
      await start(p,'models');await until(() => p.evaluate(() => outcome.state !== 'pending'));
      assert.equal(await p.evaluate(() => outcome.status), status);
      assert.equal(f.calls.filter(c => c.targeted).length,1);
    });
    await scenario('normal-and-single-reuse', 'prepared', 'ok', async (p,f) => {
      await until(() => f.calls.filter(c => !c.targeted).length >= 2);
      await p.evaluate(async () => {
        const m = await fetch('/backend-api/models?iim=false&is_gizmo=false&supports_model_picker_upgrade_presets=true');
        window.modelHeader=m.headers.get('X-Probe');await m.json();
        await (await fetch('/backend-api/conversation/init',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({requested_default_model:null,conversation_id:null,timezone:Intl.DateTimeFormat().resolvedOptions().timeZone,timezone_offset_min:new Date().getTimezoneOffset(),conversation_origin:null})})).json();
      });
      await until(() => p.evaluate(() => performance.getEntriesByName('chatshare-composer-ready').length === 1));
      assert.equal(await p.evaluate(() => modelHeader), 'preserved');
      assert.equal(f.calls.length,2,'early requests reused exactly once: ' + JSON.stringify(f.calls));
      await p.evaluate(() => fetch('/backend-api/models?iim=false&is_gizmo=false&supports_model_picker_upgrade_presets=true').then(r=>r.json()));
      assert.equal(f.calls.length,3);
    });
    for (const kind of ['noncore','f/conversation']) await scenario('unbudgeted-' + kind.replace('/','-'), 'direct', 'slow', async (p,f) => {
      await start(p,kind,kind === 'f/conversation' ? {method:'POST',body:'{"messages":[]}'} : {});
      await until(() => p.evaluate(() => outcome.state !== 'pending'));
      assert.equal(await p.evaluate(() => outcome.state), 'success');
      assert.match(await p.evaluate(() => outcome.text), /data: last/);
      assert.equal(f.calls.filter(c => c.targeted).length,1,'generation never replayed');
    });
    assert.equal(failures.length, 0, failures.join('\n'));
  } finally {if (browser) await browser.close();server.closeAllConnections();await new Promise(resolve => server.close(resolve));}
})().catch(e => {console.error(e);process.exitCode=1;});
