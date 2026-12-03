// Network scheduling contract; real browser, synthetic upstream, no account traffic.
const assert = require('node:assert/strict');
const fs = require('node:fs');
const {chromium} = require(process.env.PLAYWRIGHT_MODULE || 'playwright');
(async()=>{
 const browser=await chromium.launch({headless:false});
 try {
  const page=await browser.newPage();
  const pageErrors=[];
  page.on('pageerror', e=>pageErrors.push(e.message));
  await page.route('https://plus.chatshare.test/**',r=>r.fulfill({contentType:'text/html',body:fs.readFileSync(process.argv[2],'utf8')}));
  await page.addInitScript(()=>{
   window.apiCalls=[];
   window.fetch=async(input,init)=>{
    const path=new URL(input instanceof Request?input.url:input,location.href).pathname;
    window.apiCalls.push(path);
    if ((init?.signal || input?.signal)?.aborted) throw new DOMException('Aborted','AbortError');
    const data=path.endsWith('/models')?{models:[{slug:'model'}]}:path.endsWith('/init')?{default_model_slug:'model'}:{ok:true};
    return new Response(JSON.stringify(data),{headers:{'content-type':'application/json'}});
   };
  });
  await page.goto('https://plus.chatshare.test/');
  await page.evaluate(()=>{window.pending=fetch('/backend-api/user_surveys/active');});
  assert.deepEqual(await page.evaluate(()=>apiCalls),[]);
  await page.evaluate(async()=>{await fetch('/backend-api/me');await fetch('/backend-api/models');await fetch('/backend-api/conversation/init',{method:'POST',body:'{}'});await window.pending;});
  assert.deepEqual(await page.evaluate(()=>apiCalls),['/backend-api/me','/backend-api/models','/backend-api/conversation/init','/backend-api/user_surveys/active']);
  await page.goto('https://plus.chatshare.test/');
  await page.evaluate(()=>{
   const controller=new AbortController();
   window.aborted=fetch('/backend-api/settings/voices',{signal:controller.signal}).then(()=>false,e=>e.name==='AbortError');
   controller.abort();
  });
  assert.equal(await page.evaluate(()=>window.aborted),true);
  assert.deepEqual(await page.evaluate(()=>apiCalls),[]);
  await page.evaluate(()=>{window.pending=fetch('/backend-api/prompt_library/');});
  await page.locator('#open-settings').click();
  await page.evaluate(()=>window.pending);
  assert.deepEqual(await page.evaluate(()=>apiCalls),['/backend-api/prompt_library/']);
  await page.goto('https://plus.chatshare.test/');
  await page.clock.install();
  await page.reload();
  await page.evaluate(()=>{window.pending=fetch('/backend-api/user_surveys/active');});
  await page.clock.fastForward(5100);
  await page.evaluate(()=>window.pending);
  assert.deepEqual(await page.evaluate(()=>apiCalls),['/backend-api/user_surveys/active']);
  assert.deepEqual(pageErrors,[], 'policy must load without JavaScript errors');
  console.log('PASS: core immediate; auxiliary waits; abort preserved; interaction and deadline release.');
 } finally {await browser.close();}
})().catch(e=>{console.error(e);process.exitCode=1});
