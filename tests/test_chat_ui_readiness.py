"""Browser regression for sending before official model initialization finishes."""
import json
from pathlib import Path
import shutil
import subprocess

import pytest

from gateway.chat_ui_policy import inject_chat_ui_policy


FRONTEND = '''<!doctype html><html><head><meta charset="utf-8"></head><body>
<form id="composer"><textarea id="prompt-textarea"></textarea>
<button type="submit" id="composer-submit-button" data-testid="send-button">Send</button></form>
<button id="unrelated">Unrelated</button>
<script>
window.sent=[]; window.unrelated=0; window.model='old-default';
document.querySelector('#composer').addEventListener('submit', e=>{
 e.preventDefault(); sent.push(model); document.querySelector('textarea').value='';
});
document.querySelector('textarea').addEventListener('keydown', e=>{
 if(e.key==='Enter' && !e.shiftKey && !e.isComposing){e.preventDefault();document.querySelector('form').requestSubmit();}
});
document.querySelector('#unrelated').onclick=()=>unrelated++;
window.loadPart=async part=>{
 const controller=new AbortController();
 try { const response=await fetch('/backend-api/'+part,{signal:controller.signal,...(part==='conversation/init'?{method:'POST',headers:{'content-type':'application/json'},body:JSON.stringify({conversation_id:null})}:{})}); const body=await response.json();
 if(window.abortAfterRead)controller.abort();
 if(response.ok && part==='conversation/init') window.model=body.default_model_slug;
 } catch(_) {}
};
</script></body></html>'''

BROWSER = r'''
const fs=require('fs'),path=require('path'),os=require('os'),assert=require('node:assert/strict');
let pw;
for (const root of [process.env.PLAYWRIGHT_MODULE_PATH,process.cwd(),path.join(os.homedir(),'.codex/skills/playwright-skill')].filter(Boolean)) {
 try {pw=require(require.resolve('playwright',{paths:[root]}));break;}catch(_){}
 try {pw=require(root);if(pw.chromium)break;}catch(_){}
}
(async()=>{
 const browser=await pw.chromium.launch({headless:false});
 try {
 const page=await browser.newPage();page.setDefaultTimeout(2500);const errors=[];
 page.on('pageerror',e=>errors.push(e.message));
 await page.route('http://chatshare-init.test/',r=>r.fulfill({contentType:'text/html',body:fs.readFileSync(process.argv[1],'utf8')}));
 const mode=process.argv[2];let fail=mode==='failure'||mode==='unauthorized';const calls=[];
 await page.route('**/backend-api/**',r=>{
  const path=new URL(r.request().url()).pathname;
  calls.push({path,method:r.request().method(),body:r.request().postData()});
  if(path.endsWith('/f/conversation'))return r.fulfill({status:502,json:{detail:'failed'}});
  if(mode==='network' && path.endsWith('/models') && calls.filter(x=>x.path===path).length===1)return r.abort('connectionreset');
  const transient=mode==='transient-init'?'/conversation/init':mode==='transient-models'?'/models':null;
  if(fail || (transient && path.endsWith(transient) && calls.filter(x=>x.path===path).length===1))
   return r.fulfill({status:mode==='unauthorized'?401:502,json:{detail:'Upstream request failed'}});
  const init=new URL(r.request().url()).pathname.endsWith('/init');
  return r.fulfill({json:init?{default_model_slug:'chat-current'}:{models:[{slug:'chat-current',is_work_mode_model:false}]}});
 });
 await page.goto('http://chatshare-init.test/');
 if(mode==='abort-after-read')await page.evaluate(()=>window.abortAfterRead=true);
 const editor=page.locator('textarea');await editor.fill('保留草稿');
 await page.locator('#unrelated').click();assert.equal(await page.evaluate(()=>unrelated),1);
 await page.locator('#composer-submit-button').click();
 await editor.press('Enter');
 await page.evaluate(()=>document.querySelector('form').requestSubmit());
 assert.deepEqual(await page.evaluate(()=>sent),[],'Early submissions reached the application');
 assert.equal(await editor.inputValue(),'保留草稿');
 await page.getByRole('status').filter({hasText:/准备/}).waitFor();
 // Shift+Enter and IME composition must not be swallowed by the readiness gate.
 assert.equal(await editor.evaluate(e=>e.dispatchEvent(new KeyboardEvent('keydown',{key:'Enter',shiftKey:true,bubbles:true,cancelable:true}))),true);
 assert.equal(await editor.evaluate(e=>e.dispatchEvent(new KeyboardEvent('keydown',{key:'Enter',isComposing:true,bubbles:true,cancelable:true}))),true);
 if(fail){
  await page.evaluate(()=>loadPart('models'));
  await page.getByRole('status').filter({hasText:/刷新/}).waitFor();
  await page.locator('#composer-submit-button').click();assert.deepEqual(await page.evaluate(()=>sent),[]);
  assert.equal(calls.filter(x=>x.path==='/backend-api/models').length,mode==='unauthorized'?1:3);
  fail=false;
 }
 const parts=mode==='reverse'?['conversation/init','models']:['models','conversation/init'];
 await page.evaluate(part=>loadPart(part),parts[0]);
 await page.locator('#composer-submit-button').click();assert.deepEqual(await page.evaluate(()=>sent),[]);
 await page.evaluate(part=>loadPart(part),parts[1]);
 await page.getByRole('status').filter({hasText:/就绪/}).waitFor();
 assert.equal(await editor.inputValue(),'保留草稿');
 if(mode==='keyboard')await editor.press('Enter');else await page.locator('#composer-submit-button').click();
 assert.deepEqual(await page.evaluate(()=>sent),['chat-current']);
 assert.equal(await editor.inputValue(),'');
 assert.deepEqual(errors,[]);
 if(mode.startsWith('transient-')){
  const path=mode==='transient-init'?'/backend-api/conversation/init':'/backend-api/models';
  const attempts=calls.filter(x=>x.path===path);assert.equal(attempts.length,2);
  assert.deepEqual(attempts[0],attempts[1],'Initialization replay changed method/body');
 }
 await page.evaluate(()=>fetch('/backend-api/f/conversation',{method:'POST',body:'{}'}));
 assert.equal(calls.filter(x=>x.path.endsWith('/f/conversation')).length,1,'A message must never be replayed');
 console.log('PASS');
 }finally{await browser.close();}
})().catch(e=>{console.error(e.stack);process.exitCode=1;});
'''


@pytest.mark.parametrize('mode', ['click', 'keyboard', 'reverse', 'failure', 'abort-after-read', 'transient-init', 'transient-models', 'network', 'unauthorized'])
def test_composer_waits_for_current_models_without_consuming_draft(tmp_path, mode):
    document = tmp_path / 'page.html'
    document.write_text(inject_chat_ui_policy(FRONTEND), encoding='utf-8')
    node = shutil.which('node')
    assert node, 'Browser regression requires Node.js'
    result = subprocess.run([node, '-e', BROWSER, str(document), mode],
                            capture_output=True, text=True, timeout=25)
    assert result.returncode == 0, result.stdout + result.stderr
    assert 'PASS' in result.stdout
