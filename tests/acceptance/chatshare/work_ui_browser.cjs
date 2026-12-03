/* TC-001: run the production-rendered document against observed radio semantics.
 * The fixture records upstream transitions; it contains no Work policy guard.
 * Usage: node work_ui_browser.cjs rendered.html click|enter|space|arrow|dynamic|chat
 * PLAYWRIGHT_MODULE_PATH may point at a provisioned playwright package/root.
 */
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const os = require('node:os');

function playwright() {
  const roots = [process.cwd(), process.env.PLAYWRIGHT_MODULE_PATH,
    path.join(os.homedir(), '.codex', 'skills', 'playwright-skill')].filter(Boolean);
  if (process.env.PLAYWRIGHT_MODULE_PATH) {
    try { return require(process.env.PLAYWRIGHT_MODULE_PATH); } catch (_) {}
  }
  for (const root of roots) {
    try { return require(require.resolve('playwright', {paths: [root]})); } catch (_) {}
  }
  throw new Error('Playwright unavailable: install playwright or set PLAYWRIGHT_MODULE_PATH');
}

(async () => {
  const [documentPath, action] = process.argv.slice(2);
  const {chromium} = playwright();
  const browser = await chromium.launch({headless: process.env.CHATSHARE_QA_HEADLESS !== '0'});
  try {
    const page = await browser.newPage();
    page.setDefaultTimeout(2500);
    const errors = [];
    page.on('pageerror', error => errors.push(error.message));
    // Same-origin HTTP, rather than file/about:blank: the real gateway clears
    // localStorage and must not generate an opaque-origin exception in this test.
    await page.route('http://chatshare-work-ui.test/**', route => route.fulfill({
      status: 200, contentType: 'text/html', body: fs.readFileSync(documentPath, 'utf8'),
    }));
    await page.goto('http://chatshare-work-ui.test/');
    await page.getByRole('textbox', {name: 'Message'}).fill('保留这段 Chat 草稿');
    if (action === 'dynamic') {
      await page.evaluate(() => {
        const group = document.getElementById('mode-picker');
        group.replaceChildren();
        for (const label of ['Chat', 'Work']) {
          const button = document.createElement('button');
          button.setAttribute('role', 'radio');
          button.setAttribute('aria-checked', String(label === 'Chat'));
          button.textContent = label;
          group.append(button);
        }
      });
    }
    const work = page.getByRole('radio', {name: 'Work', exact: true});
    const chat = page.getByRole('radio', {name: 'Chat', exact: true});
    if (action === 'chat') {
      await chat.click();
      await page.getByRole('button', {name: 'Show work examples', exact: true}).click();
      assert.equal(await page.evaluate(() => window.upstream.chatClicks), 1);
      assert.equal(await page.evaluate(() => window.upstream.exampleClicks), 1);
      for (const notice of await page.getByText(/Work.{0,24}(不可用|暂不支持|无法使用)/).all())
        assert.equal(await notice.isVisible(), false, 'Ordinary Chat must not show a Work warning');
    } else {
      if (action === 'click' || action === 'dynamic') await work.click();
      else if (action === 'arrow') { await chat.focus(); await page.keyboard.press('ArrowRight'); }
      else { await work.focus(); await page.keyboard.press(action === 'enter' ? 'Enter' : 'Space'); }
      assert.equal(await page.evaluate(() => window.upstream.workSwitches), 0,
        'Work UI navigation reached upstream instead of being blocked');
      assert.equal(await page.getByRole('heading', {level: 1}).innerText(), 'What can I help with?');
      const notice = page.getByText(/Work.{0,24}(不可用|暂不支持|无法使用)/).first();
      await notice.waitFor({state: 'visible'});
      const back = page.getByRole('button', {name: /(返回|继续|使用).{0,6}(Chat|聊天)/});
      await back.click();
      await page.getByRole('textbox', {name: 'Message'}).press('End');
      await page.keyboard.type('，继续编辑');
      assert.equal(await chat.getAttribute('aria-checked'), 'true');
    }
    assert.equal(await page.getByRole('textbox', {name: 'Message'}).inputValue(),
      action === 'chat' ? '保留这段 Chat 草稿' : '保留这段 Chat 草稿，继续编辑');
    assert.equal(await page.evaluate(() => window.upstream.workSwitches), 0);
    assert.deepEqual(errors, [], 'Production-rendered page must not throw browser errors');
    console.log(JSON.stringify({action, result: 'passed', pageErrors: errors}));
  } finally {
    await browser.close();
  }
})().catch(error => { console.error(error.stack); process.exitCode = 1; });
