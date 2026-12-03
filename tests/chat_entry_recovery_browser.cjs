const fs=require('node:fs'),path=require('node:path'),os=require('node:os'),assert=require('node:assert/strict');
const {launchBackgroundBrowser}=require(path.join(os.homedir(),'.codex/skills/playwright-skill/lib/background-browser.cjs'));
(async()=>{const browser=await launchBackgroundBrowser();try{
 const page=await browser.newPage();let attempts=0;
 const script=fs.readFileSync(path.join(__dirname,'../templates/website_navigation.js'),'utf8');
 const html='<html><head><style id="website-page-style"></style></head><body data-navigation-session="qa"><nav class="nav-links"></nav><div id="website-navigation-status" hidden></div><main id="website-content" data-navigation-session="qa"><h1>你的套餐</h1><a data-chat-entry href="/chat/enter/trial">开始试用 <span>→</span></a></main><script>'+script+'</script></body></html>';
 await page.route('https://chatshare.test/**',async route=>{
  const url=new URL(route.request().url());
  if(url.pathname==='/chat/enter/trial') {attempts++;return attempts===1?route.abort('aborted'):route.fulfill({status:303,headers:{location:'https://plus.chatshare.test/chat/start'}});}
  if(url.pathname==='/api/user/navigation-session')return route.fulfill({json:{scope:'qa'}});
  return route.fulfill({contentType:'text/html; charset=utf-8',headers:{'X-Navigation-Session':'qa'},body:html});
 });
 await page.route('https://plus.chatshare.test/**',r=>r.fulfill({contentType:'text/html; charset=utf-8',body:'<h1>已进入聊天</h1>'}));
 await page.goto('https://chatshare.test/dashboard');
 const link=page.locator('[data-chat-entry]');await link.click();
 assert.equal(attempts,1);
 await page.waitForFunction(()=>document.querySelector('[data-chat-entry]')?.getAttribute('aria-busy')!=='true',null,{timeout:20000});
 assert.match(await link.innerText(),/开始试用/);
 assert.match(await page.locator('#website-navigation-status').innerText(),/重试/);
 await link.click();await page.waitForURL('https://plus.chatshare.test/chat/start');assert.equal(attempts,2);
 assert.match(await page.locator('h1').innerText(),/已进入聊天/);
 console.log('ENTRY_RECOVERY_PASSED');
}finally{await browser.close();}})().catch(e=>{console.error(e);process.exitCode=1;});
