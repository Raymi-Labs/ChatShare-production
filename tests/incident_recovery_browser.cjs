// Synthetic fault only: real injected policy, local HTTP, background/headful browser.
const fs = require('node:fs');
const path = require('node:path');
const os = require('node:os');
const http = require('node:http');
const assert = require('node:assert/strict');
const {execFileSync} = require('node:child_process');
const {launchBackgroundBrowser} = require(path.join(os.homedir(), '.codex/skills/playwright-skill/lib/background-browser.cjs'));
const artifactDir = process.argv[2];
const fixtures = new Map();
const server = http.createServer((req, res) => {
  const name = req.headers.cookie?.match(/fixture=([^;]+)/)?.[1];
  const fixture = fixtures.get(name);
  if (!fixture) {res.writeHead(404).end(); return;}
  if (req.url === '/') {
    res.writeHead(200, {'Content-Type':'text/html; charset=utf-8'});
    res.end(fs.readFileSync(path.join(artifactDir, 'index.html'))); return;
  }
  if (req.method === 'POST' && req.url === '/backend-api/f/conversation') {
    fixture.generations++;
    const headers = {'Content-Type':'application/json', 'Retry-After':'30'};
    if (fixture.marked) headers['X-Antiban-Denial-Reason'] = 'upstream_rate_limit';
    res.writeHead(429, headers);
    res.end('{"detail":"history temporarily rate limited"}'); return;
  }
  if (req.url === '/backend-api/models' || req.url === '/backend-api/conversation/init') {
    res.writeHead(200, {'Content-Type':'application/json'});
    res.end(req.url.endsWith('/models') ? '{"models":[{"slug":"example-chat"}]}' : '{"default_model_slug":"example-chat"}');
    return;
  }
  res.writeHead(204).end();
});
const processRows = () => execFileSync('/bin/ps', ['-axo', 'pid=,command='], {encoding:'utf8'})
  .split('\n').map(line => line.trim().match(/^(\d+)\s+(.+)$/)).filter(Boolean)
  .filter(match => /Chrome|Chromium/.test(match[2]) && /codex-background-chrome-/.test(match[2]));
const sleep = ms => new Promise(resolve => setTimeout(resolve, ms));
(async () => {
  await new Promise(resolve => server.listen(0, '127.0.0.1', resolve));
  const origin = 'http://127.0.0.1:' + server.address().port;
  const before = new Set(processRows().map(row => row[1]));
  let browser; let owned = []; const failures = [];
  try {
    browser = await launchBackgroundBrowser();
    owned = processRows().filter(row => !before.has(row[1])).map(row => row[1]);
    for (const marked of [false, true]) {
      const name = marked ? 'marked-mobile' : 'plain-desktop';
      const fixture = {marked, generations:0}; fixtures.set(name, fixture);
      const context = await browser.newContext({viewport:marked ? {width:390,height:844} : {width:1440,height:1000}});
      try {
        await context.addCookies([{name:'fixture',value:name,url:origin}]);
        const page = await context.newPage();
        await page.clock.install();
        await page.goto(origin);
        await page.evaluate(async () => {
          await (await fetch('/backend-api/models')).json();
          await (await fetch('/backend-api/conversation/init', {method:'POST',body:'{}'})).json();
        });
        assert.equal(fixture.generations, 0, 'initialization must not send the draft');
        const outcome = await page.evaluate(async () => {
          const response = await fetch('/backend-api/f/conversation', {
            method:'POST',headers:{'Content-Type':'application/json'},
            body:JSON.stringify({conversation_id:'11111111-2222-4333-8444-555555555555',model:'example-chat',messages:[]}),
          });
          document.querySelector('#prompt-textarea').innerText = '';
          return {status:response.status, delay:response.headers.get('Retry-After'), body:await response.text()};
        });
        assert.equal(outcome.status, 429);
        assert.equal(outcome.delay, '30');
        assert.match(outcome.body, /history temporarily rate limited/);
        await page.screenshot({path:path.join(artifactDir, name + '.png'), fullPage:true});
        const notice = page.locator('#chatshare-request-status');
        const noticeCount = await notice.count();
        const text = noticeCount ? await notice.innerText() : '';
        const preserved = noticeCount && await notice.locator('textarea').count()
          ? await notice.locator('textarea').inputValue() : '';
        await page.clock.fastForward(31_000);
        await page.waitForTimeout(100);
        assert.equal(fixture.generations, 1, 'even after Retry-After, generation POST must never auto-replay');
        assert.equal(noticeCount, 1, 'history 429 must display a retained-draft wait notice');
        assert.match(text, /30\s*秒/, 'notice must explain the server retry wait in seconds');
        assert.match(text, /草稿已保留/);
        assert.equal(preserved, '保留这份事故恢复草稿');
        assert.equal(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth), true);
        console.log('PASS ' + name);
      } catch (error) {failures.push(name + ': ' + error.message); console.error('FAIL ' + name + ': ' + error.message);}
      finally {await context.close(); fixtures.delete(name);}
    }
  } finally {
    if (browser) await browser.close();
    server.closeAllConnections(); await new Promise(resolve => server.close(resolve));
    for (let attempt = 0; attempt < 20 && processRows().some(row => owned.includes(row[1])); attempt++) await sleep(100);
    assert.deepEqual(processRows().filter(row => owned.includes(row[1])).map(row => row[1]), [], 'task-owned browser processes must close');
    console.log('CLEAN browser processes');
  }
  assert.equal(failures.length, 0, failures.join('\n'));
})().catch(error => {console.error(error);process.exitCode=1;});
