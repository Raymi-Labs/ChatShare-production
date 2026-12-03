// Run headed: emulated screenshots cannot prove controls fit the physical window.
const assert = require('node:assert/strict');
const {chromium} = require(process.env.PLAYWRIGHT_MODULE || 'playwright');
const {interactiveContext} = require('../scripts/mirror_acceptance/interactive_context.cjs');
(async () => {
  const browser = await chromium.launch({headless: false});
  try {
    const context = await interactiveContext(browser);
    const page = await context.newPage();
    await page.setContent(`<style>body{margin:0}main{height:100dvh;display:flex;flex-direction:column}footer{margin-top:auto;height:52px}button,input{height:44px}</style><main><h1>Window sizing regression</h1><footer><button>Account</button><input aria-label="Continue chatting"></footer></main>`);
    const cdp = await context.newCDPSession(page);
    const {windowId} = await cdp.send('Browser.getWindowForTarget');
    const widths = [];
    for (const bounds of [{width:1100,height:720},{width:820,height:640}]) {
      await cdp.send('Browser.setWindowBounds', {windowId, bounds:{...bounds,windowState:'normal'}});
      await page.waitForFunction(({width,height}) => outerWidth === width && outerHeight === height, bounds);
      const geometry = await page.evaluate(() => {
        const r = document.querySelector('footer').getBoundingClientRect();
        return {innerWidth,innerHeight,outerWidth,outerHeight,bottom:r.bottom};
      });
      assert(geometry.innerHeight < geometry.outerHeight,
        'Layout viewport exceeds the physical window; bottom controls are clipped: '+JSON.stringify(geometry));
      assert(geometry.innerWidth <= geometry.outerWidth);
      assert(geometry.bottom <= geometry.innerHeight);
      await page.getByRole('textbox').fill('Second message');
      assert.equal(await page.getByRole('textbox').inputValue(), 'Second message');
      widths.push(geometry.innerWidth);
    }
    assert.notEqual(widths[0], widths[1], 'Preview must reflow when the user resizes the window');
    console.log('PASS: controls fit both physical windows and reflow after resize');
  } finally { await browser.close(); }
})().catch(error => {console.error(error.message);process.exitCode = 1;});
