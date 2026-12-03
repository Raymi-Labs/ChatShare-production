/** Acceptance-only browser case. Input is a private config, never an ST or Cookie. */
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const os = require('node:os');
const crypto = require('node:crypto');

function origin(value) {
  const u = new URL(value);
  assert.equal(u.protocol, 'https:');
  assert.equal(value, u.origin);
  return u.origin;
}

async function run(page, input, report) {
  const site = origin(input.publicOrigin), mirror = origin(input.mirrorOrigin);
  const business = origin(input.businessOrigin);
  assert(new Set([site, mirror, business]).size === 3);
  assert(Number.isSafeInteger(input.number) && input.number > 0);
  assert(/^qa-[a-z0-9-]+@acceptance\.chatshare\.test$/.test(input.actor.email));
  assert(typeof input.actor.password === 'string' && input.actor.password.length > 0);
  const entry = '/enter/account/' + input.number;
  const row = '#account-' + input.number;
  const release = 'form[action^="/release/"]';
  const requestId = r => {
    const id = r.headers()['x-request-id'];
    assert(/^[0-9a-f]{32}$/.test(id || ''));
    return id;
  };
  const isPost = (r, pathname) => r.request().method() === 'POST'
    && new URL(r.url()).origin === site && new URL(r.url()).pathname === pathname;
  const publicHome = () => page.goto(site + '/', {waitUntil:'domcontentloaded'});
  const sameSite = origin => page.waitForURL(u => u.origin === origin, {waitUntil:'domcontentloaded'});
  page.setDefaultTimeout(20000);
  page.setDefaultNavigationTimeout(30000);
  let attempted = false;
  try {
    report.step = 'sign_in';
    await publicHome();
    await page.locator('nav a[href="/auth/start"]').click();
    await sameSite(business);
    await page.locator('#email').fill(input.actor.email);
    await page.locator('#password').fill(input.actor.password);
    await page.getByRole('button',{name:'登录',exact:true}).click();
    await sameSite(site);
    await page.locator('nav form[action="/auth/signout"]').waitFor();
    report.step = 'require_empty_actor_and_available_exact_slot';
    assert.equal(await page.locator(release).count(), 0);
    const button = page.locator(row + ' form[action="' + entry + '"] button');
    assert(await button.isVisible() && await button.isEnabled(), 'exact account is not available');

    report.step = 'enter';
    const entered = page.waitForResponse(r => isPost(r, entry));
    entered.catch(() => {});
    attempted = true;
    await button.click();
    const entryResponse = await entered;
    report.entryRequest = requestId(entryResponse);
    assert.equal(entryResponse.status(), 303);
    await sameSite(mirror);

    report.step = 'send_and_observe_browser_reply';
    const acknowledge = page.getByRole('button',{name:'知道了',exact:true});
    if (await acknowledge.isVisible()) await acknowledge.click();
    const composer = page.locator('#prompt-textarea');
    await composer.waitFor({timeout:60000});
    const marker = 'QA_' + crypto.randomBytes(8).toString('hex');
    const sendResponse = page.waitForResponse(r => r.request().method() === 'POST'
      && new URL(r.url()).origin === mirror
      && /^\/backend-(api|alt)\/(f\/)?conversation$/.test(new URL(r.url()).pathname));
    sendResponse.catch(() => {});
    await composer.fill('这是验收测试。请只输出：' + marker);
    await page.getByTestId('send-button').click();
    const sent = await sendResponse;
    report.sendRequest = requestId(sent);
    assert.equal(sent.status(), 200);
    const reply = page.locator('[data-message-author-role="assistant"]').last().filter({hasText:marker});
    await reply.waitFor({timeout:90000});
    await page.getByTestId('stop-button').waitFor({state:'hidden',timeout:90000});
    report.replyVisible = true;
    report.step = 'refresh_and_read_same_reply';
    const chat = new URL(page.url());
    assert.equal(chat.origin, mirror);
    assert(/^\/c\/[0-9a-f-]{36}$/i.test(chat.pathname));
    const loaded = await page.reload({waitUntil:'domcontentloaded'});
    assert.equal(loaded.status(), 200);
    report.refreshRequest = requestId(loaded);
    await reply.waitFor({timeout:60000});
    report.refreshVisible = true;
  } finally {
    if (attempted) {
      try {
        await publicHome();
        await page.locator('nav form[action="/auth/signout"]').waitFor();
        // Only the exact row created by this run; never release an existing
        // or another account's seat by falling back to a broad form selector.
        const own = page.locator(row + ' ' + release);
        if (await own.count() === 1 && await page.locator(release).count() === 1) {
          const action = await own.getAttribute('action');
          assert(/^\/release\/[A-Za-z0-9_-]+$/.test(action));
          const released = page.waitForResponse(r => isPost(r, action));
          released.catch(() => {});
          await own.getByRole('button',{name:'释放席位'}).click();
          const releaseResponse = await released;
          report.releaseRequest = requestId(releaseResponse);
          await page.waitForURL(u => u.origin === site && u.searchParams.get('m') === 'released');
          assert.equal(await page.locator(release).count(), 0);
          report.releaseVisible = true;
        }
      } catch (_) {
        report.cleanupUnconfirmed = true;
      }
    }
  }
  return Boolean(report.replyVisible && report.refreshVisible && report.releaseVisible);
}

async function main() {
  const report = {browserPassed:false};
  let browser;
  try {
    const file = process.argv[2], info = fs.lstatSync(file);
    assert(info.isFile() && (info.mode & 0o077) === 0);
    const input = JSON.parse(fs.readFileSync(file,'utf8'));
    const {launchBackgroundBrowser} = require(path.join(os.homedir(),'.codex/skills/playwright-skill/lib/background-browser.cjs'));
    browser = await launchBackgroundBrowser();
    const context = await browser.newContext();
    report.browserPassed = await run(await context.newPage(), input, report);
  } catch (_) {
    // Playwright errors can quote login data or navigation tickets.
    report.failed = true;
  } finally {
    if (browser) await browser.close().catch(() => { report.browserPassed = false; });
    console.log(JSON.stringify(report));
    if (!report.browserPassed) process.exitCode = 1;
  }
}

if (require.main === module) main();
module.exports = {run};
