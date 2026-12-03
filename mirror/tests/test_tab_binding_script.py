"""Run the injected browser adapter against browser API doubles, without credentials."""
import subprocess

from mirror.tab_binding import SCRIPT


def test_browser_transport_binding_and_switch_blocking(tmp_path):
    program = r'''
const vm=require('node:vm'), assert=require('node:assert/strict');
let calls=[], alerts=[], timers=[], switched=false;
class XHR {open(method,url){this.url=url;} send(){this.sent=true;} setRequestHeader(k,v){this.headers={[k]:v};}addEventListener(){} }
const script={dataset:{binding:'old-binding',home:'https://site.test/'}};
const document={readyState:'loading',currentScript:script,hidden:false,body:{appendChild:node=>alerts.push(node)},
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


def test_probe_reports_expired_authorization_without_claiming_a_switch(tmp_path):
    import json
    program = r'''
const vm=require('node:vm'),assert=require('node:assert/strict');
let alerts=[],timers=[],reply=new Response('{}',{status:503});
class XHR {open(){}send(){}}
const document={readyState:'loading',currentScript:{dataset:{binding:'stable'}},hidden:false,
 body:{appendChild:n=>alerts.push(n)},getElementById:()=>alerts[0],
 createElement:()=>({setAttribute(){},appendChild(){},style:{}}),addEventListener(){}};
const window={addEventListener(){},fetch:async()=>reply};
const context={window,document,location:{href:'https://mirror.test/',origin:'https://mirror.test',host:'mirror.test'},
 Request,Response,Headers,DOMException,URL,XMLHttpRequest:XHR,setInterval:f=>timers.push(f)};
vm.runInNewContext(SOURCE,context);
(async()=>{
 timers[0]();await new Promise(resolve=>setImmediate(resolve));assert.equal(alerts.length,0);
 reply=new Response('{}',{status:401});
 timers[0]();await new Promise(resolve=>setImmediate(resolve));assert.equal(alerts.length,0); // unmarked upstream/proxy 401 is not proof of lease loss
 reply=new Response('{}',{status:401,headers:{'x-chatshare-denied':'1'}});
 timers[0]();await new Promise(resolve=>setImmediate(resolve));assert.equal(alerts.length,1);
 assert.match(alerts[0].textContent,/授权已失效/);
 assert.doesNotMatch(alerts[0].textContent,/已在其他页面切换/);
})().catch(e=>{console.error(e);process.exitCode=1;});
'''
    path=tmp_path/'expired.cjs';path.write_text(program.replace('SOURCE',json.dumps(SCRIPT)))
    result=subprocess.run(['node',str(path)],capture_output=True,text=True,timeout=10)
    assert result.returncode == 0,result.stderr


def test_history_cooldown_keeps_native_feedback_without_global_notice_or_replaying(tmp_path):
    import json
    program = r'''
const vm=require('node:vm'),assert=require('node:assert/strict');
let nodes=[],timers=[],calls=0,now=1000,status=429,marked=true;
class XHR {open(){}send(){}}
const document={readyState:'loading',currentScript:{dataset:{binding:'stable'}},hidden:false,
 body:{appendChild:n=>nodes.push(n)},getElementById:id=>nodes.find(n=>n.id===id),
 createElement:()=>({setAttribute(){},appendChild(){},remove(){nodes=nodes.filter(n=>n!==this)},style:{}}),addEventListener(){}};
const window={addEventListener(){},fetch:async()=>{calls++;return new Response('{}',{status,headers:marked?{'x-chatshare-history-cooldown':'1','retry-after':'14'}:{}});}};
const context={window,document,location:{href:'https://mirror.test/',origin:'https://mirror.test',host:'mirror.test'},Request,Response,Headers,DOMException,URL,XMLHttpRequest:XHR,
 Date:{now:()=>now},setInterval:f=>{timers.push(f);return timers.length},clearInterval(){}};
vm.runInNewContext(SOURCE,context);
(async()=>{
 await window.fetch('/backend-api/conversations/abc');
 assert.equal(nodes.length,0);
 assert.equal(calls,1);now+=14000;assert.equal(calls,1);
 await window.fetch('/backend-api/f/conversation',{method:'POST',body:'draft'});assert.equal(calls,2);
 status=200;await window.fetch('/backend-api/conversations/abc');assert.equal(nodes.length,0);
 status=429;marked=false;await window.fetch('/backend-api/conversations/abc');assert.equal(nodes.length,0);
})().catch(e=>{console.error(e);process.exitCode=1;});
'''
    path=tmp_path/'cooldown.cjs';path.write_text(program.replace('SOURCE',json.dumps(SCRIPT)))
    result=subprocess.run(['node',str(path)],capture_output=True,text=True,timeout=10)
    assert result.returncode == 0,result.stderr


def test_activity_cannot_extend_grant_or_trigger_idle_reclamation(tmp_path):
    import json
    program = r'''
const vm=require('node:vm'),assert=require('node:assert/strict');
let nodes=[],timers=[],events={},calls=[],now=0,idle=599,running=false,fail=false;
class XHR {open(){}send(){}}
function element(){return {style:{},setAttribute(){},appendChild(n){nodes.push(n)},addEventListener(k,f){this[k]=f},remove(){nodes=nodes.filter(n=>n!==this)}};}
const document={readyState:'loading',currentScript:{dataset:{binding:'stable'}},hidden:false,
 body:{appendChild:n=>nodes.push(n)},getElementById:id=>nodes.find(n=>n.id===id),createElement:element,
 addEventListener:(k,f)=>{(events[k]??=[]).push(f)}};
const window={addEventListener(){},fetch:async(url,opts)=>{calls.push(opts.method||'GET');
 return new Response(null,{status:fail?503:204,headers:{'x-chatshare-idle-seconds':String(idle),'x-chatshare-running':running?'1':'0'}})}};
const context={window,document,location:{href:'https://mirror.test/',origin:'https://mirror.test',host:'mirror.test'},Request,Response,Headers,DOMException,URL,XMLHttpRequest:XHR,Date:{now:()=>now},setInterval:f=>timers.push(f)};
vm.runInNewContext(SOURCE,context);
const flush=()=>new Promise(resolve=>setImmediate(resolve));
const fire=async(type,trusted=true)=>{for(const f of events[type]||[])f({type,isTrusted:trusted,buttons:0});await flush()};
(async()=>{
 timers[0]();await flush();assert(!document.getElementById('cs-idle-warning'));assert.deepEqual(calls,['GET']);
 idle=600;timers[0]();await flush();assert(!document.getElementById('cs-idle-warning'));
 const count=calls.length;
 for(const type of ['input','scroll','pointermove','keydown','wheel'])await fire(type);
 assert.equal(calls.length,count);assert(calls.every(method=>method==='GET'));
 idle=1200;timers[0]();await flush();assert(!document.getElementById('cs-idle-warning'));
})().catch(e=>{console.error(e);process.exitCode=1;});
'''
    path=tmp_path/'activity.cjs';path.write_text(program.replace('SOURCE',json.dumps(SCRIPT)))
    result=subprocess.run(['node',str(path)],capture_output=True,text=True,timeout=10)
    assert result.returncode == 0,result.stderr


def test_upload_cooldown_notice_is_separate_and_never_replays(tmp_path):
    import json
    program=r'''
const vm=require('node:vm'),assert=require('node:assert/strict');
let nodes=[],timers=[],calls=0,now=0;
class XHR{open(){}send(){}}
const document={readyState:'loading',currentScript:{dataset:{binding:'test'}},hidden:false,
 body:{appendChild:n=>nodes.push(n)},getElementById:id=>nodes.find(n=>n.id===id),
 createElement:()=>({setAttribute(){},appendChild(n){(this.children||=[]).push(n)},replaceChildren(n){this.children=[n]},remove(){nodes=nodes.filter(x=>x!==this)},style:{}}),addEventListener(){}};
const window={addEventListener(){},fetch:async()=>{calls++;return new Response('{}',{status:429,headers:{'x-chatshare-upload-state':'cooldown','retry-after':'30'}})}};
vm.runInNewContext(SOURCE,{window,document,location:{href:'https://mirror.test/',origin:'https://mirror.test',host:'mirror.test'},Request,Response,Headers,DOMException,URL,XMLHttpRequest:XHR,Date:{now:()=>now},setInterval:f=>{timers.push(f);return timers.length},clearInterval(){}});
(async()=>{await window.fetch('/backend-api/files',{method:'POST',body:'fixture'});
assert.equal(nodes[0].id,'cs-upload-status');assert.match(nodes[0].children[0].textContent,/30/);
now=31000;timers[1]();assert.equal(calls,1);assert.match(nodes[0].children[0].textContent,/手动重试/);
assert.equal(nodes.some(n=>n.id==='cs-history-cooldown'),false);
nodes[0].children[1].onclick();assert.equal(nodes.length,0);
})().catch(e=>{console.error(e);process.exitCode=1});
'''
    p=tmp_path/'upload.cjs';p.write_text(program.replace('SOURCE',json.dumps(SCRIPT)))
    r=subprocess.run(['node',str(p)],capture_output=True,text=True,timeout=10)
    assert r.returncode==0,r.stderr


def test_binding_loss_cancels_upstream_auth_navigation_without_losing_draft(tmp_path):
    import json
    program=r'''
const vm=require('node:vm'),assert=require('node:assert/strict');
let events={},alerts=[],calls=0;
class XHR {open(){}send(){}}
const document={readyState:'loading',currentScript:{dataset:{binding:'old',home:'https://site.test/app'}},hidden:false,
 body:{appendChild:n=>alerts.push(n)},getElementById:()=>alerts[0],
 createElement:()=>({setAttribute(){},appendChild(){},style:{}}),addEventListener(){}};
const window={navigation:{addEventListener:(k,f)=>events[k]=f},addEventListener(){},fetch:async()=>{calls++;return new Response('{}',{status:409,headers:{'x-chatshare-seat-changed':'1'}})}};
vm.runInNewContext(SOURCE,{window,document,location:{href:'https://mirror.test/c/own',origin:'https://mirror.test',host:'mirror.test'},Request,Response,Headers,DOMException,URL,XMLHttpRequest:XHR,setInterval(){}});
(async()=>{
 let early=false;events.navigate({cancelable:true,destination:{url:'https://mirror.test/auth/login'},preventDefault(){early=true}});assert.equal(early,false);
 await window.fetch('/backend-api/conversations');assert.equal(alerts.length,1);
 assert.equal(typeof events.navigate,'function');
 let prevented=false;events.navigate({cancelable:true,destination:{url:'https://mirror.test/auth/login?next=/c/own'},preventDefault(){prevented=true}});
 assert.equal(prevented,true);assert.equal(calls,1);
 prevented=false;events.navigate({cancelable:true,destination:{url:'https://mirror.test/api/auth/signin'},preventDefault(){prevented=true}});assert.equal(prevented,true);
 prevented=false;events.navigate({cancelable:false,destination:{url:'https://mirror.test/auth/login'},preventDefault(){prevented=true}});assert.equal(prevented,false);
 prevented=false;events.navigate({cancelable:true,destination:{url:'https://site.test/app'},preventDefault(){prevented=true}});assert.equal(prevented,false);
})().catch(e=>{console.error(e);process.exitCode=1});
'''
    path=tmp_path/'navigation.cjs';path.write_text(program.replace('SOURCE',json.dumps(SCRIPT)))
    result=subprocess.run(['node',str(path)],capture_output=True,text=True,timeout=10)
    assert result.returncode==0,result.stderr


def test_binding_loss_keeps_copyable_draft_when_upstream_unmounts_and_reloads(tmp_path):
    import json
    program=r"""
const vm=require('node:vm'),assert=require('node:assert/strict');
let events={},nodes=[],composer={textContent:'synthetic draft remains private'};
class XHR {open(){}send(){}}
const document={readyState:'loading',currentScript:{dataset:{binding:'old',home:'https://site.test/app'}},hidden:false,
 body:{appendChild:n=>nodes.push(n)},getElementById:id=>nodes.find(n=>n.id===id),
 querySelector:()=>composer,
 createElement:tag=>({tag,showModal(){this.modal=true},setAttribute(k,v){this[k]=v},appendChild(n){(this.children||=[]).push(n)},style:{}}),addEventListener(){}};
const window={navigation:{addEventListener:(k,f)=>events[k]=f},addEventListener(){},fetch:async()=>new Response('{}',{status:409,headers:{'x-chatshare-seat-changed':'1'}})};
vm.runInNewContext(SOURCE,{window,document,location:{href:'https://mirror.test/',origin:'https://mirror.test',host:'mirror.test'},Request,Response,Headers,DOMException,URL,XMLHttpRequest:XHR,setInterval(){}});
(async()=>{
 await window.fetch('/backend-api/conversations');
 composer=null;
 assert.equal(nodes[0].tag,'dialog');assert.equal(nodes[0].modal,true);
 const saved=nodes.flatMap(n=>n.children||[]).find(n=>n.tag==='textarea');
 assert(saved);assert.equal(saved.value,'synthetic draft remains private');assert.equal(saved.readOnly,true);
 let prevented=false;events.navigate({navigationType:'reload',userInitiated:false,cancelable:true,destination:{url:'https://mirror.test/'},preventDefault(){prevented=true}});assert.equal(prevented,true);
 prevented=false;events.navigate({navigationType:'push',userInitiated:true,cancelable:true,destination:{url:'https://site.test/app'},preventDefault(){prevented=true}});assert.equal(prevented,false);
})().catch(e=>{console.error(e);process.exitCode=1});
"""
    path=tmp_path/'draft.cjs';path.write_text(program.replace('SOURCE',json.dumps(SCRIPT)))
    result=subprocess.run(['node',str(path)],capture_output=True,text=True,timeout=10)
    assert result.returncode==0,result.stderr


def test_a_successful_upload_clears_the_stale_upload_warning(tmp_path):
    """A later upload that succeeds must take the cooldown/busy banner down.

    Otherwise a passenger keeps reading "retry in N seconds" after the retry has
    already worked. Ported from public mirror-mvp tab_binding.py:230-233.
    """
    import json
    program = r'''
const vm=require('node:vm'),assert=require('node:assert/strict');
let nodes=[],timers=[],replies=[];
function makeNode(){
  return {setAttribute(){},appendChild(n){this.child=n},replaceChildren(){},
          remove(){nodes=nodes.filter(n=>n!==this)},style:{}};
}
class XHR {open(){}send(){}}
const document={readyState:'loading',currentScript:{dataset:{binding:'stable'}},hidden:false,
 body:{appendChild:n=>nodes.push(n)},getElementById:id=>nodes.find(n=>n.id===id),
 createElement:makeNode,addEventListener(){}};
const window={addEventListener(){},fetch:async()=>replies.shift()};
const context={window,document,location:{href:'https://mirror.test/',origin:'https://mirror.test',host:'mirror.test'},
 Request,Response,Headers,DOMException,URL,XMLHttpRequest:XHR,
 setInterval:f=>{timers.push(f);return timers.length},clearInterval(){}};
vm.runInNewContext(SOURCE,context);
(async()=>{
 replies.push(new Response('{}',{status:429,headers:{'x-chatshare-upload-state':'cooldown','retry-after':'30'}}));
 await window.fetch('/backend-api/files/process_upload_stream',{method:'POST',body:'x'});
 assert.ok(nodes.some(n=>n.id==='cs-upload-status'),'warning was not shown');
 replies.push(new Response('{}',{status:200}));
 await window.fetch('/backend-api/files',{method:'POST',body:'y'});
 assert.ok(!nodes.some(n=>n.id==='cs-upload-status'),'stale warning survived a successful upload');
})().catch(e=>{console.error(e);process.exitCode=1;});
'''
    path=tmp_path/'upload_clear.cjs'
    path.write_text(program.replace('SOURCE',json.dumps(SCRIPT)))
    result=subprocess.run(['node',str(path)],capture_output=True,text=True,timeout=10)
    assert result.returncode == 0, result.stderr
