const assert=require('node:assert/strict'),http=require('node:http'),cp=require('node:child_process');
const {launchBackgroundBrowser}=require(require('node:path').join(require('node:os').homedir(),'.codex/skills/playwright-skill/lib/background-browser.cjs'));
(async()=>{
 const requested=[];let rootDone=false;
 const original=`<script type="module" nonce="test">import "/cdn/assets/manifest-build.js"; import "/cdn/assets/root.js";
 window.__reactRouterRouteModules={};
 window.__reactRouterRouteModules["routes/_conversation"] = await import(window.__reactRouterManifest.routes["routes/_conversation"].module);
 window.__reactRouterRouteModules["routes/_conversation._index"] = await import(window.__reactRouterManifest.routes["routes/_conversation._index"].module);
 window.done=true;</script>`;
 const localeSource='<html lang="zh-CN"><head><link rel="modulepreload" href="/cdn/assets/4813494d-k8irhwgyndslitf0.js" nonce="test">';
 const hint=cp.execFileSync('.venv/bin/python',['-c','import sys; from gateway.chat_module_hints import route_hints; print(route_hints(sys.stdin.read()))'],{input:localeSource+original,encoding:'utf8'});
 const server=http.createServer(async(req,res)=>{
  requested.push({path:req.url,rootDone});res.setHeader('Cache-Control','public,max-age=3600');
  if(req.url==='/'){res.setHeader('Content-Type','text/html');res.end('<html><head>'+hint+original+'</head><body>Chat</body></html>');return;}
  res.setHeader('Content-Type','text/javascript');
  if(req.url.includes('manifest-')){res.end('window.manifestRuns=(window.manifestRuns||0)+1;window.__reactRouterManifest={routes:{"routes/_conversation":{module:"/cdn/assets/chat.js"},"routes/_conversation._index":{module:"/cdn/assets/index.js"}}}');return;}
  if(/70025534|04a8820c/.test(req.url)){res.end('throw Error("preload must not execute locale code")');return;}
  if(req.url.endsWith('/root.js')){await new Promise(r=>setTimeout(r,500));rootDone=true;res.end('window.execution=["root"]');return;}
  if(req.url.endsWith('/chat.js')){res.end('window.execution.push("chat"); export const ready=true;');return;}
  if(req.url.endsWith('/index.js')){res.end('window.execution.push("index"); export const ready=true;');return;}
  res.end('');
 });await new Promise(r=>server.listen(0,'127.0.0.1',r));let browser;
 try{browser=await launchBackgroundBrowser();const page=await browser.newPage();await page.goto('http://127.0.0.1:'+server.address().port);await page.waitForFunction(()=>window.done===true);
 assert.deepEqual(await page.evaluate(()=>window.execution),['root','chat','index']);
 assert.equal(await page.evaluate(()=>window.manifestRuns),1);
 for(const name of ['chat','index']){const hits=requested.filter(r=>r.path==='/cdn/assets/'+name+'.js');assert.equal(hits.length,1);assert.equal(hits[0].rootDone,false,'route discovered before slow root arrives');}
 for(const name of ['70025534','04a8820c'])assert.equal(requested.find(r=>r.path.includes(name)).rootDone,false);
 console.log(JSON.stringify({ok:true,parallelDiscovery:true,executionUnchanged:true,manifestRuns:1}));
 }finally{if(browser)await browser.close();await new Promise(r=>server.close(r));}
})().catch(e=>{console.error(e);process.exitCode=1});
