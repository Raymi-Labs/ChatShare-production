/* Synthetic prerender lifecycle; real browser fetch dispatch recorded at sink. */
const fs = require('fs'), path = require('path'), os = require('os');
const assert = require('node:assert/strict');
let pw;
for (const root of [process.env.PLAYWRIGHT_MODULE_PATH, process.cwd(), path.join(os.homedir(), '.codex/skills/playwright-skill')].filter(Boolean)) {
  try { pw = require(require.resolve('playwright', {paths:[root]})); break; } catch (_) {}
}
(async () => {
  const browser = await pw.chromium.launch({headless:true});
  try {
    const page = await browser.newPage({timezoneId:'Asia/Shanghai'});
    page.setDefaultTimeout(3000);
    const mode = process.argv[3], writes = [], reads = [], validations = [];
    let releaseValidation;
    const validationBarrier = new Promise(resolve => { releaseValidation = resolve; });
    await page.addInitScript(() => {
      window.fixturePrerendering = true;
      window.fixtureInit = () => ({
        requested_default_model:null, conversation_id:null,
        timezone:Intl.DateTimeFormat().resolvedOptions().timeZone,
        timezone_offset_min:new Date().getTimezoneOffset(), conversation_origin:null
      });
      Object.defineProperty(document, 'prerendering', {get:() => window.fixturePrerendering});
      window.activateFixture = () => {
        window.fixturePrerendering = false;
        document.dispatchEvent(new Event('prerenderingchange'));
      };
    });
    await page.route('https://chatshare.test/dashboard', route => route.fulfill({
      contentType:'text/html', body:'<!doctype html><title>Dashboard</title><main>Dashboard</main>'
    }));
    await page.route('https://plus.chatshare.test/**', async route => {
      const request = route.request(), url = new URL(request.url());
      if (url.pathname === '/') return route.fulfill({contentType:'text/html', body:fs.readFileSync(process.argv[2], 'utf8')});
      if (url.pathname === '/chat/validate') {
        validations.push(url.searchParams.get('context'));
        await validationBarrier;
        return route.fulfill({status:mode === 'valid' ? 204 : 403, body:''});
      }
      if (request.method() !== 'GET') writes.push({path:url.pathname, body:request.postData()});
      else reads.push(url.pathname);
      return route.fulfill({json:url.pathname.endsWith('/init') ? {default_model_slug:'chat-current'} : {models:[{slug:'chat-current', is_work_mode_model:false}]}});
    });
    const expectedInit = {requested_default_model:null, conversation_id:null,
      timezone:'Asia/Shanghai', timezone_offset_min:-480, conversation_origin:null};
    const isPreparedInit = write => {
      if (write.path !== '/backend-api/conversation/init') return false;
      try {
        const body = JSON.parse(write.body);
        assert.deepEqual(body, expectedInit);
        return true;
      } catch (_) { return false; }
    };
    const businessWrites = () => writes.filter(write => !isPreparedInit(write));
    const preparedInit = page.waitForRequest(request => {
      const url = new URL(request.url());
      return request.method() === 'POST' && isPreparedInit({path:url.pathname, body:request.postData()});
    });
    await page.goto('https://plus.chatshare.test/');
    const privateVisible = () => page.locator('#composer').isVisible();
    assert.equal(await privateVisible(), false, 'Private DOM exposed during prerender');
    await page.evaluate(() => {
      window.attempts = [];
      for (const [url, method, body] of [
        ['/backend-api/f/conversation','POST','{}'],
        ['/backend-api/conversation','POST','{"action":"next"}'],
        ['/backend-api/research/start','POST','{}'],
        ['/backend-api/images','POST','{}'],
        ['/backend-api/files','POST','{}'],
        ['/payments/checkout','POST','{}'],
        ['/backend-api/conversation/init','POST',JSON.stringify({...fixtureInit(), conversation_id:'existing-private'})],
        ['/backend-api/conversation/init','POST',JSON.stringify({...fixtureInit(), requested_default_model:'chosen-model'})],
        ['/backend-api/conversation/init','POST',JSON.stringify({...fixtureInit(), conversation_origin:'user-choice'})],
        ['/backend-api/conversation/init','POST',''],
      ]) attempts.push(fetch(url, {method, headers:{'content-type':'application/json'}, body}).then(()=>'resolved', ()=>'rejected'));
    });
    // Verified initialization may run while concealed, but consuming only models
    // must never make the composer submit before the official init is consumed.
    await page.evaluate(async () => {
      const response = await fetch('/backend-api/models?iim=false&is_gizmo=false&supports_model_picker_upgrade_presets=true');
      await response.json();
    });
    await preparedInit;
    assert.equal(businessWrites().length, 0, 'A business mutation reached the sink before activation');
    assert.equal(writes.filter(isPreparedInit).length, 1, 'Only one verified new-conversation init may be prepared');
    assert.equal(reads.filter(path => path === '/backend-api/models').length, 1, 'Official models consumption must reuse its preparation');
    await page.evaluate(() => activateFixture());
    await page.waitForFunction(() => !document.prerendering);
    assert.equal(await privateVisible(), false, 'Private DOM exposed before current auth validation completed');
    releaseValidation();
    if (mode === 'valid') {
      await page.locator('#composer').waitFor({state:'visible'});
      assert.deepEqual(validations, ['a'.repeat(64)], 'Activation must validate the exact prepared cookie context');
      await page.evaluate(() => document.querySelector('form').requestSubmit());
      assert.deepEqual(await page.evaluate(() => sent), [], 'Models alone unlocked sends');
      await page.evaluate(async () => {
        // Same five-key JSON meaning, reordered and indented to prove semantic
        // memoization rather than accidental byte-for-byte identity.
        const body = Object.fromEntries(Object.entries(fixtureInit()).reverse());
        const response = await fetch('/backend-api/conversation/init', {method:'POST',
          headers:{'content-type':'application/json'}, body:JSON.stringify(body, null, 2)});
        const data = await response.json();
        window.model = data.default_model_slug;
      });
      await page.getByRole('status').filter({hasText:/就绪/}).waitFor();
      await page.locator('textarea').fill('explicit user turn');
      await page.locator('#composer-submit-button').click();
      assert.deepEqual(await page.evaluate(() => sent), ['chat-current']);
      assert.equal(businessWrites().length, 0, 'Prerender business writes were replayed after activation');
      assert.equal(writes.filter(isPreparedInit).length, 1, 'Official equivalent JSON init must reuse its preparation within TTL');
    } else {
      // Rejection may replace the document with the website Dashboard. Observe
      // navigation outside its JS context so that correct replacement is safe.
      try {
        await page.waitForURL('https://chatshare.test/dashboard', {waitUntil:'domcontentloaded', timeout:1000});
      } catch (error) {
        if (error.name !== 'TimeoutError') throw error;
        assert.equal(page.url(), 'https://plus.chatshare.test/', 'Unexpected revocation destination');
      }
      assert.deepEqual(validations, ['a'.repeat(64)]);
      assert.equal(await privateVisible(), false, 'Revoked context exposed private DOM');
      assert.equal(businessWrites().length, 0, 'Revocation released queued writes');
      assert.equal(writes.filter(isPreparedInit).length, 1, 'Revocation must not replay initialization');
    }
    console.log('PASS preparation ' + mode);
  } finally { await browser.close(); }
})().catch(error => { console.error(error.stack); process.exitCode = 1; });
