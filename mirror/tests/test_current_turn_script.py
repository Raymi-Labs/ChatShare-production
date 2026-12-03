"""Browser adapter preserves bytes/backpressure and never replays generation."""
import json
import subprocess
from pathlib import Path


def test_current_turn_passthrough_disconnect_and_local_status(tmp_path):
    source=Path(__file__).parents[1].joinpath('mirror/task_status.js').read_text()
    program=r'''
const vm=require('node:vm'),assert=require('node:assert/strict');
let calls=[],nodes=new Map(),clock=100000;
const document={body:{appendChild:n=>nodes.set(n.id,n)},getElementById:id=>nodes.get(id),createElement:()=>({setAttribute(){},style:{},appendChild(){},replaceChildren(){},remove(){nodes.delete(this.id)}})};
const context={expected:'binding',header:'x-chatshare-binding',check:'/__chatshare/tab-binding',blocked:false,nativeHistory:false,document,location:{href:'https://mirror.test/c/c'},ReadableStream,TextDecoder,Response,URL,Date:{now:()=>clock},inspect(){},sessionStorage:{getItem(){return null},setItem(){}},originalFetch:async(url,opts)=>{calls.push({url,opts});return new Response(JSON.stringify({state:'completed',conversation:'c'}),{status:200})}};
vm.createContext(context);vm.runInContext(SOURCE,context);
(async()=>{
 const raw='data: {"text":"思考与工具"}\n\ndata: [DONE]\n\n';
 context.r=new Response(raw,{headers:{'x-chatshare-task-id':'one'}});
 const wrapped=vm.runInContext("watchTurn(r,'/backend-api/f/conversation')",context);
 assert.equal(await wrapped.text(),raw);await new Promise(r=>setTimeout(r,0));
 assert.equal(calls.length,1);assert.ok(calls[0].url.includes('task_id=one'));
 assert.equal(nodes.has('cs-current-turn'),false,'normal DONE must not show interruption');
 clock+=11000;let count=0;
 context.r=new Response(new ReadableStream({pull(c){if(!count++)c.enqueue(new TextEncoder().encode('data: {"text":"partial"}\n\n'));else c.error(new Error('synthetic reset'));}}),{headers:{'x-chatshare-task-id':'two'}});
 const broken=vm.runInContext("watchTurn(r,'/backend-api/f/conversation')",context);
 await assert.rejects(()=>broken.text(),/synthetic reset/);await new Promise(r=>setTimeout(r,0));
 assert.equal(nodes.has('cs-current-turn'),false,'short disconnect stays silent');
 assert.equal(calls.length,2);assert.ok(calls.every(x=>x.url.startsWith('/__chatshare/tab-binding?task_id=')));
 vm.runInContext('pollTurn()',context);assert.equal(calls.length,2);
 console.log('PASS');
})().catch(e=>{console.error(e);process.exitCode=1});
'''.replace('SOURCE',json.dumps(source))
    path=tmp_path/'turn.cjs';path.write_text(program)
    result=subprocess.run(['node',str(path)],capture_output=True,text=True,timeout=15)
    assert result.returncode==0,result.stderr
