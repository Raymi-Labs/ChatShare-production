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
 await p.getByRole('checkbox').check();await p.getByRole('button',{name:'创建订单并支付',exact:true}).click();await p.waitForURL('**/pay?order_id=*');
 const id=new URL(p.url()).searchParams.get('order_id');assert(id);assert(await p.getByRole('heading',{name:'完成付款，开始使用。'}).isVisible());
 const fields={pid:'test-merchant',trade_no:'SYNTHETIC-BROWSER-NOTIFY',out_trade_no:id,type:'alipay',name:'Synthetic browser',money:'31.00',trade_status:'TRADE_SUCCESS'};
 fields.sign=crypto.createHash('md5').update(Object.keys(fields).sort().map(k=>k+'='+fields[k]).join('&')+'synthetic-provider-key').digest('hex');fields.sign_type='MD5';
 const notify=await p.request.get(origin+'/payments/epay/notify?'+new URLSearchParams(fields));assert.equal(await notify.text(),'success');
 const deadline=Date.now()+10000;let order;
 while(Date.now()<deadline){order=(await (await p.request.get(origin+'/api/orders/'+id)).json()).order;if(order.status==='active')break;await new Promise(r=>setTimeout(r,100))}
 assert.equal(order.status,'active');await p.reload();assert(await p.getByRole('heading',{name:'服务已开通。'}).isVisible());
 await p.getByRole('link',{name:'进入我的服务 →'}).click();await p.waitForURL('**/app');assert.equal(await p.locator('[data-enter]').count(),1);
 await p.screenshot({path:path.join(evidence,'real-site-desktop.png'),fullPage:true});results.push('real register -> checkout -> signed synthetic notification -> real mirror activation -> dashboard');
 // Do not click mirror entry: .example.test is intentionally not reachable. HTTP test covers ticket consume.
 await p.setViewportSize({width:390,height:844});for(const route of ['/app','/orders','/help','/profile','/status','/plans']){await p.goto(origin+route);assert(!await p.evaluate(()=>document.documentElement.scrollWidth>innerWidth+1),route+' overflow')}
 await p.goto(origin+'/app');await p.screenshot({path:path.join(evidence,'real-site-mobile.png'),fullPage:true});results.push('six real customer routes mobile no overflow');
 // Script safeNext must reject an external destination even after valid login.
 const csrf=(await (await p.request.get(origin+'/api/session')).json()).csrf_token;
 assert((await p.request.post(origin+'/api/auth/logout',{headers:{'x-csrf-token':csrf},data:{}})).ok());
 await p.goto(origin+'/login?next='+encodeURIComponent('//evil.example.test/steal'));
 await p.locator('#email').fill('browser@example.test');await p.locator('[name="password"]').fill('Synthetic-Passphrase-42');await p.locator('button[type="submit"]').click();await p.waitForURL(origin+'/app');
 results.push('external next URL rejected after real login');assert.deepEqual(errors,[]);assert.deepEqual(external,[]);
 console.log(JSON.stringify({checks:results,pageErrors:errors,externalRequests:external}));
 }finally{await b.close()}})().catch(e=>{console.error(e);process.exit(1)});
