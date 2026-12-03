/* Real headful browser, synthetic local failure server; no real user/account. */
const assert = require('node:assert/strict');
const fs = require('node:fs');
const http = require('node:http');
const path = require('node:path');
const {launchBackgroundBrowser} = require('/Users/Zhuanz/.codex/skills/playwright-skill/lib/background-browser.cjs');
const script = fs.readFileSync(path.join(__dirname, '../templates/diagnostics.js'), 'utf8');
const reports = [];
const calls = [];
const server = http.createServer((req, res) => {
  if (req.url === '/') { res.setHeader('Content-Type', 'text/html'); return res.end(`<html><head><script>${script}</script></head><body>Diagnostics fixture</body></html>`); }
  if (req.url === '/diagnostics/client') {
    let body = ''; req.on('data', b => body += b); req.on('end', () => {reports.push(JSON.parse(body)); res.writeHead(204); res.end();}); return;
  }
  calls.push({path: req.url, page: req.headers['x-chatshare-page']});
  if (req.url === '/backend-api/models') {req.socket.destroy(); return;}
  if (req.url === '/backend-api/conversation/init') {res.writeHead(400, {'x-request-id': 'b'.repeat(32)}); res.end('SECRET ERROR BODY'); return;}
  res.writeHead(200); res.end('PRIVATE RESPONSE');
});
(async () => {
  await new Promise(resolve => server.listen(0, '127.0.0.1', resolve));
  let browser;
  try {
    browser = await launchBackgroundBrowser();
    const context = await browser.newContext();
    const page = await context.newPage();
    await page.goto(`http://127.0.0.1:${server.address().port}/`);
    const result = await page.evaluate(async () => {
      const failed = await fetch('/backend-api/conversation/init');
      let network = false;
      try {await fetch('/backend-api/models');} catch (_) {network = true;}
      const ok = await fetch(new Request('/backend-api/conversation', {method: 'POST', body: 'PRIVATE QUESTION'}));
      dispatchEvent(new ErrorEvent('error', {message: 'SECRET MESSAGE'}));
      return {status: failed.status, text: await failed.text(), network, ok: await ok.text()};
    });
    assert.deepEqual(result, {status: 400, text: 'SECRET ERROR BODY', network: true, ok: 'PRIVATE RESPONSE'});
    await page.waitForFunction(() => true);
    const deadline = Date.now() + 5000;
    while (reports.length < 4 && Date.now() < deadline) await new Promise(r => setTimeout(r, 50));
    assert(reports.some(r => r.category === 'http_error' && r.related_request_id === 'b'.repeat(32) && r.operation === 'init'));
    assert(reports.some(r => r.category === 'fetch_failed' && r.operation === 'models'));
    assert(reports.some(r => r.category === 'javascript_error'));
    assert(!JSON.stringify(reports).match(/SECRET|PRIVATE/));
    assert(calls.filter(c => c.path.startsWith('/backend-api/')).every(c => /^[a-f0-9]{32}$/.test(c.page)));
    console.log('PASS: headful background browser; HTTP/network/JS errors correlated; bodies untouched and excluded from reports');
  } finally {
    if (browser) await browser.close();
    await new Promise(resolve => server.close(resolve));
  }
})().catch(error => {console.error(error); process.exitCode = 1;});
