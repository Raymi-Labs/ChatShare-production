// Metadata only. Native rendering owns progress; never replay a generation.
let currentTurn=null, turnPoll=false;
const turnStorage='chatshare-current-turn:'+expected;
try{const saved=JSON.parse(sessionStorage.getItem(turnStorage));
  if(saved&&/^[A-Za-z0-9_-]{1,128}$/.test(saved.id))currentTurn=saved;
}catch(_){}
function saveTurn(){try{sessionStorage.setItem(turnStorage,JSON.stringify(currentTurn));}catch(_){}}
function clearTurnNotice(){const box=document.getElementById('cs-current-turn');if(box)box.remove();}
function sameTurnPage(turn){return !!turn?.conversation&&new URL(location.href).pathname==='/c/'+turn.conversation;}
function turnReply(turn){
  if(!sameTurnPage(turn)||!turn.messageIds?.length)return null;
  const candidates=document.querySelectorAll?.('[data-message-id], [data-chatgpt-search-message-ids]')||[];
  for(const node of candidates){
    const ids=(node.getAttribute('data-chatgpt-search-message-ids')||node.getAttribute('data-message-id')||'').split(' ');
    if(ids.some(id=>turn.messageIds.includes(id)))return node.closest('[data-talvt-turn-state], article')||node;
  }
  return null;
}
function nativeTurnFeedback(reply){
  return !!reply.querySelector('[role="alert"], [role="status"]:not(#cs-current-turn), [aria-busy="true"], [data-testid="stop-button"]')||
    ['streaming','thinking','running','in_progress'].includes(reply.getAttribute('data-talvt-turn-state'));
}
// Only on explicit user action: locate the observed, exact native conversation
// query. Its own renderer reconciles tools/files; no synthetic result DOM.
function nativeTurnQuery(conversation){
  const roots=[document,document.querySelector?.('#root')].filter(Boolean);
  const queue=roots.map(node=>node[Object.keys(node).find(k=>k.startsWith('__reactContainer$'))]);
  const seen=new Set();
  while(queue.length&&seen.size<10000){
    const fiber=queue.shift();if(!fiber||seen.has(fiber))continue;seen.add(fiber);
    queue.push(fiber.child,fiber.sibling);
    const client=fiber.memoizedProps?.value;
    if(typeof client?.getQueryCache!=='function')continue;
    const query=client.getQueryCache().find({queryKey:['chatgpt-conversation',conversation],exact:true});
    if(query&&query.getObserversCount()>0&&typeof query.options?.queryFn==='function')return {client,query};
  }
  return null;
}
async function readLatestTurn(){
  if(nativeHistory)return; // Upstream owns history pagination and cache merging.
  const turn=currentTurn;if(!turn||!sameTurnPage(turn)||turn.reading||Date.now()-(turn.readAt||0)<30000)return;
  turn.readAt=Date.now();turn.reading=true;showTurn(turn.state,turn.conversation);
  try{
    const native=nativeTurnQuery(turn.conversation);
    if(!native)throw new Error('native conversation reader unavailable');
    const {client,query}=native, controller=new AbortController();
    const timeout=setTimeout(()=>controller.abort(),30000);
    try{
      // Calling Query.fetch sets its error state and unmounts the composer when
      // history is unavailable. Read through the same queryFn, commit only success.
      const data=await query.options.queryFn({client,queryKey:query.queryKey,signal:controller.signal,meta:query.options.meta});
      if(currentTurn!==turn||!sameTurnPage(turn))return;
      client.setQueryData(query.queryKey,data);
    }finally{clearTimeout(timeout);}
    if(currentTurn===turn&&sameTurnPage(turn)&&completedTurnHistory(query.state?.data,turn)){
      turn.uncertain=false;turn.failedAt=0;turn.audit=false;clearTurnNotice();
    }
  }catch(_){if(currentTurn===turn)turn.state='limited';}
  finally{turn.reading=false;saveTurn();showTurn(turn.state,turn.conversation);}
}
function completedTurnHistory(data,turn){
  if(data?.conversation_id!==turn.conversation||!data.mapping)return false;
  const nodes=data.mapping,ids=new Set(turn.messageIds||[]),pending=[];
  for(const [key,node] of Object.entries(nodes))if(ids.has(node?.message?.id))pending.push(key);
  const seen=new Set();
  while(pending.length){
    const key=pending.pop();if(seen.has(key))continue;seen.add(key);
    const node=nodes[key],m=node?.message;
    if(!m||!['assistant','tool'].includes(m.author?.role))continue;
    if(m.author.role==='assistant'&&m.end_turn===true&&m.status==='finished_successfully')return true;
    for(const child of node.children||[])if(nodes[child]?.parent===key)pending.push(child);
  }
  return false;
}
function showTurn(state,conversation){
  if(nativeHistory)return;
  const turn=currentTurn,reply=turn&&turnReply(turn);
  if(!turn||!turn.uncertain||!turn.failedAt||Date.now()-turn.failedAt<30000||!reply||blocked||
      !!reply.querySelector('[role="alert"]')){
    clearTurnNotice();return;
  }
  let box=document.getElementById('cs-current-turn');
  if(box&&box.parentElement!==reply){box.remove();box=null;}
  if(!box){box=document.createElement('div');box.id='cs-current-turn';box.setAttribute('role','status');
    box.style.cssText='margin-top:12px;color:var(--text-secondary,#666);font:inherit;font-size:14px;line-height:1.5';reply.appendChild(box);}
  box.replaceChildren();const text=document.createElement('span');
  text.textContent=state==='limited'?'暂时无法加载，请稍后再试':'暂时无法更新这条回复。';box.appendChild(text);
  const button=document.createElement('button');button.type='button';button.textContent='查看最新回复';
  button.style.cssText='margin-left:10px;padding:0;border:0;background:none;color:inherit;font:inherit;text-decoration:underline;cursor:pointer';
  button.disabled=!!turn.reading;button.onclick=readLatestTurn;box.appendChild(button);
}
async function pollTurn(){
  if(currentTurn)showTurn(currentTurn.state,currentTurn.conversation);
  if(!currentTurn||(!currentTurn.uncertain&&!currentTurn.audit)||turnPoll||blocked)return;
  if(Date.now()-(currentTurn.checkedAt||0)<10000)return;
  const turn=currentTurn;turn.checkedAt=Date.now();turnPoll=true;
  try{
    const r=await originalFetch(check+'?task_id='+encodeURIComponent(turn.id),{headers:{[header]:expected},cache:'no-store'});
    inspect(r.status,name=>r.headers.get(name));
    if(!r.ok||blocked||currentTurn!==turn)return;
    const status=await r.json();if(currentTurn!==turn)return;
    if(status.conversation)turn.conversation=status.conversation;
    turn.state=status.state;
    if(status.state==='completed'){
      turn.audit=false;
      // Completed server work alone does not prove the broken browser received it.
      if(!turn.uncertain){turn.failedAt=0;clearTurnNotice();}
      // One read only after proven server completion. Failure leaves the manual
      // action; never replay generation or poll history on every status tick.
      else if(!nativeHistory&&!turn.recoveryReadAttempted){turn.recoveryReadAttempted=true;void readLatestTurn();}
    }
    // Only proven client interruption starts the clock, never tool duration.
    saveTurn();showTurn(status.state,turn.conversation);
  }catch(_){if(currentTurn===turn)showTurn(turn.state,turn.conversation);}
  finally{turnPoll=false;}
}
function watchTurn(response,url){
  const path=new URL(url,location.href).pathname,resume=path==='/backend-api/f/conversation/resume';
  if(resume&&!response.ok&&currentTurn&&sameTurnPage(currentTurn)){
    currentTurn.uncertain=true;currentTurn.failedAt=currentTurn.failedAt||Date.now();
    currentTurn.resumeStatus=response.status;saveTurn();void pollTurn();
  }
  const id=response.headers.get('x-chatshare-task-id');
  if((!id&&!resume)||!response.ok||!response.body||typeof ReadableStream==='undefined'||typeof TextDecoder==='undefined')return response;
  if(path!=='/backend-api/f/conversation'&&!resume)return response;
  if(resume&&(!currentTurn||!sameTurnPage(currentTurn)))return response;
  const turn=resume?currentTurn:{id,uncertain:false,conversation:'',messageIds:[],checkedAt:0};
  currentTurn=turn;saveTurn();if(!resume)clearTurnNotice();
  const reader=response.body.getReader(),decoder=new TextDecoder();let pending='',done=false,streamMessage=null,deltaPath='',deltaOperation='';
  function remember(value){
    if(nativeHistory)return; // This mode never patches a conversation response.
    if(value?.message?.author?.role==='assistant')streamMessage=structuredClone(value.message);
    if(streamMessage&&typeof rememberCompleted==='function')rememberCompleted(streamMessage);
  }
  function patch(path,operation,value){
    if(path===''&&operation==='patch'&&Array.isArray(value)){for(const p of value)patch(p.p,p.o,p.v);return;}
    if(path===''&&value?.message){remember(value);return;}
    if(!streamMessage||typeof path!=='string'||!path.startsWith('/message/'))return;
    const keys=path.slice(9).split('/');
    if(keys.some(k=>['__proto__','prototype','constructor'].includes(k)))return;
    let obj=streamMessage;
    for(const key of keys.slice(0,-1)){if(!obj||typeof obj!=='object'||!Object.hasOwn(obj,key))return;obj=obj[key];}
    const key=keys.at(-1);if(!obj||typeof obj!=='object')return;
    if(operation==='append'&&typeof obj[key]==='string'&&typeof value==='string')obj[key]+=value;
    else if(operation==='replace'||operation==='add')obj[key]=value;
    if(JSON.stringify(streamMessage).length>512*1024){streamMessage=null;return;}
    remember({});
  }
  function message(value,depth=0){
    if(!value||typeof value!=='object'||depth>5)return;
    if(value.conversation_id&&/^[A-Za-z0-9_-]{1,128}$/.test(value.conversation_id))turn.conversation=value.conversation_id;
    if(value.id&&value.author?.role==='assistant'&&/^[A-Za-z0-9_-]{1,128}$/.test(value.id))
      turn.messageIds=Array.from(new Set([...(turn.messageIds||[]),value.id])).slice(-64);
    for(const child of Object.values(value))if(child&&typeof child==='object')message(child,depth+1);
  }
  function observe(chunk){
    pending+=decoder.decode(chunk,{stream:true});let match;
    while((match=/\r?\n\r?\n/.exec(pending))){
      const frame=pending.slice(0,match.index);pending=pending.slice(match.index+match[0].length);
      const data=frame.split(/\r?\n/).filter(line=>line.startsWith('data:')).map(line=>line.slice(5).trimStart()).join('\n');
      if(!data)continue;
      if(currentTurn===turn){turn.uncertain=false;turn.failedAt=0;clearTurnNotice();}
      if(data==='[DONE]')done=true;
      else{try{const value=JSON.parse(data);message(value);remember(value);
        if(value&&typeof value==='object'&&Object.hasOwn(value,'v')){
          deltaPath=value.p??deltaPath;deltaOperation=value.o??deltaOperation;patch(deltaPath,deltaOperation,value.v);
          message(value.v);
        }
        if(value?.type==='message_stream_complete')done=true;}catch(_){}}
    }
    if(pending.length>1048576)pending='';
  }
  function audit(){if(currentTurn!==turn)return;turn.uncertain=false;turn.failedAt=0;turn.audit=true;clearTurnNotice();saveTurn();void pollTurn();}
  function interrupted(){if(currentTurn!==turn)return;turn.uncertain=true;turn.failedAt=turn.failedAt||Date.now();saveTurn();void pollTurn();}
  const body=new ReadableStream({
    async pull(controller){try{const part=await reader.read();
      if(part.done){if(!done)interrupted();else audit();controller.close();reader.releaseLock();return;}
      observe(part.value);controller.enqueue(part.value);
    }catch(error){interrupted();controller.error(error);reader.releaseLock();}},
    async cancel(reason){if(!done)interrupted();else audit();try{await reader.cancel(reason);}finally{reader.releaseLock();}}
  });
  const wrapped=new Response(body,{status:response.status,statusText:response.statusText,headers:response.headers});
  for(const key of ['url','redirected','type'])Object.defineProperty(wrapped,key,{value:response[key]});
  return wrapped;
}
// Observation only removes obsolete UI. It never polls or sends requests.
if(typeof MutationObserver!=='undefined')new MutationObserver(()=>{
  const box=document.getElementById('cs-current-turn');if(!box)return;
  const reply=currentTurn&&turnReply(currentTurn);
  if(!reply||reply.querySelector('[role="alert"]'))clearTurnNotice();
}).observe(document,{childList:true,subtree:true,attributes:true,attributeFilter:['data-talvt-turn-state']});
