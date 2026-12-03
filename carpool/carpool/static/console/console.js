'use strict';
(() => {
  const base = document.body.dataset.prefix, csrf = document.body.dataset.csrf;
  const $ = s => document.querySelector(s), $$ = s => [...document.querySelectorAll(s)];
  const notice = text => { const n=$('#notice'); n.textContent=text; n.hidden=false; };
  async function post(path, payload) {
    const r = await fetch(base+path,{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({_csrf:csrf,...payload})});
    if (!r.ok) throw Error('操作未完成：请检查参数、当前版本与登录状态。');
    return r;
  }
  document.addEventListener('click', e => { if(e.target.closest('[data-close]')) e.target.closest('dialog').close(); });
  $$('form[data-confirm]').forEach(f=>f.addEventListener('submit',e=>{if(!confirm(f.dataset.confirm))e.preventDefault();}));
  $('#collapse')?.addEventListener('click',()=>document.body.classList.toggle('nav-collapsed'));
  document.addEventListener('click',async e=>{const b=e.target.closest('[data-copy]');if(!b)return;try{await navigator.clipboard.writeText(b.dataset.copy);notice('ID 已复制');}catch{notice('复制失败，请从详情选择 ID。');}});
  document.addEventListener('submit',e=>{const f=e.target.closest('.vm-import');if(!f)return;f.querySelector('[name=account_id]').value=f.querySelector('select').selectedOptions[0]?.dataset.account||'';});
  const selected=new Map(); let allQuery=null, focused=-1, last=-1, pending=null;
  const rows=$$('tr[data-account]');
  function count(){ if($('#selected-count')) $('#selected-count').textContent=`已选 ${selected.size}`; }
  function select(row,on){const box=row.querySelector('.row-select'); if(!box)return; box.checked=on; const id=row.dataset.account; on?selected.set(id,{account_id:id,revision:Number(row.dataset.revision)}):selected.delete(id); allQuery=null;count();}
  rows.forEach((row,i)=>row.querySelector('.row-select')?.addEventListener('click',e=>{
    if(e.shiftKey&&last>=0) for(let n=Math.min(i,last);n<=Math.max(i,last);n++) select(rows[n],e.target.checked);
    else select(row,e.target.checked); last=i;
  }));
  $('#select-page')?.addEventListener('change',e=>rows.forEach(row=>select(row,e.target.checked)));
  $('#select-filter')?.addEventListener('click',async()=>{try{
    const query=JSON.parse(document.body.dataset.query || '{}');
    const data=await (await post('/fleet/selection',{query})).json();
    if(!confirm(`将选中当前筛选下的 ${data.count} 个号。是否继续？`)) return;
    selected.clear(); data.rows.forEach(r=>selected.set(r.account_id,r));
    rows.forEach(r=>r.querySelector('.row-select').checked=selected.has(r.dataset.account));allQuery=query;count();
  }catch(e){notice(e.message);}});
  function confirmBatch(action, chosen, value='',query=null){
    if(!chosen.length){notice('请先选择账号。');return;}
    const labels={pause:'暂停',enable:'启用',probe:'现在探活',export:'导出会话',egress:'换出口',tier:'改档位',purpose:'改用途',maintenance:'标记维护',tag_add:'加标签',tag_remove:'删标签'};
    pending={action,rows:chosen,value,confirmed_count:chosen.length,...(query?{query}:{})};
    $('#batch-summary').textContent=`将对 ${chosen.length} 个账号执行「${labels[action]}」。`;
    $('#batch-warning').textContent=action==='pause'?'暂停会影响当前用户访问；恢复需再次启用。':action==='export'?'导出会话会更新凭据版本，不能撤回旧版本。':'';
    $('#batch-dialog').showModal();
  }
  $('#batch-open')?.addEventListener('click',()=>confirmBatch($('#batch-action').value,[...selected.values()],$('#batch-value').value,allQuery));
  $$('.single-probe').forEach(b=>b.addEventListener('click',()=>confirmBatch('probe',[{account_id:b.dataset.account,revision:Number(b.dataset.revision)}])));
  $('#batch-confirm')?.addEventListener('click',async()=>{const b=$('#batch-confirm');b.disabled=true;try{const r=await post('/fleet/batch',pending);location.assign(r.url);}catch(e){notice(e.message);b.disabled=false;$('#batch-dialog').close();}});
  async function drawer(id,push=true,kind='account'){
    const r=await fetch(`${base}/${kind==='vm'?'slots':'fleet'}/${encodeURIComponent(id)}?fragment=1`);if(!r.ok){notice('账号详情加载失败');return;}
    // Same-origin, authenticated server-rendered template; all data is Jinja-escaped.
    $('#drawer-content').innerHTML=await r.text();$('#account-drawer h2').textContent=kind==='vm'?'槽位详情':'账号详情';if(!$('#account-drawer').open)$('#account-drawer').showModal();
    if(push){const u=new URL(location);u.searchParams.set('open',id);history.pushState({},'',u);}
  }
  document.addEventListener('click',e=>{const a=e.target.closest('[data-drawer]');if(!a)return;e.preventDefault();drawer(a.dataset.id||a.closest('[data-account]').dataset.account,true,a.dataset.kind||'account');});
  $('#account-drawer')?.addEventListener('close',()=>{const u=new URL(location);u.searchParams.delete('open');history.replaceState({},'',u);});
  if(new URLSearchParams(location.search).get('open')) drawer(new URLSearchParams(location.search).get('open'),false,new URLSearchParams(location.search).get('view')==='vm'?'vm':'account');
  $$('a[data-page],a.older').forEach(a=>{const u=new URL(location);if(a.dataset.page)u.searchParams.set('page',a.dataset.page);else u.searchParams.set('before',new URL(a.href).searchParams.get('before'));a.href=u.href;});
  $('#layout-toggle')?.addEventListener('click',async()=>{const el=$('#fleet-layout');const layout=el.classList.contains('cards')?'table':'cards';el.className=layout;try{await post('/settings',{key:'layout',value:JSON.stringify(layout)});}catch(e){notice(e.message);}});
  $('#save-view')?.addEventListener('click',async e=>{const name=prompt('视图名称');if(!name)return;try{await post('/views',{name,page:e.target.dataset.page,query:JSON.parse(document.body.dataset.query || '{}')});location.reload();}catch(e){notice(e.message);}});
  $$('.saved-view').forEach(b=>b.addEventListener('click',()=>location.search=new URLSearchParams(JSON.parse(b.dataset.query))));
  function openSearch(){$('#search-dialog').showModal();$('#global-search').focus();}
  $('#search-open')?.addEventListener('click',openSearch);
  let searchTimer, generation=0;
  $('#global-search')?.addEventListener('input',()=>{clearTimeout(searchTimer);const version=++generation;searchTimer=setTimeout(async()=>{
    const r=await fetch(`${base}/search?q=${encodeURIComponent($('#global-search').value)}`); if(!r.ok||version!==generation)return;
    const groups=await r.json();const box=$('#search-results');box.replaceChildren();
    for(const [kind,items] of Object.entries(groups)){const heading=document.createElement('h3');heading.textContent=kind;box.append(heading);
      for(const item of items){const a=document.createElement('a');a.textContent=`${item.id} ${item.label}`;
        a.href=kind==='账号'?`${base}/fleet/${encodeURIComponent(item.id)}`:kind==='trace'?`${base}/logs/${encodeURIComponent(item.id)}`:kind==='用户'?`${base}/trade/users/${encodeURIComponent(item.id)}`:kind==='订单'?`${base}/trade/orders/${encodeURIComponent(item.id)}`:`${base}/trade?q=${encodeURIComponent(item.label||item.id)}`;box.append(a);}}
  },200);});
  document.addEventListener('keydown',e=>{
    if((e.metaKey||e.ctrlKey)&&e.key.toLowerCase()==='k'){e.preventDefault();openSearch();return;}
    if(e.target.matches('input,textarea,select')||$('dialog[open]'))return;
    if(e.key==='j'||e.key==='k'){e.preventDefault();focused=Math.max(0,Math.min(rows.length-1,focused+(e.key==='j'?1:-1)));rows.forEach(r=>r.classList.remove('focused'));rows[focused]?.classList.add('focused');rows[focused]?.focus();}
    if(e.key==='x'&&rows[focused])select(rows[focused],!rows[focused].querySelector('.row-select').checked);
    if(e.key==='Enter'&&rows[focused])drawer(rows[focused].dataset.account);
  });
  let stream=null, retry=null, delay=1000, cursor=Math.max(0,...$$('#events-table tr[data-id]').map(r=>Number(r.dataset.id)));
  function stopTail(){if(stream)stream.close();stream=null;clearTimeout(retry);}
  function tail(){stopTail();const enabled=$('#tail-toggle');if(!enabled)return;
    if(document.hidden||!enabled.checked){$('#tail-state').textContent='已暂停';return;}
    const query=new URLSearchParams(JSON.parse(document.body.dataset.query || '{}'));query.set('after',cursor);query.delete('before');
    stream=new EventSource(`${base}/logs/stream?${query}`);
    stream.onopen=()=>{delay=1000;$('#tail-state').textContent='实时连接';};
    stream.onmessage=e=>{const r=JSON.parse(e.data);cursor=Math.max(cursor,r.id);const body=$('#events-table tbody');body.querySelector('.empty-row')?.remove();
      const tr=document.createElement('tr');tr.dataset.id=r.id;
      [new Date(r.at*1000).toLocaleString()+' '+r.source,r.event+' '+r.category,(r.ok?'成功':r.error_class)+` ${r.status}/${r.upstream_status}`,r.duration_ms+'ms',r.email+' '+r.ip,r.account_id+' '+r.seat,'',r.detail].forEach((v,i)=>{const td=document.createElement('td');td.textContent=v;if(i===6){const a=document.createElement('a');a.textContent=r.trace_id;a.href=`${base}/logs/${r.trace_id}`;td.append(a);}tr.append(td);});
      body.prepend(tr);while(body.children.length>200)body.lastElementChild.remove();
    };
    stream.onerror=()=>{stopTail();$('#tail-state').textContent='连接中断，重连中';retry=setTimeout(tail,delay);delay=Math.min(30000,delay*2);};
  }
  $('#tail-toggle')?.addEventListener('change',tail);document.addEventListener('visibilitychange',tail);window.addEventListener('pagehide',stopTail);tail();
})();
