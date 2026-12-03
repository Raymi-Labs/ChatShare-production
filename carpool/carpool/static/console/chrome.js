const {prefix,id,csrf}=document.body.dataset;
const status=document.querySelector('#vnc-status');
try {
  const {default:RFB}=await import(`${prefix}/imports/${id}/assets/core/rfb.js`);
  const response=await fetch(`${prefix}/imports/${id}/vnc-token`,{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({_csrf:csrf}),cache:'no-store'});
  if(!response.ok) throw new Error();
  const {token}=await response.json();
  const ws=new WebSocket(`${location.protocol==='https:'?'wss:':'ws:'}//${location.host}${prefix}/imports/${id}/vnc`);
  ws.addEventListener('open',()=>ws.send(JSON.stringify({token})),{once:true});
  const rfb=new RFB(document.querySelector('#vnc-screen'),ws);
  rfb.scaleViewport=true; rfb.resizeSession=false;
  rfb.addEventListener('connect',()=>{status.textContent='已连接 · 请完成登录，然后返回向导捕获。';});
  rfb.addEventListener('disconnect',()=>{status.textContent='连接已结束。需要继续时请刷新此窗口。';});
  rfb.addEventListener('clipboard',()=>{});
  window.addEventListener('pagehide',()=>rfb.disconnect(),{once:true});
} catch {status.textContent='Chrome 暂不可用或连接已过期，请返回向导重试。';}
