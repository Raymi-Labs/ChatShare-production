/** Synthetic rendered PUX workflow; headful without activating Chrome. */
const fs=require('node:fs'),path=require('node:path'),assert=require('node:assert/strict');
const {launchBackgroundBrowser}=require('/Users/Zhuanz/.codex/skills/playwright-skill/lib/background-browser.cjs');
const base=process.env.POOL_TEST_URL||'http://127.0.0.1:8799',out=path.resolve(process.env.POOL_TEST_OUTPUT||'work/pool-experience/browser');
fs.mkdirSync(out,{recursive:true});
(async()=>{const browser=await launchBackgroundBrowser();const result={checks:[],passed:false};let page;try{
 const context=await browser.newContext({viewport:{width:1440,height:1000}});page=await context.newPage();page.setDefaultTimeout(10000);
 const errors=[];page.on('pageerror',e=>errors.push(e.message));page.on('dialog',d=>d.accept());
 await page.goto(base+'/admin/login');await page.locator('#admin-password').fill('test-admin-password');await page.getByRole('button',{name:'登录后台',exact:true}).click();
 await page.goto(base+'/admin/pool');await page.locator('.fleet-card').first().waitFor();
 await page.locator('#inventory-auto').click();
 assert.equal(await page.locator('.fleet-card').count(),19);
 await page.screenshot({path:path.join(out,'fleet-1440.png'),fullPage:true});result.checks.push('initial fleet and supply');
 const cards=await page.locator('.fleet-card').evaluateAll(nodes=>nodes.map(n=>n.dataset.account));
 await page.getByRole('button',{name:'表格',exact:true}).click();assert(await page.locator('#pool-table-view').isVisible());
 assert.deepEqual(await page.locator('#pool-table tbody tr').evaluateAll(nodes=>nodes.map(n=>n.dataset.account)),cards);result.checks.push('fleet/table parity');
 await page.getByRole('button',{name:'车队图',exact:true}).click();
 await page.getByRole('link',{name:'筛选 Plus 账号',exact:true}).click();
 await page.waitForFunction(()=>JSON.parse(document.querySelector('#inventory-state').textContent).query.plan==='plus');
 assert.equal(await page.locator('.fleet-card').count(),7);result.checks.push('supply filter navigation');
 await page.getByRole('link',{name:'清除筛选',exact:true}).first().click();
 await page.waitForFunction(()=>JSON.parse(document.querySelector('#inventory-state').textContent).total===19);
 await page.locator('#inventory-select-page').check();assert(await page.locator('#inventory-selection').isVisible());
 assert.equal(await page.evaluate(()=>window.poolSelection().ids.length),19);
 await page.getByRole('button',{name:'取消选择',exact:true}).click();result.checks.push('explicit page selection');
 await page.locator('.fleet-card .inventory-select').first().check();
 await page.getByRole('button',{name:'停止新增',exact:true}).click();
 await page.locator('#pool-batch-submit').click();
 await page.waitForFunction(()=>document.querySelector('#pool-task-status').textContent.includes('已完成'));
 assert(await page.locator('#pool-task-results').isVisible());
 assert((await page.locator('#pool-task-results').innerText()).includes('已完成'));
 await page.locator('#pool-tasks-dialog [data-pool-close]').click();
 await page.getByRole('button',{name:'任务中心',exact:true}).click();
 await page.locator('#pool-task-history option[value^="pt-"]').first().waitFor({state:'attached'});
 const taskId=await page.locator('#pool-task-history option[value^="pt-"]').first().getAttribute('value');
 await page.locator('#pool-task-history').selectOption(taskId);
 await page.waitForFunction(()=>document.querySelector('#pool-task-status').textContent.includes('已完成'));
 await page.locator('#pool-tasks-dialog [data-pool-close]').click();
 await page.getByRole('button',{name:'取消选择',exact:true}).click();
 result.checks.push('batch pause and durable task result');

 await page.locator('.fleet-card:has(.seat-active) .account-email').first().click();await page.locator('.inventory-drawer').waitFor();
 for(const tab of ['用户与席位','凭据与订阅','检测与出口','操作记录','概览']){await page.getByRole('tab',{name:tab,exact:true}).click();assert.equal(await page.getByRole('tab',{name:tab,exact:true}).getAttribute('aria-selected'),'true');}
 await page.locator('#inventory-note').fill('浏览器验收备注');await page.getByRole('button',{name:'保存资料',exact:true}).click();
 await page.waitForFunction(()=>document.querySelector('#inventory-message').textContent.includes('资料已保存'));
 assert.equal(await page.locator('#inventory-note').inputValue(),'浏览器验收备注');result.checks.push('five detail tabs and metadata write/read');
 await page.getByRole('tab',{name:'凭据与订阅',exact:true}).click();
 await page.locator('#detail-credentials summary').click();
 await page.getByRole('button',{name:'查看原文（二次验证）',exact:true}).click();
 await page.locator('#pool-reveal-password').fill('test-admin-password');
 await page.getByRole('button',{name:'验证并显示',exact:true}).click();
 await page.locator('#pool-reveal-value').waitFor();
 assert((await page.locator('#pool-reveal-value').inputValue()).startsWith('sess-inventory-'));
 await page.locator('#pool-reveal-dialog [data-pool-close]').click();
 assert.equal(await page.locator('#pool-reveal-value').inputValue(),'');
 result.checks.push('step-up reveal and close clears secret');
 await page.getByRole('tab',{name:'概览',exact:true}).click();
 await page.getByRole('button',{name:'预览切换为福利体验',exact:true}).click();
 await page.waitForFunction(()=>document.querySelector('#inventory-purpose-status').textContent.includes('正式使用'));
 assert(await page.locator('#inventory-purpose-confirm').isHidden());
 await page.locator('#inventory-purpose-dialog [data-pool-close]').click();
 result.checks.push('occupied purpose change blocked before confirm');

 await page.getByRole('link',{name:'关闭账号详情',exact:true}).last().click();await page.locator('.inventory-drawer').waitFor({state:'hidden'});
 await page.locator('#pool-fleet .account-email').filter({hasText:'fleet-002'}).click();
 await page.getByRole('button',{name:'预览切换为正式运营',exact:true}).click();
 await page.locator('#inventory-purpose-confirm').waitFor();
 await page.locator('#inventory-purpose-confirm').click();
 await page.waitForFunction(()=>document.querySelector('#inventory-purpose-status').textContent.includes('用途已更新'));
 await page.locator('#inventory-purpose-dialog [data-pool-close]').click();
 await page.getByRole('button',{name:'预览切换为福利体验',exact:true}).click();
 await page.locator('#inventory-purpose-confirm').waitFor();await page.locator('#inventory-purpose-confirm').click();
 await page.waitForFunction(()=>document.querySelector('#inventory-purpose-status').textContent.includes('用途已更新'));
 await page.locator('#inventory-purpose-dialog [data-pool-close]').click();
 await page.getByRole('link',{name:'关闭账号详情',exact:true}).last().click();await page.locator('.inventory-drawer').waitFor({state:'hidden'});
 result.checks.push('purpose preview commit and restore');
 for(const width of [390,320]){await page.setViewportSize({width,height:844});await page.goto(base+'/admin/pool?view=fleet');await page.locator('.fleet-card').first().waitFor();assert(await page.evaluate(()=>document.documentElement.scrollWidth<=innerWidth+1),'overflow '+width);await page.screenshot({path:path.join(out,'fleet-'+width+'.png'),fullPage:false});await page.locator('#inventory-mobile-filter').click();await page.locator('.facet').first().locator('summary').first().click();await page.screenshot({path:path.join(out,'filters-'+width+'.png'),fullPage:true});assert(await page.evaluate(()=>document.documentElement.scrollWidth<=innerWidth+1),'filter overflow '+width);result.checks.push('responsive '+width);}
 await page.setViewportSize({width:1440,height:1000});await page.goto(base+'/admin/pool?plan=pro');await page.locator('.fleet-card').filter({has:page.locator('.seat-active')}).first().locator('.account-email').click();await page.getByRole('tab',{name:'用户与席位',exact:true}).click();await page.locator('#inventory-switch-preview').click();await page.locator('#inventory-switch-commit').waitFor();assert((await page.locator('#inventory-switch-results').innerText()).includes('原截止'));await page.locator('#inventory-switch-commit').click();await page.waitForFunction(()=>document.querySelector('#inventory-switch-results').textContent.includes('已完成换号'));const switchBatch=await page.evaluate(()=>sessionStorage.getItem('pool-switch-batch'));const verified=await page.evaluate(async id=>(await fetch('/admin/pool/switch-result?batch_id='+encodeURIComponent(id))).json(),switchBatch);assert(verified.items.every(x=>x.status==='completed'));await page.locator('#inventory-switch-close').click();result.checks.push('formal switch preview shows original expiry, confirms and reads durable completion');
 assert.deepEqual(errors,[]);result.passed=true;
 }catch(error){result.error=error.message;console.error(error.stack);process.exitCode=1;if(page)await page.screenshot({path:path.join(out,'failure.png'),fullPage:true}).catch(()=>{});}
 finally{await browser.close();fs.writeFileSync(path.join(out,'results.json'),JSON.stringify(result,null,2));console.log(JSON.stringify(result));}
})();
