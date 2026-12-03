const assert=require('node:assert/strict');
const fs=require('node:fs');
const path=require('node:path');
const os=require('node:os');
const {chromium}=require(process.env.PLAYWRIGHT_MODULE_PATH || require.resolve('playwright',{
 paths:[process.cwd(),path.join(os.homedir(),'.codex/skills/playwright-skill')],
}));
(async()=>{
 const browser=await chromium.launch({headless:true});
 try{
  const page=await browser.newPage();
  const solo=process.argv[3]==='True';
  await page.route('https://plus.chatshare.test/**',r=>r.fulfill({contentType:'text/html; charset=utf-8',body:fs.readFileSync(process.argv[2],'utf8')}));
  await page.goto('https://plus.chatshare.test/');
  for(const name of ['Projects','Health']) assert.equal(await page.getByRole('link',{name}).count(),solo?1:0);
  assert.equal(await page.getByText('Add from library',{exact:true}).isVisible(),solo);
  assert.equal(await page.getByText('More',{exact:true}).isVisible(),solo);
  for(const name of ['Billing','Set up MFA','Download apps'])assert.equal(await page.getByRole('button',{name,exact:true}).count(),0);
  for(const name of ['Upload from computer','Deep research'])assert(await page.getByRole('button',{name,exact:true}).isVisible());
  await page.getByTestId('accounts-profile-button').focus();await page.keyboard.press('Enter');
  assert.equal(await page.evaluate(()=>window.opened),solo);
  if(!solo)await page.getByRole('button',{name:'继续聊天'}).click();
  await page.evaluate(()=>{const a=document.createElement('a');a.href='/sites';a.textContent='Sites';document.body.append(a)});
  await page.waitForTimeout(50);
  assert.equal(await page.getByRole('link',{name:'Sites'}).count(),solo?1:0);
 }finally{await browser.close()}
})().catch(e=>{console.error(e);process.exit(1)});
