/** Preparation must warm public assets without racing the real login redirect. */
const fs = require('node:fs');
const path = require('node:path');
const os = require('node:os');
const assert = require('node:assert/strict');
const {launchBackgroundBrowser} = require(path.join(os.homedir(), '.codex/skills/playwright-skill/lib/background-browser.cjs'));
(async () => {
  const browser = await launchBackgroundBrowser();
  try {
    const page = await browser.newPage();
    let entries = 0, prepares = 0;
    const script = fs.readFileSync(path.join(__dirname, '../templates/chat_preparation.js'), 'utf8');
    await page.route('https://**/*', async route => {
      const url = new URL(route.request().url());
      if (url.pathname.startsWith('/chat/prepare/')) {
        prepares++;
        await route.fulfill({json:{assets:['https://' + (url.pathname.endsWith('/free') ? 'free' : 'plus') + '.chatshare.test/assets/warm.js']}});
      } else if (url.pathname.startsWith('/chat/enter/')) {
        entries++;
        await route.fulfill({body:'Real entry'});
      } else if (url.pathname.startsWith('/assets/')) {
        await route.fulfill({contentType:'application/javascript',body:'/* public asset */'});
      } else {
        await route.fulfill({contentType:'text/html',body:`<body data-navigation-session="fixture"><main><a data-chat-entry href="/chat/enter/test:plus">Plus</a><a data-chat-entry href="/chat/enter/free">Free</a></main><script>${script}</script><script>window.added=[];new MutationObserver(ms=>ms.forEach(m=>m.addedNodes.forEach(n=>{if(n.tagName)added.push({tag:n.tagName,type:n.type,rel:n.rel})}))).observe(document.head,{childList:true});ChatsharePreparation.refresh(document.querySelector('main'));</script></body>`});
      }
    });
    await page.goto('https://chatshare.test/dashboard');
    await page.waitForFunction(() => added.some(n=>n.tag==='LINK'&&n.rel==='prefetch'));
    await page.getByRole('link',{name:'Free',exact:true}).hover();
    await page.waitForFunction(() => added.filter(n=>n.tag==='LINK'&&n.rel==='prefetch').length >= 2);
    assert(prepares >= 2);
    assert.equal(entries,0,'Preparation must never enter authenticated redirects');
    assert.equal(await page.evaluate(()=>added.filter(n=>n.type==='speculationrules').length),0);
    await page.getByRole('link',{name:'Free',exact:true}).click();
    assert.equal(entries,1,'Only the explicit click enters Chat');
    console.log('PASS: asset warming retained, no speculative login, exactly one explicit entry');
  } finally { await browser.close(); }
})().catch(error=>{console.error(error);process.exitCode=1;});
