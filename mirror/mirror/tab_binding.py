"""Per-document identity expectations, not credentials or an alternate router."""
import hashlib
import hmac
import json
from html import escape

HEADER = 'x-chatshare-binding'
SCRIPT_PATH = '__chatshare/tab-binding.js'
CHECK_PATH = '__chatshare/tab-binding'


def binding(key, who):
    # Re-entering the same lease issues a fresh grant, not a new tab identity.
    # The current Cookie's grant is still checked independently by the authority.
    value = json.dumps([who.account_id, who.seat, who.binding_id], separators=(',', ':'))
    return hmac.new(key, ('tab-binding/v1:' + value).encode(), hashlib.sha256).hexdigest()[:32]


def tags(key, who, home="/", *, native_history=False):
    version = hashlib.sha256(SCRIPT.encode()).hexdigest()[:12]
    history = ' data-native-history="1"' if native_history else ''
    return f'<script src="/{SCRIPT_PATH}?v={version}" data-binding="{binding(key, who)}" data-home="{escape(home, quote=True)}"{history}></script>'


SCRIPT = r"""(function(){
'use strict';
const expected=document.currentScript.dataset.binding, homeURL=document.currentScript.dataset.home || "/";
const nativeHistory=document.currentScript.dataset.nativeHistory==='1';
const header='x-chatshare-binding', check='/__chatshare/tab-binding';
const originalFetch=window.fetch.bind(window);

// A normal link, independent of upstream SPA routing and browser back history.
function mountHomeLink(){
  if(!document.body||document.getElementById('cs-home-link'))return;
  const style=document.createElement('style');
  style.textContent=`#cs-home-link{position:fixed;top:80px;right:16px;z-index:40;display:flex;align-items:center;justify-content:center;width:44px;height:44px;border:1px solid var(--border-light,#e5e5e5);border-radius:14px;background:var(--bg-primary,#fff);color:var(--text-secondary,#555);text-decoration:none;box-sizing:border-box}#cs-home-link:hover{background:var(--bg-secondary,#f5f5f5);color:var(--text-primary,#171717)}#cs-home-link:focus-visible{outline:2px solid var(--text-primary,#171717);outline-offset:3px}html.dark #cs-home-link{background:var(--bg-primary,#212121);color:var(--text-secondary,#ddd);border-color:var(--border-light,#444)}@media(max-width:640px){#cs-home-link{top:68px;right:12px}}`;
  document.head.appendChild(style);
  const link=document.createElement('a');link.id='cs-home-link';link.href=homeURL;
  link.setAttribute('data-cs-return-home','1');link.setAttribute('aria-label','返回主页');link.title='返回主页';
  link.innerHTML='<svg width="20" height="20" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="m3 10 9-7 9 7v10a1 1 0 0 1-1 1h-5v-7H9v7H4a1 1 0 0 1-1-1Z"/></svg>';
  document.body.appendChild(link);
}
if(document.readyState==='loading')document.addEventListener('DOMContentLoaded',mountHomeLink,{once:true});else mountHomeLink();

let blocked=false, checking=false;
let historyTimer=null, uploadTimer=null;
let sequence=0, applied=0;
function taskStatus(r, serial){
  // Lease-level diagnostics remain server-side; only current-turn failure UX is shown.
  const old=document.getElementById('cs-task-recovery');if(old)old.remove();
}

function historyCooldown(value){
  // Native history errors own their UI. An interrupted current reply may expose
  // one local supplement, under the same delay/identity/native-feedback rules.
  const old=document.getElementById('cs-history-cooldown');if(old)old.remove();
  if(currentTurn?.uncertain){currentTurn.state='limited';saveTurn();showTurn('limited',currentTurn.conversation);}
}

function notice(reason="changed"){
  blocked=true;
  if(!document.body){document.addEventListener('DOMContentLoaded',()=>notice(reason),{once:true});return;}
  if(document.getElementById('cs-seat-changed'))return;
  const box=document.createElement('dialog');box.id='cs-seat-changed';box.setAttribute('aria-label','席位访问已停止');
  box.style.cssText='position:fixed;top:0;left:0;right:0;z-index:2147483647;margin:16px auto;width:calc(100% - 32px);max-width:800px;box-sizing:border-box;border:1px solid #e0c77b;padding:16px;background:#fff3cd;color:#332701;text-align:center;font:15px sans-serif';
  box.textContent=reason==='upgrade' ? '页面版本已更新。请先复制草稿，再刷新当前页面继续查看任务，不要重复提交。已开始的任务与历史不会因本次拒绝而删除。' : reason==='expired' ? '当前席位授权已失效，暂时无法发送或读取。请先复制草稿，再重新获取使用授权；这不代表上游账号登出，也不会删除历史。' : '此标签页的席位已在其他页面切换。已阻止新请求；草稿和已开始的任务仍保留。请复制草稿，重新获取原账号的使用授权后进入。';
  const home=document.createElement('a');home.href=homeURL;home.textContent=' 返回授权入口';
  home.setAttribute('data-cs-return-home','1');box.appendChild(home);
  const composer=document.querySelector?.('[contenteditable="true"][role="textbox"],textarea:not([readonly])');
  const draft=composer&&(composer.value||composer.innerText||composer.textContent);
  if(draft){
    const saved=document.createElement('textarea');saved.readOnly=true;saved.value=draft;
    saved.setAttribute('aria-label','未发送草稿');
    saved.style.cssText='display:block;box-sizing:border-box;width:100%;max-height:160px;margin-top:12px;padding:8px;background:white;color:#222';
    box.appendChild(saved);
  }
  document.body.appendChild(box);
  // A modal dialog escapes ancestor inertness applied by upstream auth UI.
  if(box.showModal){box.addEventListener?.('cancel',e=>e.preventDefault());box.showModal();}
  else box.setAttribute('open','');
}
function uploadNotice(state,value,requestId){
  if(!document.body)return;
  let box=document.getElementById('cs-upload-status');
  if(!box){
    box=document.createElement('aside');box.id='cs-upload-status';box.setAttribute('role','status');
    box.style.cssText='position:fixed;top:12px;left:16px;right:16px;z-index:2147483645;padding:12px;background:#fff3cd;color:#332701;font:14px sans-serif';
    document.body.appendChild(box);
  }
  if(uploadTimer!==null){clearInterval(uploadTimer);uploadTimer=null;}
  const delay=Number(value),until=Date.now()+(Number.isFinite(delay)?Math.max(0,delay):30)*1000;
  const message=document.createElement('span');box.replaceChildren(message);
  const dismiss=document.createElement('button');dismiss.type='button';dismiss.textContent='关闭';
  dismiss.style.cssText='margin-left:12px;padding:4px 10px;cursor:pointer';
  dismiss.onclick=()=>{box.remove();if(uploadTimer!==null)clearInterval(uploadTimer);uploadTimer=null;};box.appendChild(dismiss);
  function update(){
    const remaining=Math.max(0,Math.ceil((until-Date.now())/1000));
    if(state==='proxy'){
      const reference=/^[a-f0-9]{32}$/.test(requestId||'') ? `故障编号 ${requestId}。` : '';
      message.textContent='上传连接未能建立。请稍后重试失败的文件。'+reference;
      return;
    }
    message.textContent=state==='cooldown' ? (remaining ? `上传暂时受上游限制，请至少等待 ${remaining} 秒。已上传文件不受此提示影响；无需重发问题。` : '上传最短等待时间已结束，可以手动重试失败的文件；不保证上游已经恢复。') : state==='storage' ? '文件存储服务拒绝了本次上传。请移除失败的附件后重新选择文件；不要重复发送问题。' : '上传通道繁忙，本次请求尚未发送。请稍后重试失败的文件；无需重发问题。';
    if(!remaining&&uploadTimer!==null){clearInterval(uploadTimer);uploadTimer=null;}
  }
  update();if(state==='cooldown'&&delay>0)uploadTimer=setInterval(update,1000);
}
const missingSidebarRows=new Set();
function updateMissingSidebar(status,marker,url){
  if(blocked||!url||!marker||!document.body)return;
  const id=/^\/backend-api\/conversations?\/([a-fA-F0-9]{8}(?:-[a-fA-F0-9]{4}){3}-[a-fA-F0-9]{12})$/
    .exec(new URL(url,location.href).pathname)?.[1];
  if(!id)return;
  const hide=status===404&&marker==='missing';
  if(!hide&&!(status===200&&marker==='available'&&missingSidebarRows.has(id)))return;
  if(hide)missingSidebarRows.add(id);else missingSidebarRows.delete(id);
  let style=document.getElementById('cs-sidebar-missing-rules');
  if(!style){
    style=document.createElement('style');style.id='cs-sidebar-missing-rules';document.head.appendChild(style);
  }
  style.textContent=[...missingSidebarRows].map(cid=>
    `#stage-sidebar a[href="/c/${cid}"],#stage-slideover-sidebar a[href="/c/${cid}"]{display:none!important}`).join('');
  if(!hide)return;
  let notice=document.getElementById('cs-sidebar-missing-note');
  if(!notice){
    notice=document.createElement('p');notice.id='cs-sidebar-missing-note';notice.setAttribute('role','status');
    notice.style.cssText='margin:8px 16px;font:13px/1.5 system-ui;color:var(--text-secondary,#555)';
    (document.querySelector('main')||document.body).prepend(notice);
  }
  notice.textContent='这条旧会话目前无法打开，已从历史列表隐藏。';
  clearTimeout(notice.csTimer);
  notice.csTimer=setTimeout(()=>notice.remove(),6000);
}
function inspect(status,getHeader,url){
  updateMissingSidebar(status,getHeader('x-chatshare-sidebar-detail'),url);
  const uploadState=getHeader('x-chatshare-upload-state');
  if(['cooldown','busy','storage','proxy'].includes(uploadState)){
    uploadNotice(uploadState,getHeader('retry-after'),getHeader('x-request-id'));
  }
  // A later upload that succeeds clears the stale cooldown/busy banner instead
  // of leaving it up until it is dismissed. Ported from public mirror-mvp
  // tab_binding.py:230-233.
  if(status>=200&&status<300&&!uploadState&&url&&/^\/backend-api\/files(?:\/upload_reservations)?$/.test(new URL(url,location.href).pathname)){
    const box=document.getElementById('cs-upload-status');if(box)box.remove();
    if(uploadTimer!==null){clearInterval(uploadTimer);uploadTimer=null;}
  }
  if(status===429&&getHeader('x-chatshare-history-cooldown')==='1')historyCooldown(getHeader('retry-after'));
  if(status===200&&url&&/^\/backend-api\/conversations?\/[A-Za-z0-9_-]+$/.test(new URL(url,location.href).pathname)){
    const box=document.getElementById('cs-history-cooldown');if(box)box.remove();
    if(historyTimer!==null){clearInterval(historyTimer);historyTimer=null;}
  }
  if(status===409&&getHeader('x-chatshare-seat-changed')==='1')notice();
  else if(status===409&&getHeader('x-chatshare-document-upgrade')==='1')notice('upgrade');
  else if(status===401&&getHeader('x-chatshare-denied')==='1')notice('expired');
}
function local(value){try{return new URL(value,location.href).origin===location.origin;}catch(_){return false;}}
function denied(){return new DOMException('当前页面无法继续请求，请按顶部席位提示操作','InvalidStateError');}
window.fetch=function(input,init){
  const url=input instanceof Request?input.url:input;
  if(!local(url))return originalFetch(input,init);
  if(blocked)return Promise.reject(denied());
  const opts=Object.assign({},init), headers=new Headers(init&&init.headers||(input instanceof Request?input.headers:undefined));
  headers.set(header,expected);opts.headers=headers;
  return originalFetch(input,opts).then(async response=>{inspect(response.status,name=>response.headers.get(name),url);
    response=await guardHistoryResponse(response,url,(opts.method||input?.method||'GET').toUpperCase());
    return watchTurn(response,url);});
};
if(window.WebSocket){
  const Original=window.WebSocket;
  window.WebSocket=class extends Original {
    constructor(url,protocols){
      const target=new URL(url,location.href);
      if(target.host===location.host && (target.protocol==='wss:'||target.protocol==='ws:')){
        if(blocked)throw denied();target.searchParams.set('__cs_binding',expected);url=target.href;
      }
      if(protocols===undefined)super(url);else super(url,protocols);
    }
  };
}
const open=XMLHttpRequest.prototype.open, send=XMLHttpRequest.prototype.send;
XMLHttpRequest.prototype.open=function(method,url){this.csLocal=local(url);this.csURL=url;return open.apply(this,arguments);};
XMLHttpRequest.prototype.send=function(){
  if(this.csLocal){if(blocked)throw denied();this.setRequestHeader(header,expected);
    this.addEventListener('load',()=>{inspect(this.status,name=>this.getResponseHeader(name),this.csURL);});}
  return send.apply(this,arguments);
};
async function verify(){
  void pollTurn();
  if(blocked||checking)return;checking=true;
  try{const serial=++sequence;const r=await originalFetch(check,{headers:{[header]:expected},cache:'no-store'});
    inspect(r.status,name=>r.headers.get(name));taskStatus(r,serial);
  }catch(_){}finally{checking=false;}
}
// An upstream auth handler can navigate after the marked 409/401. Cancel that
// navigation so the existing document (including its unsent composer) survives.
// No successful response is fabricated and no request is replayed.
if(window.navigation){window.navigation.addEventListener('navigate',e=>{
  if(!blocked||!e.cancelable)return;
  const target=new URL(e.destination.url,location.href);
  if(target.origin===location.origin&&(!e.userInitiated||/^\/(?:api\/)?auth(?:\/|$)/.test(target.pathname))){
    e.preventDefault();
  }
});}
// Do not cancel streams already sent, reload, replay, release a lease or read cookies.
window.addEventListener('focus',verify);
window.addEventListener('pageshow',verify);
document.addEventListener('visibilitychange',()=>{if(!document.hidden)verify();});
setInterval(()=>{if(!document.hidden)verify();},15000);
try{const channel=new BroadcastChannel('chatshare-seat-change');channel.onmessage=verify;channel.postMessage('check');}catch(_){}
document.addEventListener('submit',e=>{if(blocked){e.preventDefault();e.stopImmediatePropagation();notice();}},true);
document.addEventListener('click',e=>{if(blocked&&!e.target.closest('[data-cs-return-home]')&&e.target.closest('button,a,input[type=submit]')){e.preventDefault();e.stopImmediatePropagation();notice();}},true);
})();"""


# Kept in one versioned early script so the wrapper precedes the upstream SPA.
from pathlib import Path

SCRIPT = SCRIPT.replace("const originalFetch=window.fetch.bind(window);",
    "const originalFetch=window.fetch.bind(window);\n" + Path(__file__).with_name('task_status.js').read_text()
    + '\n' + Path(__file__).with_name('history_guard.js').read_text())
