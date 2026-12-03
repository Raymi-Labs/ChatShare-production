const fs = require('node:fs');
const path = require('node:path');
const http = require('node:http');
const assert = require('node:assert/strict');
const {launchBackgroundBrowser} = require(path.join(require('node:os').homedir(),
  '.codex/skills/playwright-skill/lib/background-browser.cjs'));

(async () => {
  const requests = [];
  const timers = new Set();
  const coreCSS = 'body{margin:0;background:rgb(1, 2, 3)}';
  const extraCSS = '#draft{border-left:7px solid rgb(4, 5, 6)}';
  const script = fs.readFileSync(path.join(__dirname, '../templates/chat_stylesheet_recovery.js'), 'utf8')
    .replaceAll('__CHATSHARE_DASHBOARD_URL__', JSON.stringify('https://chatshare.test/dashboard'));
  const server = http.createServer((req, res) => {
    const url = new URL(req.url, 'http://localhost');
    if (url.pathname.endsWith('.css')) {
      const scenario = url.searchParams.get('case');
      const retry = url.searchParams.has('chatshare_recover');
      const extra = url.pathname.endsWith('extra-test.css');
      const record = {scenario, retry, extra, cancelled:false};
      requests.push(record);
      res.on('close', () => { if (!res.writableEnded) record.cancelled = true; });
      res.setHeader('content-type', 'text/css');
      res.setHeader('cache-control', 'public,max-age=3600');
      const healthy = extra || ['healthy', 'slow'].includes(scenario) ||
        (retry && ['empty', 'error', 'mixed', 'slow-retry'].includes(scenario));
      const respond = () => {
        res.statusCode = scenario === 'error' && !retry ? 503 : 200;
        res.end(healthy ? (extra ? extraCSS : coreCSS) : '');
      };
      // Real network delays cross the production 10-second check. Do not speed
      // up script timers: cancellation of a browser request is the regression.
      const delay = scenario === 'slow' || extra ? 12500 :
        (scenario === 'slow-retry' && retry ? 10000 : 0);
      if (!delay) return respond();
      const timer = setTimeout(() => { timers.delete(timer); respond(); }, delay);
      timers.add(timer);
      return;
    }
    const scenario = url.pathname.slice(1);
    res.setHeader('content-type', 'text/html; charset=utf-8');
    res.end(`<html><head><script>${script}</script>
      <link rel="stylesheet" href="/cdn/assets/root-test.css?case=${scenario}">
      ${scenario === 'mixed' ? '<link rel="stylesheet" href="/cdn/assets/extra-test.css?case=mixed">' : ''}
      </head><body><textarea id="draft">草稿保留</textarea></body></html>`);
  });
  await new Promise(resolve => server.listen(0, '127.0.0.1', resolve));
  let browser;
  try {
    browser = await launchBackgroundBrowser();
    const origin = 'http://127.0.0.1:' + server.address().port;
    const results = await Promise.allSettled(
      ['empty', 'error', 'healthy', 'broken', 'slow', 'mixed', 'slow-retry'].map(async scenario => {
        const page = await browser.newPage();
        const errors = [];
        page.on('pageerror', error => errors.push(error.message));
        try {
          await page.goto(origin + '/' + scenario, {waitUntil:'commit'});
          await page.waitForFunction(() => !!document.querySelector('#draft'));
          await page.evaluate(() => {
            window.originalDraft = document.querySelector('#draft');
            window.originalDraft.value = '编辑中的草稿';
          });
          if (scenario === 'slow' || scenario === 'mixed') {
            // Observe after the forced 10s check but before the healthy response.
            await page.waitForTimeout(11000);
            const pending = requests.filter(r => r.scenario === scenario &&
              (scenario === 'slow' || r.extra));
            assert.equal(pending.length, 1, `${scenario}: pending healthy CSS must not be re-requested`);
            assert.equal(pending[0].cancelled, false, `${scenario}: original CSS must not be cancelled`);
          }
          if (scenario !== 'broken') {
            await page.waitForFunction(() => getComputedStyle(document.body).backgroundColor === 'rgb(1, 2, 3)',
              null, {timeout:16000});
            if (scenario === 'mixed') {
              await page.waitForFunction(() => getComputedStyle(document.querySelector('#draft')).borderLeftWidth === '7px',
                null, {timeout:16000});
            }
            await page.waitForFunction(() => !document.querySelector('[role="status"]'), null, {timeout:2000});
            assert.equal(requests.filter(r => r.scenario === scenario && !r.extra).length,
              ['healthy', 'slow'].includes(scenario) ? 1 : 2, `${scenario}: at most one failed-CSS retry`);
          } else {
            await page.getByText('页面样式未能加载', {exact:false}).waitFor({timeout:15000});
            await page.waitForTimeout(1500);
            assert.equal(requests.filter(r => r.scenario === scenario).length, 2, 'Retry is bounded');
            assert.equal(await page.getByRole('link', {name:'返回 Dashboard'}).getAttribute('href'),
              'https://chatshare.test/dashboard');
          }
          assert.equal(await page.locator('#draft').inputValue(), '编辑中的草稿');
          assert.equal(await page.evaluate(() => window.originalDraft === document.querySelector('#draft')), true);
          assert.equal(page.url(), origin + '/' + scenario, 'Do not reload or leave the conversation');
          assert.deepEqual(errors, []);
          console.log(`PASS ${scenario}`);
        } catch (error) {
          throw new Error(`${scenario}: ${error.message}; requests=${JSON.stringify(requests.filter(r => r.scenario === scenario))}`);
        } finally {
          await page.close();
        }
      }));
    const failures = results.filter(r => r.status === 'rejected').map(r => r.reason.message);
    assert.deepEqual(failures, []);
    console.log('STYLESHEET_RECOVERY_PASSED');
  } finally {
    if (browser) await browser.close();
    for (const timer of timers) clearTimeout(timer);
    server.closeAllConnections();
    await new Promise(resolve => server.close(resolve));
  }
})().catch(error => { console.error(error); process.exitCode = 1; });
