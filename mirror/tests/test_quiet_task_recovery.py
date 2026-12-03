"""Observable quiet-recovery contract, with synthetic DOM and transport only."""
import json
import subprocess
from pathlib import Path


def test_quiet_recovery_contract(tmp_path):
    source = Path(__file__).parents[1].joinpath('mirror/task_status.js').read_text()
    program = r'''
const vm=require('node:vm'),assert=require('node:assert/strict');
let now=100000,nodes=new Map(),calls=[],native=false,complete=false;
function element(){return {style:{},children:[],setAttribute(){},appendChild(n){this.children.push(n);if(n.id)nodes.set(n.id,n)},replaceChildren(...n){this.children=n},remove(){nodes.delete(this.id)},querySelector(){return native?{}:null},querySelectorAll(){return []},getAttribute(k){return k==='data-talvt-turn-state'?(complete?'complete':'interrupted'):null},closest(){return this},getClientRects(){return [1]}}}
const reply=element();let ids=['a'];
const document={body:element(),getElementById:id=>nodes.get(id),createElement:element,querySelector:()=>null,querySelectorAll:()=>ids.map(id=>Object.assign(reply,{getAttribute:k=>k==='data-message-id'?id:k==='data-chatgpt-search-message-ids'?id:k==='data-talvt-turn-state'?(complete?'complete':'interrupted'):null})),addEventListener(){}};
const location={href:'https://mirror.test/c/c'};
const context={expected:'binding',header:'x-chatshare-binding',check:'/__chatshare/tab-binding',blocked:false,nativeHistory:false,document,location,ReadableStream,TextDecoder,Response,URL,Date:{now:()=>now},inspect(){},sessionStorage:{getItem(){return null},setItem(){}},originalFetch:async(url)=>{calls.push(url);return new Response(JSON.stringify({state:'checking',conversation:'c'}))}};
vm.createContext(context);vm.runInContext(SOURCE,context);
const run=s=>vm.runInContext(s,context);
const setTurn=()=>run("currentTurn={id:'task',conversation:'c',messageIds:['a'],uncertain:true,failedAt:100000,state:'checking',checkedAt:0}");
setTurn();run("showTurn('checking','c')");assert(!nodes.has('cs-current-turn'),'short gap silent');
now+=30001;run("showTurn('checking','c')");assert(nodes.has('cs-current-turn'),'persistent failure inline');
assert.equal(reply.children.at(-1).id,'cs-current-turn','under exact response');
assert(!nodes.get('cs-current-turn').style.cssText.includes('fixed'));
assert.equal(nodes.get('cs-current-turn').children[0].textContent,'暂时无法更新这条回复。');
location.href='https://mirror.test/';run("showTurn('checking','c')");assert(!nodes.has('cs-current-turn'),'homepage silent');
location.href='https://mirror.test/c/other';run("showTurn('checking','c')");assert(!nodes.has('cs-current-turn'),'other conversation silent');
location.href='https://mirror.test/c/c';native=true;run("showTurn('checking','c')");assert(!nodes.has('cs-current-turn'),'native feedback owns UX');
native=false;complete=true;run("showTurn('checking','c')");assert(nodes.has('cs-current-turn'),'DOM completion cannot erase a proven delivery failure');
assert.equal(run('currentTurn.uncertain'),true);
complete=false;setTurn();ids=['different'];run("showTurn('checking','c')");assert(!nodes.has('cs-current-turn'),'no guess at last reply');
ids=['a'];setTurn();run("showTurn('checking','c')");assert(nodes.has('cs-current-turn'));
context.r=new Response('data: {"message":{"id":"a","author":{"role":"assistant"}}}\n\ndata: [DONE]\n\n');
(async()=>{const resumed=run("watchTurn(r,'/backend-api/f/conversation/resume')");await resumed.text();assert(!nodes.has('cs-current-turn'),'native resume clears');
run('pollTurn()');await new Promise(r=>setTimeout(r,0));assert(calls.every(x=>x.startsWith('/__chatshare/tab-binding?')),'no extra upstream reads');
const saved={id:'saved',uncertain:false,conversation:'c'};context.sessionStorage.getItem=()=>JSON.stringify(saved);
const fresh={...context,sessionStorage:context.sessionStorage};vm.createContext(fresh);vm.runInContext(SOURCE,fresh);assert.equal(vm.runInContext('currentTurn.uncertain',fresh),false,'restore does not invent failure');
console.log('PASS');})().catch(e=>{console.error(e);process.exitCode=1});
'''.replace('SOURCE', json.dumps(source))
    path = tmp_path / 'quiet.cjs'
    path.write_text(program)
    result = subprocess.run(['node', str(path)], capture_output=True, text=True, timeout=15)
    assert result.returncode == 0, result.stderr


def test_manual_read_uses_only_exact_native_query_and_preserves_ui(tmp_path):
    source = Path(__file__).parents[1].joinpath('mirror/task_status.js').read_text()
    program = r'''
const vm=require('node:vm'),assert=require('node:assert/strict');
let fetched=0,restored=0,now=100000,fail=false;
const options={async queryFn(ctx){fetched++;assert.equal(ctx.queryKey[1],'c');assert(ctx.signal);if(fail)throw Error('unavailable');return {synthetic:true,conversation_id:'c',mapping:{a:{message:{id:'a',author:{role:'assistant'},end_turn:true,status:'finished_successfully'}}}}},retry:3};
const query={options,state:{},queryKey:['chatgpt-conversation','c'],getObserversCount:()=>1};
const provider={memoizedProps:{value:{setQueryData(k,v){assert.equal(k[1],'c');assert(v.synthetic);query.state.data=v;restored++},getQueryCache:()=>({find(f){assert.deepEqual(JSON.parse(JSON.stringify(f)),{queryKey:['chatgpt-conversation','c'],exact:true});return query;}})}}};
const document={__reactContainer$test:provider,querySelector:()=>null,querySelectorAll:()=>[],getElementById:()=>null};
const location={href:'https://mirror.test/c/c'};
const context={document,location,AbortController,setTimeout,clearTimeout,expected:'binding',blocked:false,nativeHistory:false,URL,Date:{now:()=>now},sessionStorage:{getItem:()=>null,setItem(){}},draft:'untouched',scrollY:94};
vm.createContext(context);vm.runInContext(SOURCE,context);const run=s=>vm.runInContext(s,context);
run("currentTurn={id:'task',conversation:'c',messageIds:['a'],uncertain:true,failedAt:1,state:'checking'}");
(async()=>{await run('readLatestTurn()');assert.equal(fetched,1);assert.equal(restored,1);assert.equal(run('currentTurn.uncertain'),false);assert.equal(context.draft,'untouched');assert.equal(context.scrollY,94);assert.equal(location.href,'https://mirror.test/c/c');
await run('readLatestTurn()');assert.equal(fetched,1,'manual read budget');
now+=30001;fail=true;await run('readLatestTurn()');assert.equal(fetched,2);assert.equal(restored,1,'failure never poisons native cache');assert.equal(run('currentTurn.state'),'limited');
location.href='https://mirror.test/c/other';now+=30001;await run('readLatestTurn()');assert.equal(fetched,2,'wrong conversation denied');
})().catch(e=>{console.error(e);process.exitCode=1});
'''.replace('SOURCE', json.dumps(source))
    path = tmp_path / 'read.cjs'
    path.write_text(program)
    result = subprocess.run(['node', str(path)], capture_output=True, text=True, timeout=15)
    assert result.returncode == 0, result.stderr


def test_commercial_native_history_is_not_overwritten_by_current_turn_recovery(tmp_path):
    root = Path(__file__).parents[1] / 'mirror'
    source = (root / 'task_status.js').read_text() + '\n' + (root / 'history_guard.js').read_text()
    program = r'''
const vm=require('node:vm'),assert=require('node:assert/strict');
const old='oldest-native-page', latest='recent';
let nativeData={conversation_id:'c',pages:[old,latest]},reads=0;
const query={options:{async queryFn(){reads++;return {conversation_id:'c',pages:[latest]}}},
  queryKey:['chatgpt-conversation','c'],getObserversCount:()=>1};
const provider={memoizedProps:{value:{getQueryCache:()=>({find:()=>query}),setQueryData:(key,value)=>{nativeData=value}}}};
const document={__reactContainer$test:provider,querySelector:()=>null,querySelectorAll:()=>[],getElementById:()=>null};
const context={document,location:{href:'https://mirror.test/c/c'},nativeHistory:true,expected:'binding',blocked:false,
  URL,Response,AbortController,setTimeout,clearTimeout,Date:{now:()=>100000},sessionStorage:{getItem:()=>null,setItem(){}}};
vm.createContext(context);vm.runInContext(SOURCE,context);const run=s=>vm.runInContext(s,context);
run("currentTurn={id:'task',conversation:'c',messageIds:['a'],uncertain:true,failedAt:1,state:'checking'}");
(async()=>{
  await run('readLatestTurn()');
  assert.deepEqual(nativeData.pages,[old,latest],'must keep already loaded older turns');
  assert.equal(reads,0,'do not issue a second read for a partial current turn');
  const response=new Response('{"conversation_id":"c","messages":[]}',{headers:{'content-type':'application/json'}});
  response.clone=()=>{throw new Error('native history must not be parsed by our shim')};
  context.response=response;
  assert.equal(await run('guardHistoryResponse(response,"/backend-api/conversation/c","GET")'),response);
})().catch(e=>{console.error(e);process.exitCode=1});
'''.replace('SOURCE', json.dumps(source))
    path = tmp_path / 'native-history.cjs'
    path.write_text(program)
    result = subprocess.run(['node', str(path)], capture_output=True, text=True, timeout=15)
    assert result.returncode == 0, result.stderr
