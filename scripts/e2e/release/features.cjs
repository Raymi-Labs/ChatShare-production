/** Explicit real-upstream feature proofs. A visible reply is not a downloaded file. */
const fs=require('node:fs'),path=require('node:path'),os=require('node:os'),assert=require('node:assert/strict');
const {launchBackgroundBrowser}=require(path.join(os.homedir(),'.codex/skills/playwright-skill/lib/background-browser.cjs'));
const cfg=JSON.parse(fs.readFileSync(process.argv[2]));const out=path.resolve(cfg.output);fs.mkdirSync(out,{recursive:true,mode:0o700});
const report={case:cfg.case,startedAt:new Date().toISOString(),run:cfg.run,version:cfg.version,feature:cfg.feature,tier:cfg.tier,passed:false,checks:[]};let browser,page;const fileRequests=new Set();
function save(){fs.writeFileSync(path.join(out,'results.json'),JSON.stringify(report,null,2),{mode:0o600});}
function pass(name,detail){report.checks.push({name,status:'PASS',detail});save();}
async function send(prompt){await page.locator('#prompt-textarea').fill(prompt);await page.getByTestId('send-button').click();}
async function ready(){await page.locator('#prompt-textarea').waitFor({timeout:120000});await page.waitForFunction(()=>performance.getEntriesByName('chatshare-composer-ready').length>0,null,{timeout:120000});const dismiss=page.getByRole('button',{name:'知道了',exact:true});if(await dismiss.isVisible().catch(()=>false))await dismiss.click();}
async function downloadCSV(){const pending=page.waitForEvent('download',{timeout:60000});pending.catch(()=>{});await page.getByRole('button',{name:'下载 acceptance.csv',exact:true}).click();const previewDownload=page.getByRole('button',{name:'下载',exact:true}).last();const action=await Promise.race([pending.then(()=> 'download'),previewDownload.click({timeout:45000}).then(()=> 'preview')]);const download=await pending;assert.equal(await download.failure(),null);const file=path.join(out,'acceptance-'+Date.now()+'.csv');await download.saveAs(file);const text=fs.readFileSync(file,'utf8').replace(/^\uFEFF/,'').replace(/\r\n/g,'\n').trim();assert.equal(text,'name,value\nmirror,42');pass('CSV bytes verified',{bytes:fs.statSync(file).size});}
(async()=>{save();try{browser=await launchBackgroundBrowser();const context=await browser.newContext({acceptDownloads:true,viewport:{width:1440,height:1000}});page=await context.newPage();await require('./dialogs.cjs').install(page,name=>pass(name));page.setDefaultTimeout(45000);page.on('response',r=>{if(r.status()>=400){report.httpFailures??=[];report.httpFailures.push({route:new URL(r.url()).pathname,status:r.status(),requestId:r.headers()['x-request-id']});save();}});page.on('request',r=>{const u=new URL(r.url());if(u.hostname===cfg.tier+'.chatshare.tv'&&(/interpreter\/download|estuary\/content/.test(u.pathname)))fileRequests.add(u.pathname+u.search);});
await page.goto((cfg.site||'https://chatshare.tv')+'/signin',{waitUntil:'domcontentloaded'});await page.locator('#email').fill(cfg.actor.email);await page.locator('#password').fill(cfg.actor.password);await page.getByRole('button',{name:'登录',exact:true}).click();await page.waitForURL('**/dashboard');await page.locator('a[href="'+cfg.actor.entry+'"]').first().click();await ready();pass('real entry');
if(cfg.feature==='download'||cfg.feature==='file-isolation'){
 const material=path.join(cfg.sentinelDirectory,'file-'+cfg.tier+'.json');
 if(fs.existsSync(material)){const old=JSON.parse(fs.readFileSync(material));assert.equal(old.email,cfg.actor.email);await page.goto(new URL(page.url()).origin+'/c/'+old.id,{waitUntil:'domcontentloaded'});}
 else await send('请用 Python 创建可下载的 acceptance.csv 文件，内容恰好两行：name,value 和 mirror,42。给出真实文件链接。');
 await page.getByRole('button',{name:'下载 acceptance.csv',exact:true}).waitFor({timeout:240000});
 await page.waitForURL(u=>/^\/c\/[a-f0-9-]{36}$/.test(u.pathname),{timeout:30000});
 if(!fs.existsSync(material)){fs.mkdirSync(cfg.sentinelDirectory,{recursive:true,mode:0o700});fs.writeFileSync(material,JSON.stringify({email:cfg.actor.email,id:new URL(page.url()).pathname.split('/').pop(),version:cfg.version,validated:false}),{mode:0o600});}
 await downloadCSV();
 const cid=new URL(page.url()).pathname.split('/').pop();assert(/^[a-f0-9-]{36}$/.test(cid));
 fs.mkdirSync(cfg.sentinelDirectory,{recursive:true,mode:0o700});fs.writeFileSync(material,JSON.stringify({email:cfg.actor.email,id:cid,version:cfg.version,createdAt:new Date().toISOString()}),{mode:0o600});
 await page.reload({waitUntil:'domcontentloaded'});await page.getByRole('button',{name:'下载 acceptance.csv',exact:true}).waitFor({timeout:120000});await downloadCSV();
 await page.goto((cfg.site||'https://chatshare.tv')+'/dashboard');await page.locator('form[action="/signout"] button').click();
 await page.goto((cfg.site||'https://chatshare.tv')+'/signin');await page.locator('#email').fill(cfg.actor.email);await page.locator('#password').fill(cfg.actor.password);await page.getByRole('button',{name:'登录',exact:true}).click();await page.waitForURL('**/dashboard');await page.locator('a[href="'+cfg.actor.entry+'"]').first().click();await ready();await page.goto(new URL(page.url()).origin+'/c/'+cid,{waitUntil:'domcontentloaded'});await downloadCSV();pass('download after full logout and login');
 if(cfg.feature==='file-isolation'){
  assert(cfg.peer&&cfg.sameUpstreamVerified,'Concrete same-upstream peer required');assert(fileRequests.size>0,'Observed file routes required');
  const other=await browser.newContext(),foreign=await other.newPage();await require('./dialogs.cjs').install(foreign,name=>pass('peer:'+name));
  try{
   await foreign.goto((cfg.site||'https://chatshare.tv')+'/signin');await foreign.locator('#email').fill(cfg.peer.email);await foreign.locator('#password').fill(cfg.peer.password);await foreign.getByRole('button',{name:'登录',exact:true}).click();await foreign.waitForURL('**/dashboard');await foreign.locator('a[href="'+cfg.peer.entry+'"]').first().click();await foreign.locator('#prompt-textarea').waitFor({timeout:120000});
   for(const route of fileRequests){const result=await foreign.evaluate(async route=>{const r=await fetch(route,{signal:AbortSignal.timeout(30000)});return {status:r.status,bytes:(await r.arrayBuffer()).byteLength};},route);assert([403,404].includes(result.status),'Foreign file route must be denied: '+new URL(route,'https://placeholder.test').pathname);pass('foreign file route denied',{route:new URL(route,'https://placeholder.test').pathname,status:result.status});}
  }finally{try{await foreign.goto((cfg.site||'https://chatshare.tv')+'/dashboard');await foreign.locator('form[action="/signout"] button').click();}finally{await other.close();}}
 }

}else if(cfg.feature==='model-switch'){
 const picker=page.getByRole('button',{name:/^(Instant|Thinking|Pro|Auto|即时|思考|自动)$/}).first();await picker.click();
 const menu=page.getByRole('menu').last();await menu.waitFor();await menu.getByRole('menuitem',{name:'选择模型',exact:true}).click();
 fs.writeFileSync(path.join(out,'model-menu.txt'),await menu.ariaSnapshot(),{mode:0o600});const choices=await menu.getByRole('menuitemradio').allTextContents();assert(choices.length>=2,'At least two supported model modes must be selectable');report.modelChoices=choices;
 for(let index=0;index<2;index++){
  if(index){await picker.click();await menu.getByRole('menuitem',{name:'选择模型',exact:true}).click();}const choice=menu.getByRole('menuitemradio').nth(index);assert(await choice.isEnabled());await choice.click();
  const before=await page.locator('[data-message-author-role="assistant"]').count();const marker='MODEL_'+index+'_'+cfg.run;
  await send('只输出 '+marker);await page.waitForFunction(n=>document.querySelectorAll('[data-message-author-role="assistant"]').length>n,before,{timeout:180000});await page.locator('[data-message-author-role="assistant"]').last().filter({hasText:marker}).waitFor({timeout:180000});pass('selected model replies',{choice:choices[index]});
 }
}else if(cfg.feature==='upload'){
 const uploader=page.locator('input[type=file]').first();
 await uploader.setInputFiles(path.join(__dirname,'../fixtures/acceptance.csv'));
 await send('请读取上传的 CSV。value 列之和是多少？只回复数字。');
 await page.locator('[data-message-author-role="assistant"]').filter({hasText:'42'}).last().waitFor({timeout:180000});assert.equal((await page.locator('[data-message-author-role="assistant"]').last().innerText()).trim(),'42');pass('uploaded bytes interpreted');
 await uploader.setInputFiles(path.join(__dirname,'../fixtures/acceptance.png'));
 const count=await page.locator('[data-message-author-role="assistant"]').count();
 await send('新上传图片中央是什么形状、什么颜色？只描述图中可见内容。');
 await page.waitForFunction(n=>document.querySelectorAll('[data-message-author-role="assistant"]').length>n,count,{timeout:180000});
 await page.locator('[data-message-author-role="assistant"]').last().filter({hasText:/紫/}).filter({hasText:/圆/}).waitFor({timeout:180000});
 await page.getByTestId('stop-button').waitFor({state:'hidden',timeout:180000});
 assert.match(await page.locator('[data-message-author-role="assistant"]').last().innerText(),/圆/);pass('image upload visually interpreted');
 await page.reload({waitUntil:'domcontentloaded'});await page.locator('[data-message-author-role="assistant"]').last().filter({hasText:/紫/}).waitFor({timeout:120000});pass('uploaded image history restored');
}else if(cfg.feature==='search'){
 await send('请联网搜索 OpenAI 的官方网站，给出来源链接。必须实际搜索网络。');
 const answer=page.locator('[data-message-author-role="assistant"]').last();await answer.waitFor({timeout:180000});await page.getByTestId('stop-button').waitFor({state:'hidden',timeout:180000});
 const links=await answer.locator('a[href^="https://"]').evaluateAll(nodes=>nodes.map(n=>n.href));assert(links.some(h=>(new URL(h).hostname==='openai.com'||new URL(h).hostname.endsWith('.openai.com'))),'official source link must exist');
 const resources=await page.evaluate(()=>performance.getEntriesByType('resource').map(r=>r.name));report.resources=resources.filter(u=>/search|citation/.test(u)).map(u=>new URL(u).pathname);const cid=new URL(page.url()).pathname.split('/').pop();const detail=await page.evaluate(async cid=>{const r=await fetch('/backend-api/conversation/'+cid);if(!r.ok)throw new Error('Search history cannot be read');return r.text();},cid);assert(/web\.run|web_search_call|search_result|search_queries/.test(detail),'Actual search tool evidence required, not merely a generated link');pass('search source links and tool evidence',{links});
}else if(cfg.feature==='image'){
 const material=path.join(cfg.sentinelDirectory,'image-'+cfg.tier+'.json');
 if(fs.existsSync(material)){const saved=JSON.parse(fs.readFileSync(material));assert.equal(saved.email,cfg.actor.email);await page.goto(new URL(page.url()).origin+'/c/'+saved.id,{waitUntil:'domcontentloaded'});}
 else await send('请生成一张图片：白色背景中央一个橙色圆形，不要文字。');
 const image=page.getByRole('img',{name:/^已生成图片：|^Image created:/}).last();await image.waitFor({timeout:300000});await page.waitForFunction(e=>e.complete&&e.naturalWidth>64,await image.elementHandle(),{timeout:60000});pass('generated raster decoded');
 const id=new URL(page.url()).pathname.split('/').pop();assert(/^[a-f0-9-]{36}$/.test(id));fs.mkdirSync(cfg.sentinelDirectory,{recursive:true,mode:0o700});fs.writeFileSync(material,JSON.stringify({email:cfg.actor.email,id,version:cfg.version}),{mode:0o600});
 await page.getByRole('button',{name:/^已生成图片：|^Image created:/}).last().click();
 const pending=page.waitForEvent('download',{timeout:60000});pending.catch(()=>{});await page.getByRole('button',{name:/下载|Download/}).last().click();const d=await pending;await d.saveAs(path.join(out,'generated-image'));const bytes=fs.readFileSync(path.join(out,'generated-image'));assert(bytes.length>100);assert(bytes[0]===137||bytes[0]===255||bytes.subarray(0,4).toString()==='RIFF');pass('image downloaded and signature checked');
}else if(cfg.feature==='research'||cfg.feature==='research-controls'){
 // Research is an explicit tool choice; merely asking for a long answer does not qualify.
 const tools=page.getByRole('button',{name:'添加文件等',exact:true});await tools.click();
 const research=page.getByText('深度研究',{exact:true});
 try{await research.waitFor({timeout:10000});}catch(error){
  report.interactionFailures=['Research tools menu did not open on first click'];report.checks.push({name:'research tool first click',status:'FAIL'});save();
  // Continue downstream proof after the observed first-click defect; the case
  // remains FAIL even if every subsequent research operation succeeds.
  await tools.click();await research.waitFor({timeout:10000});
 }
 fs.writeFileSync(path.join(out,'research-menu.txt'),await page.locator('body').ariaSnapshot(),{mode:0o600});await research.click();await page.getByRole('button',{name:/深度研究|Deep research/}).first().waitFor({timeout:30000}).catch(()=>{});
 await send(fs.readFileSync(path.join(__dirname,'../fixtures/research.txt'),'utf8'));
 const start=page.getByRole('button',{name:/^开始研究$|^开始$|^Start research$|^Start$/}).first();await start.waitFor({timeout:240000});await start.click();pass('draft and explicit research start');
 await page.waitForURL(u=>/^\/c\/[a-f0-9-]{36}$/.test(u.pathname),{timeout:30000});await page.reload({waitUntil:'domcontentloaded'});await ready();pass('research reconnect through canonical history');
 if(cfg.feature==='research-controls'){
  const stop=page.getByRole('button',{name:/^停止研究$|^停止$|^Stop research$|^Stop$/}).first();await stop.waitFor({timeout:180000});await stop.click();
  const confirm=page.getByRole('dialog').getByRole('button',{name:/停止|Stop/});if(await confirm.isVisible().catch(()=>false))await confirm.click();
  await page.getByText(/研究已停止|已停止研究|已取消研究|Research stopped|Research cancelled/).first().waitFor({timeout:120000});pass('explicit research stop acknowledged');
 }else{
 const exportButton=page.getByRole('button',{name:/下载|Download|导出|Export/}).last();await exportButton.waitFor({timeout:900000});await exportButton.click();const menu=page.getByRole('menu').last();await menu.waitFor();const options=await menu.getByRole('menuitem').allTextContents();assert(options.length>0,'research export options present');report.exportOptions=options;
 for(let i=0;i<options.length;i++){
   if(i){await exportButton.click();await menu.waitFor();}
   const label=options[i];if(/复制|Copy/.test(label)){await context.grantPermissions(['clipboard-read','clipboard-write']);await menu.getByRole('menuitem').nth(i).click();const text=await page.evaluate(()=>navigator.clipboard.readText());assert(text.trim().length>100);pass('research export '+label,{characters:text.length});continue;}
   const pending=page.waitForEvent('download',{timeout:90000});pending.catch(()=>{});await menu.getByRole('menuitem').nth(i).click();const d=await pending;assert.equal(await d.failure(),null);const file=path.join(out,'research-'+i);await d.saveAs(file);const bytes=fs.readFileSync(file);assert(bytes.length>100);if(/pdf/i.test(label))assert(bytes.subarray(0,4).toString()==='%PDF');if(/word|docx/i.test(label))assert(bytes.subarray(0,2).toString()==='PK');if(/markdown|md|文本/i.test(label))assert(bytes.toString('utf8').trim().length>100);pass('research export '+label,{bytes:bytes.length});
 }
 }
}else throw new Error('Unknown feature');
await page.screenshot({path:path.join(out,'complete.png')});report.passed=!report.interactionFailures?.length;if(!report.passed)process.exitCode=1;
}catch(e){report.error=String(e.message);process.exitCode=1;if(page)fs.writeFileSync(path.join(out,'failure-dom.txt'),await page.locator('body').ariaSnapshot().catch(()=>''),{mode:0o600});if(page)await page.screenshot({path:path.join(out,'failure.png'),timeout:5000}).catch(()=>{});}
finally{if(page)try{await page.goto((cfg.site||'https://chatshare.tv')+'/dashboard');await page.locator('form[action="/signout"] button').click();}catch{report.passed=false;report.cleanupError=true;process.exitCode=1;}if(browser)await browser.close();report.completedAt=new Date().toISOString();save();console.log(JSON.stringify({feature:cfg.feature,tier:cfg.tier,passed:report.passed,error:report.error}));}})();
