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


def tags(key, who, home="/"):
    version = hashlib.sha256(SCRIPT.encode()).hexdigest()[:12]
    return f'<script src="/{SCRIPT_PATH}?v={version}" data-binding="{binding(key, who)}" data-home="{escape(home, quote=True)}"></script>'


SCRIPT = r"""(function(){
'use strict';
const expected=document.currentScript.dataset.binding, homeURL=document.currentScript.dataset.home || "/";
const header='x-chatshare-binding', check='/__chatshare/tab-binding';
const originalFetch=window.fetch.bind(window);
let blocked=false, checking=false;
function notice(){
  blocked=true;
  if(!document.body){document.addEventListener('DOMContentLoaded',notice,{once:true});return;}
  if(document.getElementById('cs-seat-changed'))return;
  const box=document.createElement('aside');box.id='cs-seat-changed';box.setAttribute('role','alert');
  box.style.cssText='position:fixed;top:0;left:0;right:0;z-index:2147483647;padding:16px;background:#fff3cd;color:#332701;text-align:center;font:15px sans-serif';
  box.textContent='此标签页的席位已在其他页面切换。已阻止新请求；草稿和已开始的任务仍保留。请复制草稿，回公益首页选择原档位后重新进入。';
  const home=document.createElement('a');home.href=homeURL;home.textContent=' 返回公益首页';
  home.setAttribute('data-cs-return-home','1');box.appendChild(home);
  document.body.appendChild(box);
}
function local(value){try{return new URL(value,location.href).origin===location.origin;}catch(_){return false;}}
function denied(){return new DOMException('席位已切换，请回公益首页选择原档位后重新进入','InvalidStateError');}
window.fetch=function(input,init){
  const url=input instanceof Request?input.url:input;
  if(!local(url))return originalFetch(input,init);
  if(blocked)return Promise.reject(denied());
  const opts=Object.assign({},init), headers=new Headers(init&&init.headers||(input instanceof Request?input.headers:undefined));
  headers.set(header,expected);opts.headers=headers;
  return originalFetch(input,opts).then(response=>{if(response.status===409&&response.headers.get('x-chatshare-seat-changed')==='1')notice();return response;});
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
XMLHttpRequest.prototype.open=function(method,url){this.csLocal=local(url);return open.apply(this,arguments);};
XMLHttpRequest.prototype.send=function(){
  if(this.csLocal){if(blocked)throw denied();this.setRequestHeader(header,expected);
    this.addEventListener('load',()=>{if(this.status===409&&this.getResponseHeader('x-chatshare-seat-changed')==='1')notice();});}
  return send.apply(this,arguments);
};
async function verify(){
  if(blocked||checking)return;checking=true;
  try{const r=await originalFetch(check,{headers:{[header]:expected},cache:'no-store'});
    if(r.status===409||r.status===401)notice();
  }catch(_){}finally{checking=false;}
}
// Do not cancel streams already sent, reload, replay, release a lease or read cookies.
window.addEventListener('focus',verify);
window.addEventListener('pageshow',verify);
document.addEventListener('visibilitychange',()=>{if(!document.hidden)verify();});
setInterval(()=>{if(!document.hidden)verify();},15000);
try{const channel=new BroadcastChannel('chatshare-seat-change');channel.onmessage=verify;channel.postMessage('check');}catch(_){}
document.addEventListener('submit',e=>{if(blocked){e.preventDefault();e.stopImmediatePropagation();notice();}},true);
document.addEventListener('click',e=>{if(blocked&&!e.target.closest('[data-cs-return-home]')&&e.target.closest('button,a,input[type=submit]')){e.preventDefault();e.stopImmediatePropagation();notice();}},true);
})();"""
