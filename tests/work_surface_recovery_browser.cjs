// Run against an HTML fixture rendered by the production policy injector.
const fs=require('node:fs'),path=require('node:path'),os=require('node:os'),assert=require('node:assert/strict');
const {launchBackgroundBrowser}=require(path.join(os.homedir(),'.codex/skills/playwright-skill/lib/background-browser.cjs'));
(async()=>{const browser=await launchBackgroundBrowser();const failures=[];try{
const context=await browser.newContext();await context.addCookies([{name:'oai-chat-surface-mode',value:'work',url:'https://surface.test/'}]);
const page=await context.newPage();await page.route('https://surface.test/**',r=>r.fulfill({contentType:'text/html; charset=utf-8',body:fs.readFileSync(process.argv[2],'utf8')}));await page.goto('https://surface.test/');
try{assert.equal(await page.evaluate(()=>window.startMode),'chatgpt');}catch{failures.push('Old Work cookie survives before official app initialization');}
await page.locator('textarea').fill('保留草稿');
const c=await page.locator('[data-tpp-toggle-value=chatgpt]').boundingBox(), w=await page.locator('[data-tpp-toggle-value=work]').boundingBox();
await page.mouse.move(c.x+c.width/2,c.y+c.height/2);await page.mouse.down();await page.mouse.move(w.x+w.width/2,w.y+w.height/2,{steps:10});await page.mouse.up();
try{assert.equal(await page.evaluate(()=>window.workTransitions),0);}catch{failures.push('Drag from Chat bypasses Work gate');}
await page.locator('[role=radiogroup]').focus();await page.keyboard.press('ArrowRight');
try{assert.equal(await page.evaluate(()=>window.workTransitions),0);}catch{failures.push('Keyboard on radio group bypasses Work gate');}
if(await page.locator('#chatshare-work-notice').isVisible())await page.getByRole('button',{name:'返回 Chat',exact:true}).click();
await page.locator('[data-tpp-toggle-value=work]').click();await page.locator('#chatshare-work-notice').waitFor();await page.getByRole('button',{name:'返回 Chat',exact:true}).click();
assert.equal(await page.locator('textarea').inputValue(),'保留草稿');assert.deepEqual(failures,[]);console.log('PASS: startup recovery, drag, group keyboard, direct click and draft preservation');
}finally{await browser.close();}})().catch(e=>{console.error(e);process.exitCode=1});
