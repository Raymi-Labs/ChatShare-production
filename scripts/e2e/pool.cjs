/** Production pool UI proof. Uses the existing admin; never changes allocation. */
const fs = require('node:fs'), path = require('node:path'), os = require('node:os'), assert = require('node:assert/strict');
const config = JSON.parse(fs.readFileSync(process.env.CHATSHARE_E2E_ADMIN_CONFIG || path.join(os.homedir(), '.chatshare-ops/session-isolation/environment.json')));
const creds = JSON.parse(fs.readFileSync(config.credentials_file));
const actors = JSON.parse(fs.readFileSync(process.env.CHATSHARE_E2E_ACCOUNTS || path.join(os.homedir(), '.chatshare-ops/session-isolation/accounts.json')));
assert.equal(actors.length, 2);
const {launchBackgroundBrowser} = require(process.env.CHATSHARE_BACKGROUND_LAUNCHER || path.join(os.homedir(), '.codex/skills/playwright-skill/lib/background-browser.cjs'));
const out = path.resolve(process.env.CHATSHARE_E2E_OUTPUT || 'work/e2e/pool');
fs.mkdirSync(out, {recursive: true, mode: 0o700});
(async () => {
  const browser = await launchBackgroundBrowser(), result = {checks: [], passed: false};
  let page;
  try {
    const context = await browser.newContext({viewport: {width: 1440, height: 1000}, reducedMotion: 'reduce'});
    page = await context.newPage(); page.setDefaultTimeout(30000);
    const errors = []; page.on('pageerror', e => errors.push(e.name));
    await page.goto(config.site + config.admin_root + '/login', {waitUntil: 'domcontentloaded'});
    await page.locator('#admin-password').fill(creds.password);
    await page.getByRole('button', {name: '登录后台', exact: true}).click();
    await page.locator('.admin-main').waitFor();
    const pool = config.site + config.admin_root + '/pool';
    await page.goto(pool, {waitUntil: 'domcontentloaded'});
    await page.locator('#inventory-state').waitFor({state: 'attached'});
    await page.locator('#inventory-auto').click();
    const initial = await page.evaluate(() => JSON.parse(document.querySelector('#inventory-state').textContent));
    assert(initial.total > 0);
    result.checks.push({check: 'live supply and inventory loaded', total: initial.total});
    for (const width of [1440, 390, 320]) {
      await page.setViewportSize({width, height: width === 1440 ? 1000 : 844});
      assert(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth + 1), 'pool viewport overflow');
      await page.screenshot({path: path.join(out, 'pool-' + width + '.png'), fullPage: true,
        mask: [page.locator('.account-email'), page.locator('.card-reason')]});
      result.checks.push({check: 'pool responsive', width});
    }
    await page.setViewportSize({width: 1440, height: 1000});
    const ids = await page.locator('.fleet-card').evaluateAll(nodes => nodes.map(n => n.dataset.account));
    await page.getByRole('button', {name: '表格', exact: true}).click();
    assert.deepEqual(await page.locator('#pool-table tbody tr').evaluateAll(nodes => nodes.map(n => n.dataset.account)), ids);
    await page.getByRole('button', {name: '车队图', exact: true}).click();
    result.checks.push({check: 'fleet and table identical identities'});
    for (const tier of ['Plus', 'Pro']) {
      await page.getByRole('link', {name: '筛选 ' + tier + ' 账号', exact: true}).click();
      await page.waitForFunction(value => JSON.parse(document.querySelector('#inventory-state').textContent).query.plan === value, tier.toLowerCase());
    }
    await page.reload();
    assert.equal(await page.evaluate(() => JSON.parse(document.querySelector('#inventory-state').textContent).query.plan), 'pro');
    result.checks.push({check: 'Plus Pro supply links and URL refresh'});
    await page.goto(pool + '?plan=plus&search_in=user&q=' + encodeURIComponent(actors.find(x => x.label === 'A').email), {waitUntil: 'domcontentloaded'});
    await page.locator('.fleet-card .account-email').first().click();
    await page.locator('.inventory-drawer').waitFor();
    for (const label of ['概览', '用户与席位', '凭据与订阅', '检测与出口', '操作记录']) {
      await page.getByRole('tab', {name: label, exact: true}).click();
      assert.equal(await page.getByRole('tab', {name: label, exact: true}).getAttribute('aria-selected'), 'true');
    }
    result.checks.push({check: 'all five account tabs'});
    await page.getByRole('button', {name: '检测账号', exact: true}).click();
    await page.waitForFunction(() => document.querySelector('#pool-test-status').textContent !== '正在检测…', null, {timeout: 120000});
    assert((await page.locator('#pool-test-status').innerText()).includes('检测通过'), 'canonical Plus health probe must pass');
    await page.locator('#pool-test-panel [data-pool-close]').click();
    result.checks.push({check: 'canonical test Plus live health diagnosis completes'});
    await page.getByRole('tab', {name: '概览', exact: true}).click();
    const before = await page.locator('#inventory-note').inputValue();
    // Same-value save proves the live write/read path without overwriting an operator's note.
    await page.locator('#inventory-metadata button[type=submit]').click();
    await page.waitForFunction(() => document.querySelector('#inventory-message').textContent.includes('资料已保存'));
    assert.equal(await page.locator('#inventory-note').inputValue(), before);
    result.checks.push({check: 'metadata save and readback without value change'});
    await page.getByRole('button', {name: '更新凭据', exact: true}).first().click();
    await page.locator('#pool-credential-update-submit').click();
    assert(await page.locator('#pool-credential-update-text').evaluate(el => el.validity.valueMissing && !el.checkValidity()));
    await page.locator('#pool-credential-update-dialog [data-pool-close]').click();
    assert.equal(await page.locator('#pool-credential-update-text').inputValue(), '');
    result.checks.push({check: 'fixed credential dialog empty validation and cleanup'});
    await page.getByRole('link', {name: '关闭账号详情', exact: true}).last().click();
    await page.locator('.inventory-drawer').waitFor({state: 'hidden'});
    await page.locator('[data-pool-open="import"]').click();
    await page.locator('#pool-import-file').setInputFiles({name: 'invalid.json', mimeType: 'application/json', buffer: Buffer.from('{bad json')});
    await page.getByRole('button', {name: '解析 / 预览', exact: true}).click();
    await page.waitForFunction(() => document.querySelector('#pool-import-result').textContent.length > 0);
    assert(await page.locator('#pool-import-commit').isDisabled());
    page.once('dialog', d => d.accept());
    await page.locator('#pool-import-dialog [data-pool-close]').click();
    assert.equal(await page.locator('#pool-import-text').inputValue(), '');
    result.checks.push({check: 'invalid file preview cannot commit; cancel clears input'});
    await page.locator('#pool-import-history').click();
    await page.locator('#pool-tasks-dialog').waitFor();
    await page.waitForFunction(() => document.querySelector('#pool-import-status').textContent.length > 0);
    await page.locator('#pool-tasks-dialog [data-pool-close]').click();
    result.checks.push({check: 'durable import history remains accessible'});
    assert.deepEqual(errors, []);
    result.passed = true;
  } catch (e) {
    result.error = e.message.replace(/[A-Z0-9._%+-]+@[A-Z0-9.-]+\.[A-Z]{2,}/gi, '[email]');
    process.exitCode = 1;
  } finally {
    if (page) try {
      await page.goto(config.site + config.admin_root, {waitUntil: 'domcontentloaded'});
      await page.locator('form[action$="/admin/logout"] button').first().click();
      await page.locator('#admin-password').waitFor();
    } catch { result.cleanup = 'admin logout not verified'; result.passed = false; process.exitCode = 1; }
    await browser.close();
    fs.writeFileSync(path.join(out, 'results.json'), JSON.stringify(result, null, 2), {mode: 0o600});
    console.log(JSON.stringify(result));
  }
})();
