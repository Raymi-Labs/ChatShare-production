const assert = require('node:assert/strict');
const path = require('node:path');
const {chromium} = require(process.env.PLAYWRIGHT_MODULE_PATH || require.resolve('playwright', {paths:[process.cwd(), path.join(require('node:os').homedir(), '.codex/skills/playwright-skill')]}));
const SITE = 'https://chatshare.test:8799';
const FREE = 'https://free.chatshare.test:8799';
const WORK = path.resolve(__dirname, '../work/free-fleet');
(async () => {
  const browser = await chromium.launch({headless: false, args: ['--no-proxy-server',
    '--host-resolver-rules=MAP *.chatshare.test 127.0.0.1, MAP chatshare.test 127.0.0.1']});
  try {
    const context = await browser.newContext({ignoreHTTPSErrors: true, viewport: {width: 1440, height: 1000}});
    const page = await context.newPage();
    await page.goto(SITE + '/fixture/login/0');
    const baseline = await page.evaluate(()=>fetch('/fixture/stats').then(r=>r.json()));
    const entry = page.getByRole('link', {name: '进入公益聊天'});
    await entry.waitFor();
    assert.equal(await page.locator('.entitlement').filter({has: entry}).count(), 0);
    await page.screenshot({path: WORK + '/dashboard-desktop.png', fullPage: true});
    await page.setViewportSize({width: 390, height: 844});
    assert(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth));
    await page.screenshot({path: WORK + '/dashboard-mobile.png', fullPage: true});
    await entry.click();
    await page.waitForURL(FREE + '/').catch(async e=>{console.log('entry failure',page.url(),(await page.locator('body').innerText()).slice(0,1200));throw e;});
    for (let n=0;n<2;n++) {
      await page.getByRole('textbox', {name: '消息'}).fill('公益测试 ' + n);
      await page.locator('#reply').evaluate(e=>e.textContent='');
      await page.getByRole('button', {name: '发送', exact: true}).click();
      await page.waitForFunction(()=>document.querySelector('#reply').textContent.includes('[DONE]'));
      assert((await page.locator('#reply').innerText()).startsWith('200 '));
    }
    const own = await page.evaluate(()=>fetch('/fixture/history').then(r=>r.json()));
    assert.equal(own.length, 1);
    await page.reload();
    assert.equal((await page.evaluate(()=>fetch('/fixture/history').then(r=>r.json()))).length, 1);
    const second = await browser.newContext({ignoreHTTPSErrors:true});
    const peer = await second.newPage();
    await peer.goto(SITE + '/fixture/login/1');
    await peer.getByRole('link',{name:'进入公益聊天'}).click();
    await peer.waitForURL(FREE + '/');
    assert.deepEqual(await peer.evaluate(()=>fetch('/fixture/history').then(r=>r.json())), []);
    assert.equal(await peer.evaluate(cid=>fetch('/fixture/send',{method:'POST',headers:{'content-type':'application/json'},
      body:JSON.stringify({model:'chat',conversation_id:cid})}).then(r=>r.status), own[0].id), 404);
    await page.getByRole('link',{name:'返回 Dashboard'}).click();
    await page.waitForURL(SITE + '/dashboard');
    const stats = await page.evaluate(()=>fetch('/fixture/stats').then(r=>r.json()));
    assert.deepEqual(stats, {seats:0, trial_used:0, success:baseline.success+2});
    await page.context().addCookies([{name:'admin_auth',value:'test-admin-password',url:SITE}]);
    await page.goto(SITE + '/admin/pool?plan=free');
    await page.getByLabel('Free 公益供给').waitFor();
    assert((await page.locator('#pool-table').innerText()).includes('2 位公益用户'));
    await page.setViewportSize({width:1440,height:1000});
    await page.screenshot({path:WORK+'/admin-free.png',fullPage:true});
    console.log(JSON.stringify({entry:'pass',twoTurns:'pass',isolation:'pass',logout:'pass',admin:'pass',stats}));
  } finally { await browser.close(); }
})().catch(e=>{console.error(e);process.exit(1)});
