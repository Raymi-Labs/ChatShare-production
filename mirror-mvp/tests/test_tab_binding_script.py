"""Run the injected browser adapter against browser API doubles, without credentials."""
import subprocess
from mirror.tab_binding import SCRIPT


def test_browser_transport_binding_and_switch_blocking(tmp_path):
    program = r'''
const vm=require('node:vm'), assert=require('node:assert/strict');
let calls=[], alerts=[], timers=[], switched=false;
class XHR {open(method,url){this.url=url;} send(){this.sent=true;} setRequestHeader(k,v){this.headers={[k]:v};}addEventListener(){} }
const script={dataset:{binding:'old-binding',home:'https://site.test/'}};
const document={currentScript:script,hidden:false,body:{appendChild:node=>alerts.push(node)},
 getElementById:()=>alerts[0],createElement:()=>({setAttribute(){},appendChild(node){this.child=node;},style:{}}),addEventListener(){}};
class WS {constructor(url,protocols){this.url=url;this.protocols=protocols;}}
const window={WebSocket:WS,addEventListener(){},fetch:async(input,opts)=>{calls.push({input,opts});return new Response('{}',{status:switched?409:200,headers:switched?{'x-chatshare-seat-changed':'1'}:{}});}};
const context={window,document,location:{href:'https://mirror.test/',origin:'https://mirror.test',host:'mirror.test'},
 Request,Response,Headers,DOMException,URL,XMLHttpRequest:XHR,setInterval:f=>timers.push(f)};
vm.runInNewContext(SOURCE,context);
(async()=>{
 await window.fetch('/backend-api/conversations');
 assert.equal(calls[0].opts.headers.get('x-chatshare-binding'),'old-binding');
 const req=new Request('https://mirror.test/backend-api/f/conversation',{method:'POST',body:'draft',headers:{'custom':'yes'}});
 await window.fetch(req);assert.equal(calls[1].input,req);assert.equal(calls[1].opts.headers.get('custom'),'yes');
 await window.fetch('https://external.test/signed-upload');assert.equal(calls[2].opts,undefined);
 const xhr=new XHR();xhr.open('POST','/upload');xhr.send();assert.equal(xhr.headers['x-chatshare-binding'],'old-binding');
 const foreign=new XHR();foreign.open('GET','https://sandbox.test/app');foreign.send();assert.equal(foreign.headers,undefined);
 const ws=new window.WebSocket('wss://mirror.test/p1/ws/test',['test']);assert.equal(new URL(ws.url).searchParams.get('__cs_binding'),'old-binding');assert.deepEqual(ws.protocols,['test']);
 const external=new window.WebSocket('wss://external.test/ws');assert.equal(external.url,'wss://external.test/ws');
 switched=true;
 await window.fetch('/backend-api/conversations');
 assert.equal(alerts.length,1);assert.equal(alerts[0].child.href,'https://site.test/');const count=calls.length;
 await assert.rejects(window.fetch('/backend-api/f/conversation',{method:'POST',body:'draft'}), /席位/);
 assert.equal(calls.length,count);
 const blocked=new XHR();blocked.open('POST','/upload');assert.throws(()=>blocked.send(), /席位/);
 assert.equal(blocked.sent,undefined);assert.throws(()=>new window.WebSocket('wss://mirror.test/p1/ws/test'), /席位/);
 assert.equal(xhr.sent,true); // Previously started upload was not cancelled.
})().catch(e=>{console.error(e);process.exitCode=1;});
'''
    import json
    program = program.replace('SOURCE', json.dumps(SCRIPT))
    path=tmp_path/'adapter.cjs';path.write_text(program)
    result=subprocess.run(['node',str(path)],capture_output=True,text=True,timeout=10)
    assert result.returncode == 0, result.stderr
