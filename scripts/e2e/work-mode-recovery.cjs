/** Three-tier persisted Work / gesture recovery acceptance using canonical actor A, background/headful. */
const fs = require('node:fs');
const path = require('node:path');
const os = require('node:os');
const assert = require('node:assert/strict');
const {launchBackgroundBrowser} = require(path.join(os.homedir(), '.codex/skills/playwright-skill/lib/background-browser.cjs'));
const site = process.env.CHATSHARE_E2E_SITE || 'https://chatshare.tv';
const output = path.resolve(process.env.CHATSHARE_E2E_OUTPUT || 'work/work-recovery/production');
const actor = JSON.parse(fs.readFileSync(path.join(os.homedir(), '.chatshare-ops/session-isolation/accounts.json'))).find(a => a.label === 'A');
assert(actor, 'Canonical actor A must exist');
(async () => {
  fs.mkdirSync(output, {recursive:true});
  const browser = await launchBackgroundBrowser();
  const checks = [];
  let page;
  try {
    // Prove the default is Chinese even when the user's browser is English.
    const context = await browser.newContext({locale:'en-US', viewport:{width:1440,height:900}});
    if (process.env.CHATSHARE_RECOVERY_PREVIEW) await context.addInitScript({path:process.env.CHATSHARE_RECOVERY_PREVIEW});
    await context.addCookies(['free','plus','pro'].map(tier=>({name:'oai-chat-surface-mode',value:'work',url:'https://'+tier+'.chatshare.tv/'})));
    page = await context.newPage();
    page.setDefaultTimeout(30000);
    await page.goto(site + '/signin');
    await page.locator('#email').fill(actor.email);
    await page.locator('#password').fill(actor.password);
    await page.getByRole('button', {name:'登录',exact:true}).click();
    await page.waitForURL('**/dashboard');
    for (const tier of ['free','plus','pro']) {
      console.log('ENTER '+tier);
      await page.goto(site + '/dashboard', {waitUntil:'domcontentloaded'});
      await page.locator('a[href="/chat/enter/' + (tier === 'free' ? 'free' : 'test:' + tier) + '"]').first().click();
      await page.waitForURL('https://' + tier + '.chatshare.tv/**', {timeout:120000});
      for (const stage of ['entry','refresh']) {
        if (stage === 'refresh') {
          await context.addCookies([{name:'oai-chat-surface-mode',value:'work',url:'https://'+tier+'.chatshare.tv/'}]);
          await page.reload({waitUntil:'domcontentloaded'});
        }
        await page.locator('#prompt-textarea').waitFor({timeout:120000});
        await page.waitForFunction(() => performance.getEntriesByName('chatshare-composer-ready').length > 0, null, {timeout:120000});
        assert.equal(await page.locator('#client-bootstrap').first().evaluate(e => JSON.parse(e.textContent).locale), 'zh-CN');
        assert.equal(await page.locator('html').getAttribute('lang'), 'zh-CN');
        await page.getByText('新聊天', {exact:true}).first().waitFor();
        await page.locator('#prompt-textarea').fill('中文界面验证草稿');
        assert.equal((await context.cookies('https://'+tier+'.chatshare.tv/')).find(c=>c.name==='oai-chat-surface-mode').value,'chatgpt');
        const chat=page.locator('[data-tpp-toggle-value=chatgpt]'), work=page.locator('[data-tpp-toggle-value=work]');
        const c=await chat.boundingBox(), w=await work.boundingBox();
        await page.mouse.move(c.x+c.width/2,c.y+c.height/2);await page.mouse.down();
        await page.mouse.move(w.x+w.width/2,w.y+w.height/2,{steps:12});await page.mouse.up();
        await page.waitForTimeout(500);
        assert.equal(await chat.getAttribute('aria-checked'),'true','drag must remain Chat');
        await chat.locator('xpath=ancestor::*[@role="radiogroup"]').focus();
        await page.keyboard.press('ArrowRight');
        await page.locator('#chatshare-work-notice').waitFor();
        await page.getByRole('button',{name:'返回 Chat',exact:true}).click();
        await work.click();
        await page.locator('#chatshare-work-notice').waitFor();
        await page.getByRole('button', {name:'返回 Chat',exact:true}).click();
        assert.equal(await page.locator('#prompt-textarea').innerText(), '中文界面验证草稿');
        await page.getByTestId('send-button').waitFor();
        await page.locator('#prompt-textarea').fill('');
        await page.screenshot({path:path.join(output, tier+'-'+stage+'.png')});
        checks.push({tier,stage,chinese:true,composerReady:true,workBlocked:true,draftPreserved:true,cookieRecovered:true,dragBlocked:true,groupKeyboardBlocked:true});
        console.log(JSON.stringify(checks.at(-1)));
      }
    }
  } catch (error) {
    if (page) {
      console.log('FAILED_PAGE', new URL(page.url()).origin + new URL(page.url()).pathname);
      await page.screenshot({path:path.join(output,'failure.png')}).catch(() => {});
      fs.writeFileSync(path.join(output,'failure.txt'), await page.locator('body').innerText().catch(() => 'Unavailable'));
    }
    throw error;
  } finally {
    fs.writeFileSync(path.join(output,'results.json'), JSON.stringify(checks,null,2));
    await browser.close();
  }
})().catch(error => {console.error(error); process.exitCode=1;});
