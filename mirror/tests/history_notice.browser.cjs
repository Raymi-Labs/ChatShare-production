// Real headful pointer regression: informational 429 notice cannot steal upload clicks.
const {launchBackgroundBrowser}=require('/Users/Zhuanz/.codex/skills/playwright-skill/lib/background-browser.cjs');
const http=require('node:http'),{execFileSync}=require('node:child_process'),path=require('node:path'),assert=require('node:assert/strict');
(async()=>{
 const script=execFileSync(process.env.MIRROR_TEST_PYTHON||'python3',['-c','from mirror.tab_binding import SCRIPT; print(SCRIPT)'],{cwd:path.resolve(__dirname,'..'),env:{...process.env,PYTHONPATH:'.'},encoding:'utf8'});
 const server=http.createServer((req,res)=>{
  if(req.url==='/binding.js'){res.setHeader('Content-Type','application/javascript');return res.end(script)}
  if(req.url==='/backend-api/conversations'){res.writeHead(429,{'x-chatshare-history-cooldown':'1','retry-after':'30'});return res.end('{}')}
  if(req.url==='/__chatshare/tab-binding'){res.writeHead(204);return res.end()}
  res.setHeader('Content-Type','text/html; charset=utf-8');res.end('<html><head><script src="/binding.js" data-binding="synthetic"></script></head><body><button id="upload" style="position:fixed;bottom:20px;left:20px;width:44px;height:36px" onclick="this.dataset.clicked=1">添加文件</button></body></html>');
 });await new Promise(r=>server.listen(0,'127.0.0.1',r));let browser;
 try{browser=await launchBackgroundBrowser();let c=await browser.newContext();let p=await c.newPage();
  for(const width of [1450,390]){await p.setViewportSize({width,height:844});await p.goto('http://127.0.0.1:'+server.address().port);await p.evaluate(()=>fetch('/backend-api/conversations'));await p.getByRole('status').waitFor();assert.match(await p.getByRole('status').innerText(),/限制历史读取/);await p.locator('#upload').click({timeout:1500});assert.equal(await p.locator('#upload').getAttribute('data-clicked'),'1');}
  console.log('PASS: desktop/mobile visible history notice does not intercept upload clicks');
 }finally{if(browser)await browser.close();server.close();}
})().catch(e=>{console.error(e.message);process.exitCode=1});
