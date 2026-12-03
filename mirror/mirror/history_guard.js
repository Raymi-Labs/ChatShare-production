// Page/binding-local, bounded memory only. Never persist response bodies.
const completedHistory=new Map();
const historyGuardTTL=10*60*1000,historyGuardLimit=512*1024;
function rememberCompleted(message,parent,conversation=currentTurn?.conversation){
  if(!message||message.author?.role!=='assistant'||message.end_turn!==true||
      message.status!=='finished_successfully'||typeof message.id!=='string')return;
  const text=JSON.stringify(message);if(text.length>historyGuardLimit)return;
  if(!conversation)return;
  const key=conversation+':'+message.id;
  const existing=completedHistory.get(key);
  if(existing&&Number(existing.message.update_time)>Number(message.update_time))return;
  completedHistory.delete(key);
  completedHistory.set(key,{conversation,parent,message:JSON.parse(text),at:Date.now(),size:text.length});
  for(const [k,v] of completedHistory)if(Date.now()-v.at>historyGuardTTL)completedHistory.delete(k);
  let size=[...completedHistory.values()].reduce((n,v)=>n+v.size,0);
  for(const [k,v] of completedHistory){
    if(size<=historyGuardLimit&&completedHistory.size<=64)break;
    completedHistory.delete(k);size-=v.size;
  }
}
function guardHistoryData(data,conversation){
  if(blocked||!data||data.conversation_id!==conversation)return data;
  const flat=Array.isArray(data.messages)&&data.sectioned_conversation==null;
  if(!flat&&(!data.mapping||typeof data.mapping!=='object'||Array.isArray(data.mapping)))return data;
  const native=nativeTurnQuery(conversation);
  const prior=native?.query.state?.data;
  // Query snapshots cover reloads of this page; stream evidence covers newly
  // completed turns not yet installed in the native history query.
  if(prior?.conversation_id===conversation&&prior.current_node===data.current_node){
    for(const node of Object.values(prior.mapping||{})){
      if(node?.message)rememberCompleted(node.message,node.parent,conversation);
    }
  }
  const entries=flat?data.messages.map((message,i)=>[i,{message,parent:message?.metadata?.parent_id}]):Object.entries(data.mapping);
  let mapping=null,messages=null;
  for(const [id,node] of entries){
    const m=node?.message,known=m&&completedHistory.get(conversation+':'+m.id);
    if(!known||Date.now()-known.at>historyGuardTTL||
        (known.parent!==undefined&&known.parent!==node.parent)||
        m.author?.role!=='assistant'||m.status!=='in_progress'||m.end_turn===true)continue;
    const oldTime=Number(known.message.update_time),newTime=Number(m.update_time);
    if(Number.isFinite(newTime)&&Number.isFinite(oldTime)&&newTime>oldTime)continue;
    if(flat){messages??=[...data.messages];messages[id]=structuredClone(known.message);}
    else{mapping??={...data.mapping};mapping[id]={...node,message:structuredClone(known.message)};}
  }
  if(messages)return {...data,messages};
  return mapping?{...data,mapping}:data;
}
async function guardHistoryResponse(response,url,method){
  if(nativeHistory)return response;
  const target=new URL(url,location.href),match=/^\/backend-api\/conversations?\/([A-Za-z0-9_-]+)$/.exec(target.pathname);
  if(blocked||method!=='GET'||!match||!response.ok||
      !response.headers.get('content-type')?.includes('application/json'))return response;
  // Preserve authorization/error responses and do not add any network reads.
  const data=await response.clone().json().catch(()=>null);
  const guarded=guardHistoryData(data,match[1]);if(guarded===data)return response;
  const headers=new Headers(response.headers);headers.delete('content-length');headers.delete('content-encoding');
  const wrapped=new Response(JSON.stringify(guarded),{status:response.status,statusText:response.statusText,headers});
  for(const key of ['url','redirected','type'])Object.defineProperty(wrapped,key,{value:response[key]});
  return wrapped;
}
