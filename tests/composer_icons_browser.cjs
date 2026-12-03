const assert=require('node:assert/strict'),fs=require('node:fs'),http=require('node:http');
const {launchBackgroundBrowser}=require('/Users/Zhuanz/.codex/skills/playwright-skill/lib/background-browser.cjs');
const script=fs.readFileSync('templates/chat_composer_icons.js','utf8').replace('__CHATSHARE_COMPOSER_SPRITES__',JSON.stringify({'sprites-composer-ece24c50.svg':fs.readFileSync('templates/chat_icons/sprites-composer-ece24c50.svg','utf8')}));
const sprite='<svg xmlns="http://www.w3.org/2000/svg"><symbol id="send" viewBox="0 0 20 20"><path d="M0 0 L20 0 L10 20z"/></symbol><symbol id="stop" viewBox="0 0 20 20"><path d="M0 0h20v20H0z"/></symbol><symbol id="bad"><script>window.pwned=true</script></symbol></svg>';
let hits=0;
const server=http.createServer((req,res)=>{
 if(req.url.startsWith('/cdn/assets/')){hits++;res.writeHead(200,{'content-type':'image/svg+xml','cache-control':'public,max-age=3600'});return res.end(sprite);}
 res.writeHead(200,{'content-type':'text/html'});res.end('<html><head><script>'+script+'</script><script>'+script+'</script></head><body><button id="send"><svg width="20" height="20"><use href="/cdn/assets/sprites-composer-ece24c50.svg#send-prompt-style-thin"/></svg></button></body></html>');
});
(async()=>{await new Promise(r=>server.listen(0,'127.0.0.1',r));const browser=await launchBackgroundBrowser();try{
 const c=await browser.newContext(),p=await c.newPage();await p.goto('http://127.0.0.1:'+server.address().port);
 await p.waitForFunction(()=>document.querySelector('use').getAttribute('href').startsWith('#chatshare-'));
 assert(await p.locator('use').evaluate(n=>n.getBBox().width>0));
 const initial=await p.locator('use').getAttribute('href');
 for(const id of ['stop-filled-style-thin','send-prompt-style-thin','send-prompt-style-thin']){
  await p.locator('use').evaluate((n,id)=>n.setAttribute('href','/cdn/assets/sprites-composer-ece24c50.svg#'+id),id);
  await p.waitForFunction(()=>document.querySelector('use').getAttribute('href').startsWith('#chatshare-'));
  assert.equal(await p.locator('[data-chatshare-icon]').count(),1);
 }
 assert.notEqual(await p.locator('use').getAttribute('href'),initial);
 await p.locator('use').evaluate(n=>n.setAttribute('href','/cdn/assets/sprites-composer-ece24c50.svg#bad'));
 await p.waitForTimeout(100);
 assert.equal(await p.evaluate(()=>window.pwned),undefined);
 assert.equal(await p.locator('use').getAttribute('href'),'/cdn/assets/sprites-composer-ece24c50.svg#bad');
 assert.equal(await p.locator('[data-chatshare-icon] script').count(),0);
 await p.locator('use').evaluate(n=>n.setAttribute('href','/cdn/assets/sprites-composer-future.svg#send'));
 await p.waitForTimeout(100);assert.equal(await p.locator('use').getAttribute('href'),'/cdn/assets/sprites-composer-future.svg#send');
 await p.evaluate(()=>{window.dispatchEvent(new PageTransitionEvent('pagehide',{persisted:true}));window.dispatchEvent(new PageTransitionEvent('pageshow',{persisted:true}));document.querySelector('use').setAttribute('href','/cdn/assets/sprites-composer-ece24c50.svg#send-prompt-style-thin');});
 await p.waitForFunction(()=>document.querySelector('use').getAttribute('href').startsWith('#chatshare-'));
 assert.equal(await p.locator('[data-chatshare-icon]').count(),1);
 // Unrelated and external URLs must never be enhanced.
 await p.locator('use').evaluate(n=>n.setAttribute('href','/cdn/assets/other.svg#send-prompt-style-thin'));
 await p.waitForTimeout(100);assert.equal(await p.locator('use').getAttribute('href'),'/cdn/assets/other.svg#send-prompt-style-thin');
 console.log(JSON.stringify({ok:true,checks:['real-svg-render','send-stop-send','same-node-rerender','one-defs','unknown-symbol-untouched','unrelated-untouched','future-version-untouched','bfcache-restored','duplicate-install-safe'],hits}));
 await c.close();
}finally{await browser.close();await new Promise(r=>server.close(r));}})().catch(e=>{console.error(e.message);process.exitCode=1;server.close();});
