const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const os = require('node:os');
const {chromium} = require(process.env.PLAYWRIGHT_MODULE_PATH || require.resolve('playwright', {
  paths:[process.cwd(), path.join(os.homedir(), '.codex/skills/playwright-skill')],
}));
(async()=>{
 const browser=await chromium.launch({headless:true});
 try {
  const page=await browser.newPage();
  await page.route('https://plus.chatshare.test/**',r=>r.fulfill({contentType:'text/html; charset=utf-8',body:fs.readFileSync(process.argv[2],'utf8')}));
  await page.route('https://chatshare.test/dashboard',r=>r.fulfill({contentType:'text/html; charset=utf-8',body:'Dashboard'}));
  await page.goto('https://plus.chatshare.test/');
  for(const mode of ['click','keyboard','dynamic','mobile-sidebar']) {
   if(mode==='dynamic') await page.evaluate(()=>{
    const e=document.querySelector('[data-testid="accounts-profile-button"]');
    e.replaceWith(e.cloneNode(true));
   });
   if(mode==='mobile-sidebar') await page.evaluate(()=>{
    const sidebar=document.createElement('div');sidebar.setAttribute('role','dialog');
    document.body.append(sidebar);
    sidebar.append(document.querySelector('[data-testid="accounts-profile-button"]'));
    // Like the real mobile sidebar, only descendants remain in the a11y tree.
    document.querySelector('#chatshare-account-notice').setAttribute('aria-hidden','true');
   });
   const trigger=page.getByTestId('accounts-profile-button');
   if(mode==='keyboard'){await trigger.focus();await page.keyboard.press('Enter');}
   else await trigger.click();
   if(mode==='mobile-sidebar') assert.equal(await page.locator('[role="dialog"] #chatshare-account-notice').count(),1);
   assert.equal(await page.evaluate(()=>window.accountOpens),0,'Official account menu opened');
   assert.equal(await page.getByRole('link',{name:'退出聊天，返回 Dashboard'}).isVisible(),true, mode + ': '+await page.locator('body').innerText());
   assert.equal(await page.getByRole('menuitem',{name:'Upgrade plan'}).count(),0);
   await page.getByRole('button',{name:'继续聊天',exact:true}).click();
   assert.equal(await page.locator('textarea').inputValue(),'draft survives');
  }
  await page.getByTestId('accounts-profile-button').click();
  await page.getByRole('link',{name:'退出聊天，返回 Dashboard'}).click();
  await page.waitForURL('https://chatshare.test/dashboard');
  console.log('account menu passed');
 } finally {await browser.close();}
})().catch(e=>{console.error(e);process.exit(1)});
