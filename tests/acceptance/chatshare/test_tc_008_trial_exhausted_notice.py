"""TC-008/017: explain the observed trial-denial 402 without hijacking fetch.

The real mirror renderer injects production policy into a synthetic upstream
shell. Local Chromium then receives actual HTTP Responses from an isolated
loopback server. No fixture implements the notice, rewrites responses or fakes
quota settlement. The exact denial was observed after three real settled turns;
this suite proves its UI companion, not the accounting or upstream execution.

The configured website origin is existing utils.configs state, not a new
injection signature. Inline Node is written only to pytest's temporary folder.
"""
import shutil
import subprocess

from fastapi import FastAPI
from fastapi.responses import HTMLResponse
from fastapi.testclient import TestClient
import pytest

from gateway import chatgpt
from utils import configs, globals as runtime

WEBSITE = 'https://portal.example.test:9443'
FRONTEND = '''<!doctype html><html><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Observed trial denial shell</title>
<script type="application/json" id="client-bootstrap">
{"authStatus":"logged_in","session":{},"user":{}}</script>
</head><body>
<div role="radiogroup" aria-label="Chat mode">
<button role="radio" aria-checked="true">Chat</button>
<button role="radio" aria-checked="false">Work</button></div>
<h1>Chat</h1><textarea aria-label="Message"></textarea>
<button id="send">发送测试</button><output id="third-result"></output>
<script>
window.applicationReady = true;
window.inspectResponse = async function(inputKind, path, method='POST') {
  const init = {method, headers:{'X-Observed-Request':'preserve-me'}};
  if (method === 'POST') init.body = JSON.stringify({action:'next', message:'synthetic'});
  const input = inputKind === 'request' ? new Request(new URL(path,location.href),init)
    : inputKind === 'url' ? new URL(path,location.href) : path;
  const response = await fetch(input, inputKind === 'request' ? undefined : init);
  const result = {status:response.status, ok:response.ok,
    sameResponse:window.nativeResponses.has(response), bodyUsedBefore:response.bodyUsed,
    marker:response.headers.get('X-Response-Marker'), contentType:response.headers.get('Content-Type')};
  result.body = await response.text();
  return result;
};
window.startThird = function() {
  window.thirdDone=false; window.thirdText=''; window.thirdError=null;
  window.thirdTask=(async()=>{
    const response=await fetch('/backend-api/f/conversation', {method:'POST',headers:{'X-Third':'yes'},body:'third'});
    window.thirdOriginal=window.nativeResponses.has(response) && !response.bodyUsed;
    const reader=response.body.getReader(), decoder=new TextDecoder();
    while(true){const part=await reader.read();if(part.done)break;window.thirdText+=decoder.decode(part.value);}
    document.getElementById('third-result').textContent=window.thirdText;
    window.thirdDone=true;
  })().catch(error=>{window.thirdError=error.message;});
};
</script></body></html>'''


@pytest.fixture
def rendered_mirror(monkeypatch):
    async def resolve(_token):
        return 'synthetic-trial-account'

    async def verify(_token):
        return 'synthetic-access-token'

    async def frontend(_token, _access, _fingerprint):
        return FRONTEND

    monkeypatch.setattr(configs, 'chat_website_origin', WEBSITE)
    monkeypatch.setattr(chatgpt, '_entitled', lambda _seed: True)
    monkeypatch.setattr(chatgpt, 'get_real_req_token', resolve)
    monkeypatch.setattr(chatgpt, 'verify_token', verify)
    monkeypatch.setattr(chatgpt, 'get_fp', lambda _token: {})
    monkeypatch.setattr(chatgpt, 'build_session', lambda _token: {
        'user':{'id':'synthetic-user'}, 'account':{'id':'synthetic-account','planType':'plus'},
    })
    monkeypatch.setattr(chatgpt, 'get_frontend_template', frontend)
    monkeypatch.setattr(chatgpt, 'get_cached_frontend', lambda *_args: None)
    monkeypatch.setattr(chatgpt, 'resolve_seed_token', lambda _request: 'synthetic-seed')
    monkeypatch.setattr(runtime, 'seed_map', {'synthetic-seed':{'conversations':[]}})
    local_app = FastAPI()
    local_app.add_api_route('/', chatgpt.chatgpt_html, methods=['GET'], response_class=HTMLResponse)
    response = TestClient(local_app).get('/?token=synthetic-seed')
    assert response.status_code == 200 and 'localStorage.clear()' in response.text
    return response.text


BROWSER = r'''
const assert=require('node:assert/strict'),fs=require('node:fs'),path=require('node:path');
const os=require('node:os'),http=require('node:http');
function playwright(){
  if(process.env.PLAYWRIGHT_MODULE_PATH){try{return require(process.env.PLAYWRIGHT_MODULE_PATH)}catch{}}
  for(const root of [process.cwd(),process.env.PLAYWRIGHT_MODULE_PATH,path.join(os.homedir(),'.codex','skills','playwright-skill')].filter(Boolean)){
    try{return require(require.resolve('playwright',{paths:[root]}))}catch{}
  }
  throw Error('Playwright unavailable; missing browser runtime is not a pass');
}
const [documentPath,scenario,endpoint,inputKind,widthArg,website]=process.argv.slice(2);
const denial=JSON.stringify({detail:'Trial unavailable; choose a subscription'});
const sseFirst='data: {"message":{"content":"third starts"}}\n\n';
const sseLast='data: {"message":{"content":"third completed"}}\n\ndata: [DONE]\n\n';
const observed=[];let pendingThird=null;
let responseSpec={status:402,body:denial,contentType:'application/json'};
const server=http.createServer((req,res)=>{
  if(req.url==='/'&&req.method==='GET'){res.writeHead(200,{'Content-Type':'text/html'});return res.end(fs.readFileSync(documentPath));}
  let body='';req.on('data',chunk=>body+=chunk);req.on('end',()=>{
    observed.push({path:req.url,method:req.method,header:req.headers['x-observed-request'],body});
    if(req.headers['x-third']==='yes'){
      res.writeHead(200,{'Content-Type':'text/event-stream','Cache-Control':'no-store','X-Response-Marker':'original'});
      res.write(sseFirst);pendingThird=res;return;
    }
    res.writeHead(responseSpec.status,{'Content-Type':responseSpec.contentType,'X-Response-Marker':'original'});
    if(scenario==='abort'){
      // Native fetch resolves on headers. The official client can abort before
      // the denial JSON arrives, including any asynchronous response.clone().
      res.flushHeaders();setTimeout(()=>res.end(responseSpec.body),250);return;
    }
    res.end(responseSpec.body);
  });
});
(async()=>{
  await new Promise(resolve=>server.listen(0,'127.0.0.1',resolve));
  const browser=await playwright().chromium.launch({headless:true,args:['--no-proxy-server']});
  try{
    const width=Number(widthArg),page=await browser.newPage({viewport:{width,height:width===390?844:900}});
    page.setDefaultTimeout(1800);
    const errors=[];page.on('pageerror',error=>errors.push(error.message));
    // Observe native Response identity before production injection; never change
    // the request, status, headers, bytes or response object.
    await page.addInitScript(()=>{const native=window.fetch;window.nativeResponses=new WeakSet();
      window.fetch=async function(...args){const response=await Reflect.apply(native,this,args);window.nativeResponses.add(response);return response;};});
    await page.goto('http://127.0.0.1:'+server.address().port+'/');
    await page.getByRole('textbox',{name:'Message'}).fill('保留尚未发送的草稿');
    const notice=page.getByText(/(?:试用|体验).{0,30}(?:已用尽|用完|耗尽|不可继续|已结束|无法继续|暂不可用)/).first();
    const request=async(kind,url,method='POST')=>page.evaluate(({kind,url,method})=>window.inspectResponse(kind,url,method),{kind,url,method});
    function original(result,status,body,contentType='application/json'){
      assert.equal(result.status,status);assert.equal(result.ok,status>=200&&status<300);
      assert.equal(result.sameResponse,true,'Do not replace the Response returned to the official app');
      assert.equal(result.bodyUsedBefore,false,'Do not consume the official response body');
      assert.equal(result.marker,'original');assert.equal(result.contentType,contentType);assert.equal(result.body,body);
    }
    if(scenario==='exhausted'){
      original(await request(inputKind,endpoint),402,denial);
      assert.equal(observed.length,1,'No automatic replay of a denied generation');
      assert.equal(observed[0].method,'POST');assert.equal(observed[0].header,'preserve-me');
      assert.equal(observed[0].body,JSON.stringify({action:'next',message:'synthetic'}));
      await notice.waitFor({state:'visible'});
      const purchase=page.getByRole('link',{name:/(?:购买|选购|查看).{0,8}套餐|前往官网/});
      assert.equal(await purchase.count(),1,'Exactly one actionable subscription entry');
      assert.equal(await purchase.getAttribute('href'),website+'/store','Use the configured website, never the Chat subdomain /store');
      for(const control of [purchase,page.getByRole('button',{name:/(?:返回|继续|关闭|知道|取消)/}).last()]){
        const box=await control.boundingBox();assert(box&&box.width>=44&&box.height>=44,'Notice actions must be usable on desktop and mobile');
        assert(box.x>=0&&box.y>=0&&box.x+box.width<=width&&box.y+box.height<=(width===390?844:900),'Action must be inside viewport');
        assert(await control.evaluate(el=>{const r=el.getBoundingClientRect();return el.contains(document.elementFromPoint(r.x+r.width/2,r.y+r.height/2));}),'Notice action is obscured');
      }
      original(await request(inputKind,endpoint),402,denial);
      assert.equal(await purchase.count(),1,'Repeated denials must not stack notices or links');
      await page.getByRole('button',{name:/(?:返回|继续|关闭|知道|取消)/}).last().click();
      assert.equal(await notice.isVisible(),false,'The notice must be dismissible');
      await page.getByRole('textbox',{name:'Message'}).press('End');await page.keyboard.type('，仍可编辑');
      assert.equal(await page.getByRole('textbox',{name:'Message'}).inputValue(),'保留尚未发送的草稿，仍可编辑');
    }else if(scenario==='abort'){
      const result=await page.evaluate(async endpoint=>{
        const controller=new AbortController();
        const response=await fetch(endpoint,{method:'POST',signal:controller.signal,
          headers:{'X-Observed-Request':'preserve-me'},
          body:JSON.stringify({action:'next',message:'synthetic'})});
        const state={status:response.status,ok:response.ok,
          sameResponse:window.nativeResponses.has(response),bodyUsedBefore:response.bodyUsed,
          marker:response.headers.get('X-Response-Marker'),contentType:response.headers.get('Content-Type')};
        // This is the actual upstream-app behavior: abort synchronously as soon
        // as the original non-2xx Response has reached its caller.
        controller.abort();
        try{await response.text();state.bodyOutcome='resolved'}
        catch(error){state.bodyOutcome=error.name}
        return state;
      },endpoint);
      assert.deepEqual(result,{status:402,ok:false,sameResponse:true,bodyUsedBefore:false,
        marker:'original',contentType:'application/json',bodyOutcome:'AbortError'},
        'Keep the native Response identity, metadata and official abort rejection semantics');
      assert.equal(observed.length,1,'Aborted denied generation must not be replayed');
      assert.deepEqual(observed[0],{path:endpoint,method:'POST',header:'preserve-me',
        body:JSON.stringify({action:'next',message:'synthetic'})});
      await notice.waitFor({state:'visible'});
      const purchase=page.getByRole('link',{name:/(?:购买|选购|查看).{0,8}套餐|前往官网/});
      assert.equal(await purchase.count(),1,'Aborting the official body cannot erase the trial notice');
      assert.equal(await purchase.getAttribute('href'),website+'/store');
      assert.equal(await page.getByRole('textbox',{name:'Message'}).inputValue(),'保留尚未发送的草稿');
      assert.equal(observed.length,1,'Rendering the notice must not issue another request');
    }else if(scenario==='scope'){
      for(const [url,method] of [['/backend-api/me','POST'],['/backend-api/f/conversation/prepare','POST'],['/backend-alt/conversation/unrelated','POST'],['/backend-api/f/conversation','GET']]){
        original(await request('request',url,method),402,denial);
        assert.equal(await notice.isVisible(),false,'Unrelated paths/methods must not show trial advice');
      }
      for(const [status,body] of [[402,JSON.stringify({detail:'Unrelated payment problem'})],[402,'not-json'],[503,denial]]){
        responseSpec={status,body,contentType:'application/json'};
        original(await request('string','/backend-api/f/conversation'),status,body);
        assert.equal(await notice.isVisible(),false,'Only the known trial denial may trigger the notice');
      }
    }else if(scenario==='inflight'){
      await page.evaluate(()=>window.startThird());
      await page.waitForFunction(()=>window.thirdText.includes('third starts'));
      assert.equal(await notice.isVisible(),false,'Successful in-flight response must not be blocked');
      assert(pendingThird,'The real HTTP stream must still be in flight');
      original(await request('request','/backend-alt/f/conversation'),402,denial);
      pendingThird.end(sseLast);pendingThird=null;
      await page.waitForFunction(()=>window.thirdDone||window.thirdError);
      const third=await page.evaluate(()=>({text:thirdText,error:thirdError,original:thirdOriginal,done:thirdDone}));
      assert.deepEqual(third,{text:sseFirst+sseLast,error:null,original:true,done:true},'A denied fourth request must not interrupt or alter the third result');
      assert.equal(observed.length,2,'The UI must not replay or create another generation');
    }else if(scenario==='work'){
      await page.getByRole('radio',{name:'Work',exact:true}).click();
      await page.getByText(/Work.{0,24}(?:不可用|暂不支持|无法使用)/).first().waitFor({state:'visible'});
      await page.getByRole('button',{name:/(?:返回|继续|使用).{0,6}(?:Chat|聊天)/}).click();
      assert.equal(await page.getByRole('textbox',{name:'Message'}).inputValue(),'保留尚未发送的草稿');
      assert.equal(observed.length,0,'Work notice must not make network requests');
    }else throw Error('Unknown scenario');
    assert(await page.evaluate(()=>document.documentElement.scrollWidth<=innerWidth),'No horizontal page overflow');
    assert.deepEqual(errors,[],'No policy or upstream shell JavaScript errors');
    console.log(JSON.stringify({scenario,result:'passed',requests:observed.length,pageErrors:errors}));
  }finally{
    if(pendingThird)pendingThird.end();
    await browser.close();server.closeAllConnections();await new Promise(resolve=>server.close(resolve));
  }
})().catch(error=>{server.closeAllConnections();server.close();console.error(error.stack);process.exitCode=1;});
'''


@pytest.mark.parametrize('scenario,endpoint,input_kind,width', [
    ('exhausted', '/backend-api/f/conversation?turn=4', 'string', 1440),
    ('exhausted', '/backend-alt/f/conversation', 'request', 390),
    ('exhausted', '/backend-api/conversation', 'request', 1440),
    ('exhausted', '/backend-alt/conversation', 'url', 390),
    ('abort', '/backend-api/f/conversation?turn=4', 'string', 1440),
    ('abort', '/backend-alt/f/conversation', 'string', 390),
    ('scope', '', '', 1440),
    ('inflight', '', '', 390),
    ('work', '', '', 1440),
])
def test_trial_denial_notice_preserves_official_responses_and_inflight_work(
        rendered_mirror, tmp_path, scenario, endpoint, input_kind, width):
    document = tmp_path / 'rendered-mirror.html'
    document.write_text(rendered_mirror, encoding='utf-8')
    runner = tmp_path / 'trial-notice-browser.cjs'
    runner.write_text(BROWSER, encoding='utf-8')
    node = shutil.which('node')
    assert node, 'TC-008 UI proof requires Node.js; missing runtime is not a pass'
    result = subprocess.run([node, str(runner), str(document), scenario, endpoint,
                             input_kind, str(width), WEBSITE],
                            capture_output=True, text=True, timeout=35)
    assert result.returncode == 0, result.stdout + result.stderr
    assert '"result":"passed"' in result.stdout
