/* Local real template/JS flow. No real payment, mail, ChatGPT, or user's browser. */
const assert=require('node:assert/strict'),fs=require('node:fs'),path=require('node:path'),os=require('node:os'),crypto=require('node:crypto');
const helper=process.env.CHATSHARE_BROWSER_HELPER||path.join(os.homedir(),'.codex/skills/playwright-skill/lib/background-browser.cjs');
const {launchBackgroundBrowser}=require(helper);
const [origin,outbox,evidence]=process.argv.slice(2);
(async()=>{const b=await launchBackgroundBrowser();let results=[];try{
 const p=await b.newPage({viewport:{width:1440,height:1000}});const errors=[],external=[];
 p.on('pageerror',e=>errors.push(e.message));
 await p.route('**/*',route=>{const u=new URL(route.request().url());if(u.origin!==origin){external.push(u.origin);return route.abort()}return route.continue()});
 await p.goto(origin+'/plans');assert(await p.locator('#announcement-modal').isVisible());assert((await p.locator('.modal-community').innerText()).includes('1126584370'));await p.getByRole('button',{name:'关闭，继续访问'}).click();
 await p.locator('a[href="/checkout?product_id=plus-shared_5-month"]').click();await p.waitForURL('**/login?next=*');
 // Registration executes genuine API/CSRF/password hashing with captured synthetic mail.
 await p.goto(origin+'/register?next='+encodeURIComponent('/checkout?product_id=plus-shared_5-month'));
 await p.locator('#email').fill('browser@example.test');await p.locator('#password').fill('Synthetic-Passphrase-42');await p.locator('#password-confirm').fill('Synthetic-Passphrase-42');
 await p.locator('[data-send-code="register"]').click();await p.waitForFunction(()=>document.querySelector('[data-send-code]').textContent.includes('秒后'));
 const code=JSON.parse(fs.readFileSync(outbox,'utf8')).find(x=>x.email==='browser@example.test'&&x.purpose==='register').code;
 await p.locator('#code').fill(code);await p.getByRole('button',{name:'验证邮箱并注册'}).click();await p.waitForURL('**/checkout?product_id=*');
 const staleCheckout=await p.content();
 await p.getByRole('checkbox').check();await p.getByRole('button',{name:'创建订单并支付',exact:true}).click();await p.waitForURL('**/pay?order_id=*');
 const id=new URL(p.url()).searchParams.get('order_id');assert(id);assert(await p.getByRole('heading',{name:'完成付款，开始使用。'}).isVisible());
 const fields={pid:'test-merchant',trade_no:'SYNTHETIC-BROWSER-NOTIFY',out_trade_no:id,type:'alipay',name:'Synthetic browser',money:'38.00',trade_status:'TRADE_SUCCESS'};
 fields.sign=crypto.createHash('md5').update(Object.keys(fields).sort().map(k=>k+'='+fields[k]).join('&')+'synthetic-provider-key').digest('hex');fields.sign_type='MD5';
 const notify=await p.request.get(origin+'/payments/epay/notify?'+new URLSearchParams(fields));assert.equal(await notify.text(),'success');
 const deadline=Date.now()+10000;let order;
 while(Date.now()<deadline){order=(await (await p.request.get(origin+'/api/orders/'+id)).json()).order;if(order.status==='active')break;await new Promise(r=>setTimeout(r,100))}
 assert.equal(order.status,'active');await p.reload();assert(await p.getByRole('heading',{name:'服务已开通。'}).isVisible());
 await p.getByRole('link',{name:'进入我的服务 →'}).click();await p.waitForURL('**/app');assert.equal(await p.locator('[data-enter]').count(),1);
 await p.screenshot({path:path.join(evidence,'real-site-desktop.png'),fullPage:true});results.push('real register -> checkout -> signed synthetic notification -> real mirror activation -> dashboard');
 // Existing service: catalogue and old links must not offer an impossible new purchase.
 await p.goto(origin+'/plans?duration_seconds=86400');
 await p.getByRole('link',{name:'续费此服务 · 24小时 →',exact:true}).click();
 assert(await p.getByRole('heading',{name:'确认续费',exact:true}).isVisible());
 assert((await p.locator('[name=renew_grant_id]').inputValue()).length>0);
 assert((await p.locator('.checkout-main').innerText()).includes('预计续费至'));
 await p.screenshot({path:path.join(evidence,'renewal-review-desktop.png'),fullPage:true});
 await p.goto(origin+'/checkout?product_id=plus-shared_5-day');
 assert(await p.getByRole('heading',{name:'已有 Plus 服务',exact:true}).isVisible());
 assert.equal(await p.locator('form[action="/api/orders"]').count(),0);
 await p.getByRole('link',{name:'核对原服务续费 · 24小时 →',exact:true}).click();
 assert(await p.getByRole('heading',{name:'确认续费',exact:true}).isVisible());
 results.push('catalogue and old checkout link lead to explicit original-service renewal');
 // Simulate an old tab, but submit to the real backend, not a mocked payment API.
 const prior=(await (await p.request.get(origin+'/api/orders')).json()).orders.length;
 await p.route('**/checkout?stale-test=1',r=>r.fulfill({status:200,contentType:'text/html',body:staleCheckout}));
 await p.goto(origin+'/checkout?stale-test=1');
 await p.getByRole('checkbox').check();await p.getByRole('button',{name:'创建订单并支付',exact:true}).click();
 await p.waitForFunction(()=>!document.querySelector('[data-renewal-recovery]').hidden);
 assert((await p.locator('[data-form-error]').innerText()).includes('本次未创建订单'));
 assert.equal((await (await p.request.get(origin+'/api/orders')).json()).orders.length,prior);
 await p.getByRole('link',{name:'重新核对当前服务与购买方式',exact:true}).click();
 assert(await p.getByRole('heading',{name:'已有 Plus 服务',exact:true}).isVisible());
 await p.unroute('**/checkout?stale-test=1');
 results.push('stale tab real API refuses duplicate, creates no order and exposes working recovery');
 // Do not click mirror entry: .example.test is intentionally not reachable. HTTP test covers ticket consume.
 await p.setViewportSize({width:390,height:844});for(const route of ['/app','/orders','/help','/profile','/status','/plans']){await p.goto(origin+route);assert(!await p.evaluate(()=>document.documentElement.scrollWidth>innerWidth+1),route+' overflow')}
 await p.goto(origin+'/app');await p.screenshot({path:path.join(evidence,'real-site-mobile.png'),fullPage:true});results.push('six real customer routes mobile no overflow');
 for(const route of ['/plans?duration_seconds=86400','/checkout?product_id=plus-shared_5-day','/checkout?product_id=plus-shared_3-day']){
   await p.goto(origin+route);assert(!await p.evaluate(()=>document.documentElement.scrollWidth>innerWidth+1),route+' overflow');
 }
 await p.screenshot({path:path.join(evidence,'existing-service-mobile.png'),fullPage:true});
 results.push('mobile existing-service and different-sharing recovery stay within viewport');
 // Script safeNext must reject an external destination even after valid login.
 const csrf=(await (await p.request.get(origin+'/api/session')).json()).csrf_token;
 assert((await p.request.post(origin+'/api/auth/logout',{headers:{'x-csrf-token':csrf},data:{}})).ok());
 await p.goto(origin+'/login?next='+encodeURIComponent('//evil.example.test/steal'));
 await p.locator('#email').fill('browser@example.test');await p.locator('[name="password"]').fill('Synthetic-Passphrase-42');await p.locator('button[type="submit"]').click();await p.waitForURL(origin+'/app');
 results.push('external next URL rejected after real login');
 // Check every commercial page family with real templates/data, not the design stub.
 const routes=['/','/plans','/checkout?product_id=plus-shared_3-day','/login','/register','/recover','/app','/profile','/status','/orders','/orders/'+id,'/pay?order_id='+id,'/renew','/announcements','/help','/manage','/manage/ops-report','/manage/campaign','/campaign/rules','/invite/synthetic','/rewards','/__gallery_404__'];
 for(const width of [1440,390,320]){
   await p.setViewportSize({width,height:width===1440?1000:844});
   for(const route of routes){
     const response=await p.goto(origin+route);
     assert.equal(response.status(),route==='/__gallery_404__'?404:200,route+' status');
     if(route==='/manage'){
       await p.waitForFunction(()=>!document.querySelector('#operator').textContent.includes('正在'));
       assert(await p.locator('.brand svg.brand-mark').isVisible());
       assert(!(await p.locator('body').innerText()).includes('{%'));
     }
     assert(await p.locator('link[href^="/static/gallery-tokens.css"]').count(),route+' theme stylesheet missing');
     if(['/','/app','/announcements'].includes(route)){
       const download=p.getByRole('link',{name:/下载安卓 APK/});
       assert(await download.isVisible(),route+' missing visible Android download');
       assert.equal(await download.getAttribute('href'),'/static/downloads/ChatShare-1.0.2.apk');
       assert.notEqual(await download.getAttribute('download'),null);
     }
     const issues=await p.evaluate(()=>{
       const nonNeutral=[];
       for(const el of document.querySelectorAll('body, body *')){
         const style=getComputedStyle(el);
         for(const key of ['color','backgroundColor','borderTopColor','outlineColor']){
           const rgb=style[key].match(/^rgba?\((\d+),\s*(\d+),\s*(\d+)/);
           if(rgb&&(rgb[1]!==rgb[2]||rgb[2]!==rgb[3]))nonNeutral.push(el.tagName+' '+key+' '+style[key]);
         }
       }
       return {overflow:document.documentElement.scrollWidth>innerWidth+1,nonNeutral:nonNeutral.slice(0,5)};
     });
     assert(!issues.overflow,width+' '+route+' overflow');
     assert.deepEqual(issues.nonNeutral,[],width+' '+route+' chromatic UI');
     if(width!==320&&['/','/plans','/manage','/manage/ops-report'].includes(route))
       await p.screenshot({path:path.join(evidence,`gallery-${route.slice(1).replaceAll('/','-')||'home'}-${width}.png`),fullPage:true});
   }
 }
 await p.goto(origin+'/');assert.equal(await p.locator('#home-video').evaluate(v=>v.readyState),0);
 await p.getByRole('button',{name:'播放视频',exact:true}).click();
 await p.waitForFunction(()=>document.querySelector('#home-video').readyState>=2&&!document.querySelector('#home-video').paused);
 await p.locator('#home-video').evaluate(v=>v.pause());
 results.push('commercial pages: gallery theme, no horizontal overflow at three widths, real local media playback');
 assert.deepEqual(errors,[]);assert.deepEqual(external,[]);
 console.log(JSON.stringify({checks:results,pageErrors:errors,externalRequests:external}));
 }finally{await b.close()}})().catch(e=>{console.error(e);process.exit(1)});
