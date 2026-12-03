"""Exercise the actual pre-render fetch guard and stream observer together."""
import json
import subprocess
from pathlib import Path


def test_completed_history_never_regresses_before_native_install(tmp_path):
    root = Path(__file__).parents[1] / 'mirror'
    source = (root / 'task_status.js').read_text() + '\n' + (root / 'history_guard.js').read_text()
    script = r'''
const vm=require('node:vm'),assert=require('node:assert/strict');
let now=100000;
const context={expected:'b',blocked:false,nativeHistory:false,Date:{now:()=>now},structuredClone,Response,Headers,ReadableStream,TextDecoder,URL,
 location:{href:'https://mirror.test/c/c'},document:{querySelector:()=>null,querySelectorAll:()=>[],getElementById:()=>null},
 sessionStorage:{getItem:()=>null,setItem(){}},inspect(){},originalFetch:async()=>new Response('{}')};
vm.createContext(context);vm.runInContext(SOURCE,context);const run=s=>vm.runInContext(s,context);
run("currentTurn={id:'t',conversation:'c',messageIds:['a']};nativeTurnQuery=()=>null");
const final={id:'a',author:{role:'assistant'},status:'finished_successfully',end_turn:true,update_time:200,content:{content_type:'text',parts:['new']}};
const old={...final,status:'in_progress',end_turn:false,update_time:100,content:{content_type:'reasoning_recap'}};
context.final=final;context.old={conversation_id:'c',current_node:'a',mapping:{a:{id:'a',parent:'p',message:old}}};
run('rememberCompleted(final,"p")');
assert.equal(run('guardHistoryData(old,"c").mapping.a.message.status'),'finished_successfully');
context.flat={conversation_id:'c',current_node:'a',messages:[{...context.old.mapping.a.message,metadata:{parent_id:'p'}}]};
assert.equal(run('guardHistoryData(flat,"c").messages[0].status'),'finished_successfully','flat wire schema protected before native conversion');
assert.equal(run('guardHistoryData({...flat,sectioned_conversation:{}},"c").messages[0].status'),'in_progress','unknown section projection untouched');
assert.equal(run('guardHistoryData({...flat,messages:[]},"c").messages.length'),0,'flat deletion not resurrected');
assert.equal(run('guardHistoryData({...flat,messages:[{...flat.messages[0],metadata:{parent_id:"other"}}]},"c").messages[0].status'),'in_progress','flat branch preserved');
assert.equal(run('guardHistoryData(old,"other")'),context.old,'no cross conversation');
assert.equal(run('guardHistoryData({...old,mapping:{}},"c").mapping.a'),undefined,'never resurrect deleted node');
assert.equal(run('guardHistoryData({...old,mapping:{a:{...old.mapping.a,parent:"different"}}},"c").mapping.a.message.status'),'in_progress','branch parent preserved');
assert.equal(run('guardHistoryData({...old,mapping:{a:{...old.mapping.a,message:{...old.mapping.a.message,update_time:300}}}},"c").mapping.a.message.status'),'in_progress','newer authoritative update allowed');
run('blocked=true');assert.equal(run('guardHistoryData(old,"c")'),context.old);run('blocked=false');
now+=600001;assert.equal(run('guardHistoryData(old,"c")'),context.old,'evidence expires');now=100000;
(async()=>{
 run('rememberCompleted(final,"p")');context.response=new Response(JSON.stringify(context.old),{headers:{'content-type':'application/json','content-length':'1'}});
 const wrapped=await run('guardHistoryResponse(response,"/backend-api/conversation/c","GET")');
 assert.equal((await wrapped.json()).mapping.a.message.status,'finished_successfully');assert.equal(wrapped.headers.get('content-length'),null);
 context.response=new Response('{}',{status:403,headers:{'content-type':'application/json'}});
 assert.equal(await run('guardHistoryResponse(response,"/backend-api/conversation/c","GET")'),context.response,'auth error unmodified');
 // Full and delta frames use real stream observation, not direct remember calls.
 run('completedHistory.clear();currentTurn=null');
 const wire=v=>'data: '+JSON.stringify(v)+'\n\n';
 context.response=new Response(wire({p:'',o:'add',v:{conversation_id:'c',message:{...final,status:'in_progress',end_turn:false}}})+
 wire({p:'',o:'patch',v:[{p:'/message/status',o:'replace',v:'finished_successfully'},{p:'/message/end_turn',o:'replace',v:true}]})+'data: [DONE]\n\n',
 {headers:{'x-chatshare-task-id':'t'}});
 await (run('watchTurn(response,"/backend-api/f/conversation")')).text();
 assert.equal(run('guardHistoryData(old,"c").mapping.a.message.status'),'finished_successfully','delta final retained');
 assert(run('completedHistory.size<=64'));
 console.log('PASS');
})().catch(e=>{console.error(e);process.exitCode=1});
'''.replace('SOURCE', json.dumps(source))
    path = tmp_path / 'guard.cjs'
    path.write_text(script)
    result = subprocess.run(['node', str(path)], capture_output=True, text=True, timeout=15)
    assert result.returncode == 0, result.stderr
