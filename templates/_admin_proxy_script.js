(() => {
  'use strict';
  const $ = s => document.querySelector(s), cfg = JSON.parse($('#px-config').textContent);
  const escape = x => String(x ?? '').replace(/[&<>"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
  const labels = {healthy:'检测通过',degraded:'降级',unusable:'不可用',untested:'未检测'};
  const admissions = {yes:'可接新账号',withheld:'系统暂缓新增',paused:'人工暂停新增'};
  const taskLabels = {queued:'排队中',running:'检测中',done:'已完成',cancelled:'已取消',interrupted:'已中断',failed:'任务失败'};
  const csrf = () => $('#px-csrf input').value;
  const date = ts => ts ? new Date(ts*1000).toLocaleString('zh-CN',{hour12:false}) : '未检测';
  const button = (action,text,id='',cls='btn-ghost') => `<button type="button" class="btn btn-sm ${cls}" data-action="${action}" data-id="${escape(id)}">${escape(text)}</button>`;
  let model = {rows:[],tasks:[],events:[],accounts:[]}, filtered=[], pageRows=[], page=1, chosen=new Set(), view=localStorage.getItem('proxy-view')||'cards', timer, loading=false;
  const dialog=$('#px-dialog'), body=$('#px-dialog-body');
  const note = (text,error=false) => {$('#px-message').textContent=text;$('#px-message').classList.toggle('px-error',error);};
  function open(title,html) { clearTimeout(timer);$('#px-dialog-title').textContent=title;body.innerHTML=html;$('#px-dialog-message').textContent='';if(!dialog.open)dialog.showModal(); }
  function close() {clearTimeout(timer);dialog.close();}
  $('[data-close]').onclick=close;dialog.addEventListener('close',()=>{clearTimeout(timer);body.replaceChildren();});
  async function request(url,fields) {
    const options={credentials:'same-origin'};
    if(fields){const data=new FormData();Object.entries(fields).forEach(([k,v])=>data.append(k,v));data.set('csrf_token',csrf());options.method='POST';options.body=data;}
    const r=await fetch(url,options), data=await r.json().catch(()=>({detail:'服务器响应无效'}));
    if(!r.ok)throw Error(typeof data.detail==='string'?data.detail:`请求失败（${r.status}）`);return data;
  }
  async function refresh() {
    if(loading)return;loading=true;
    try {const next=await request(cfg.root+'/api/nodes/workspace');model=next;chosen=new Set([...chosen].filter(id=>model.rows.some(r=>r.id===id)));options();render();note(`已更新 · 自动检测间隔 ${cfg.interval} 秒`);}
    catch(e){note('更新失败，保留上次数据：'+e.message,true);throw e;}finally{loading=false;}
  }
  function options() {
    const fill=(id,items,first)=>{const node=$(id),value=node.value;node.innerHTML=`<option value="">${first}</option>`+items.map(([v,t])=>`<option value="${escape(v)}">${escape(t)}</option>`).join('');node.value=value;};
    fill('#px-health',[...Object.entries(labels),['attention','需要处理（含待移除）'],...[...new Set(model.rows.map(r=>r.error).filter(Boolean))].map(e=>['error:'+e,e])],'全部健康状态');
    fill('#px-country',[...new Set(model.rows.map(r=>r.country||'unknown'))].sort().map(c=>[c,c==='unknown'?'未填写地区':c]),'全部地区');
    fill('#px-scheme',[...new Set(model.rows.map(r=>r.scheme))].sort().map(c=>[c,c.toUpperCase()]),'全部协议');
    const tiers=[...new Set(model.rows.flatMap(r=>Object.keys(r.tiers)))].sort(), selected=[...$('#px-tier').querySelectorAll('input:checked')].map(i=>i.value);
    $('#px-tier>div').innerHTML=[...tiers,'unbound'].map(t=>`<label><input type="checkbox" value="${escape(t)}" ${selected.includes(t)?'checked':''}> ${t==='unbound'?'未绑定':escape(t)}</label>`).join('');
  }
  function setFilter(id,value){$(id).value=value;changed();}
  function changed(){page=1;if(chosen.size)note('筛选已变化，已清空之前的选择');chosen.clear();saveFilters();render();}
  const fields=['search','health','admission','binding','country','scheme','provider','group','tag','type','age','min','sort','size'];
  function saveFilters(){const p=new URLSearchParams();fields.forEach(k=>{if($('#px-'+k).value)p.set(k,$('#px-'+k).value);});const tiers=[...$('#px-tier').querySelectorAll('input:checked')].map(i=>i.value);if(tiers.length)p.set('tiers',tiers.join(','));history.replaceState(null,'',location.pathname+'?'+p);}
  fields.forEach(k=>$('#px-'+k).addEventListener(k==='search'||['provider','group','tag','type','min'].includes(k)?'input':'change',changed));
  $('#px-tier').addEventListener('change',changed);
  function selection(){const bar=$('#px-selection');bar.hidden=!chosen.size;bar.querySelector('strong').textContent=`已选 ${chosen.size} 个节点`;$('#px-select-page').checked=!!pageRows.length&&pageRows.every(r=>chosen.has(r.id));}
  $('#px-select-page').onchange=e=>{pageRows.forEach(r=>e.target.checked?chosen.add(r.id):chosen.delete(r.id));renderList();};
  function health(r){return `<span><i class="px-dot px-${r.health}"></i>${escape(r.error||labels[r.health])}</span>`;}
  function samples(r){return `<div class="px-history" aria-label="最近24小时，最多20次检测">${r.history.slice().reverse().map(h=>`<span class="px-${h.ok?'healthy':'unusable'}" title="${escape(date(h.ts)+' · '+(h.ok?Math.round(h.latency_ms)+' ms':h.error))}"></span>`).join('')}</div>`;}
  function render(){
    const rows=model.rows, bad=rows.filter(r=>['degraded','unusable'].includes(r.health)||r.pending_removal), affected=new Set(bad.flatMap(r=>r.accounts.map(a=>a.id))).size;
    $('#px-summary').innerHTML=[['all','在册节点',rows.length],['healthy','检测通过',rows.filter(r=>r.health==='healthy').length],['attention','需要处理',bad.length],['affected','关联异常节点的账号',affected]].map(([a,t,n])=>`<button data-action="summary" data-id="${a}"><span>${t}</span><strong>${n}</strong></button>`).join('');
    const counts=Object.keys(labels).map(k=>[k,rows.filter(r=>r.health===k).length]);
    $('#px-composition').innerHTML=`<div class="px-track">${counts.filter(([,n])=>n).map(([k,n])=>`<button class="px-${k}" style="flex:${n}" title="${labels[k]} ${n}" aria-label="筛选${labels[k]} ${n}个" data-action="health" data-id="${k}"></button>`).join('')}</div><div class="px-legend">${counts.map(([k,n])=>`<button data-action="health" data-id="${k}"><i class="px-dot px-${k}"></i>${labels[k]} ${n}</button>`).join('')}</div>`;
    const top=rows.slice().sort((a,b)=>b.unique_accounts-a.unique_accounts).slice(0,5),max=Math.max(1,...rows.map(r=>r.unique_accounts));
    $('#px-distribution').innerHTML=`<div class="px-bars">${top.map(r=>`<button class="px-bar" data-action="detail" data-id="${r.id}" title="${escape(r.alias)}"><span>${escape(r.alias)}</span><span class="px-bar-track"><span class="px-bar-fill" style="width:${r.unique_accounts/max*100}%"></span></span><span>${r.unique_accounts}</span></button>`).join('')}</div>`;
    renderList();$('#px-updated').textContent='更新于 '+date(model.generated_at);
  }
  function renderList(){
    const val=k=>$('#px-'+k).value, q=val('search').trim().toLowerCase(), tiers=[...$('#px-tier').querySelectorAll('input:checked')].map(i=>i.value);
    filtered=model.rows.filter(r=>(!q||[r.alias,r.host,r.id,r.note,...r.accounts.map(a=>a.email)].join(' ').toLowerCase().includes(q))&&
      (!val('health')||(val('health')==='attention'?['unusable','degraded'].includes(r.health)||r.pending_removal:val('health').startsWith('error:')?r.error===val('health').slice(6):r.health===val('health')))&&
      (!val('admission')||r.admission===val('admission'))&&(!val('binding')||(val('binding')==='some'?r.unique_accounts>0:r.unique_accounts===0))&&
      (!tiers.length||tiers.some(t=>t==='unbound'?!r.unique_accounts:r.tiers[t]))&&
      (!val('country')||(r.country||'unknown')===val('country'))&&(!val('scheme')||r.scheme===val('scheme'))&&
      ['provider','group'].every(k=>!val(k)||String(r[k]).includes(val(k)))&&(!val('tag')||r.tags.join(',').includes(val('tag')))&&
      (!val('type')||r.proxy_type.includes(val('type')))&&r.unique_accounts>=Number(val('min')||0)&&
      (!val('age')||(val('age')==='recent'?r.latest?.ts>Date.now()/1000-86400:!(r.latest?.ts>Date.now()/1000-86400))));
    filtered.sort((a,b)=>val('sort')==='load'?b.unique_accounts-a.unique_accounts:val('sort')==='latency'?(a.latest?.ok?a.latest.latency_ms:Infinity)-(b.latest?.ok?b.latest.latency_ms:Infinity):val('sort')==='recent'?(b.latest?.ts||0)-(a.latest?.ts||0):(['unusable','degraded','untested','healthy'].indexOf(a.health)-['unusable','degraded','untested','healthy'].indexOf(b.health)));
    const size=Number(val('size')),pages=Math.max(1,Math.ceil(filtered.length/size));page=Math.min(page,pages);pageRows=filtered.slice((page-1)*size,page*size);
    $('#px-count').textContent=`筛选结果 ${filtered.length} / 全池 ${model.rows.length} 个节点`;
    $('#px-page').textContent=`${page} / ${pages}`;$('#px-view').textContent=view==='cards'?'表格视图':'卡片视图';
    const check=r=>`<input type="checkbox" data-select="${r.id}" aria-label="选择 ${escape(r.alias)}" ${chosen.has(r.id)?'checked':''}>`;
    $('#px-list').innerHTML=!pageRows.length?'<p class="px-empty">没有符合条件的节点。调整筛选，或导入新的代理。</p>':view==='cards'?`<div class="px-grid">${pageRows.map(r=>`<article class="px-card" data-node="${r.id}"><header>${check(r)}<button data-action="detail" data-id="${r.id}">${escape(r.alias)}</button></header><p class="px-address">${escape(r.scheme.toUpperCase()+' · '+r.host+':'+r.port)}</p><div class="px-status">${health(r)}<span>${r.latest?.ok?Math.round(r.latest.latency_ms)+' ms':'—'}</span></div><div class="px-note">${admissions[r.admission]}${r.pending_removal?' · 订阅待移除':''}</div><div class="px-load">${r.unique_accounts} <small>个上游账号</small></div><div class="px-note">${Object.entries(r.tiers).map(([k,n])=>escape(k)+' '+n).join(' · ')||'暂无账号绑定'}</div>${samples(r)}<div class="px-note">${date(r.latest?.ts)}</div><footer>${button('test','检测',r.id)}${button('detail','详情',r.id)}${r.unique_accounts?button('migrate','迁移',r.id):''}</footer></article>`).join('')}</div>`:
      `<div class="px-table-wrap"><table class="px-table"><thead><tr><th>选择</th><th>节点 / 协议</th><th>健康</th><th>新增分配</th><th>账号</th><th>延迟</th><th>地区（填写）</th><th>最后检测</th></tr></thead><tbody>${pageRows.map(r=>`<tr><td>${check(r)}</td><td><button data-action="detail" data-id="${r.id}">${escape(r.alias)}</button><br><small>${escape(r.scheme)}</small></td><td>${health(r)}</td><td>${admissions[r.admission]}</td><td>${r.unique_accounts}</td><td>${r.latest?.ok?Math.round(r.latest.latency_ms)+' ms':'—'}</td><td>${escape(r.country||'未知')}</td><td>${date(r.latest?.ts)}</td></tr>`).join('')}</tbody></table></div>`;
    $('#px-list').querySelectorAll('[data-select]').forEach(i=>i.onchange=()=>{i.checked?chosen.add(i.dataset.select):chosen.delete(i.dataset.select);selection();});selection();
  }
  async function test(ids){if(!ids.length)throw Error('请先选择节点');const t=await request(cfg.root+'/api/nodes/test',{node_ids:ids.join(',')});await refresh();tasks(t.task_id);}
  function detail(id,tab='overview'){
    const r=model.rows.find(r=>r.id===id);if(!r)return;
    let html=`<p class="px-note">${escape(r.id)} · ${escape(r.scheme.toUpperCase())}</p><nav class="px-tabs">${[['overview','概况'],['accounts','绑定账号'],['history','检测记录'],['events','操作记录']].map(([k,t])=>`<button data-action="tab" data-id="${id}" data-tab="${k}" aria-selected="${tab===k}">${t}</button>`).join('')}</nav>`;
    if(tab==='overview')html+=`<div class="px-status">${health(r)}<span>${admissions[r.admission]}</span></div><dl class="px-facts">${[['入口（凭据已隐藏）',r.entry],['探测延迟',r.latest?.ok?Math.round(r.latest.latency_ms)+' ms':'未知 / 失败'],['填写地区',r.country||'未知'],['探测出口地区',r.latest?.country||'未知'],['最后检测',date(r.latest?.ts)],['配置绑定',r.unique_accounts+' 个账号 / '+r.bound_account_count+' 份凭据']].map(([k,v])=>`<div><dt>${k}</dt><dd>${escape(v)}</dd></div>`).join('')}</dl><p>检测只代表网络及目标站点可达。账号业务状态请在绑定账号中查看。</p><div class="px-actions">${button('test','重新检测',id)}${button('toggle',r.disabled?'启用新增':'暂停新增',id)}${button('edit','编辑信息',id)}${button('migrate','迁移账号',id)}</div><h3>最近24小时检测记录</h3>${samples(r)}<p class="px-note">${r.history.length?'最多展示20次，完整历史保留7天。':'尚无记录，不补造历史点。'}</p><h3>维护</h3><p>${escape(r.note||'无备注')}</p>${button('credentials','更新凭据',id)} ${button('reveal','按需查看凭据',id)} ${button('delete','清理此节点',id)}`;
    if(tab==='accounts')html+=`<p>按上游身份合并凭据；这是配置绑定关系，不代表在线人数。</p>${r.accounts.map(a=>`<div class="px-account"><a href="${escape(a.href)}">${escape(a.email)}</a><p>${escape(a.tier)} · 账号状态 ${escape(a.health)} · ${a.anons.length} 份凭据</p></div>`).join('')||'<p>暂无账号绑定。</p>'}${button('migrate','选择账号迁移',id)} ${button('assign','分配账号',id)}`;
    if(tab==='history')html+=`<p>最近24小时最多20次；记录自新版上线开始积累。</p>${r.history.map(h=>`<div class="px-event">${date(h.ts)} · ${h.ok?'✓ 检测通过':'! '+escape(h.error)}<p class="px-note">第 ${h.tier} 层 · ${h.ok?Math.round(h.latency_ms)+' ms':'失败'}${h.status?' · HTTP '+h.status:''}</p></div>`).join('')||'<p>暂无记录。</p>'}`;
    if(tab==='events')html+=model.events.filter(e=>e.from_id===id||e.to_id===id).map(e=>`<div class="px-event">${date(e.at)} · ${escape(e.actor)}<p>${escape(e.from_id)} → ${escape(e.to_id)} · ${e.accounts.length} 份凭据</p><p>${escape(e.reason)}</p></div>`).join('')||'<p>暂无迁移记录。</p>';
    if(tab==='history')html+=button('history-all','查看最近7天记录',id);
    open(r.alias,html);
  }
  function tasks(active){
    open('检测任务',model.tasks.map(t=>`<section class="px-task"><strong>${taskLabels[t.status]||t.status} · ${t.done} / ${t.total}</strong><p class="px-note">${date(t.created_at)} · ${escape(t.task_id)}</p><progress value="${t.done}" max="${t.total}"></progress><div>${['queued','running'].includes(t.status)?button('cancel-task','取消未开始项',t.task_id):button('retry-task','重试未完成或失败项',t.task_id)}</div><details ${t.task_id===active?'open':''}><summary>逐项结果</summary>${t.results.map(r=>`<p>${escape(model.rows.find(n=>n.id===r.id)?.alias||r.id)} · ${escape(r.latency_display)} · ${escape(r.state_display||'')}</p>`).join('')}</details></section>`).join('')||'<p>暂无检测任务。选中节点即可开始批量检测。</p>');
    body.insertAdjacentHTML('afterbegin',button('tasks-refresh','重新读取任务'));
    if(model.tasks.some(t=>['running','queued'].includes(t.status)))timer=setTimeout(async()=>{try{await refresh();if(dialog.open)tasks(active);}catch(e){$('#px-dialog-message').textContent='读取中断，任务仍在后台执行。点击重新读取任务即可恢复：'+e.message;}},2000);
  }
  function importForm(){open('导入节点',`<form id="px-import"><p>支持粘贴和文本文件。相同身份更换密码会更新原节点，检测通过后才接新账号。</p><label>默认协议<select name="default_scheme"><option>socks5h</option><option>socks5</option><option>http</option><option>https</option></select></label><label>粘贴代理清单<textarea name="content" rows="8" placeholder="每行一条代理连接串"></textarea></label><label>或上传文件（最多4 MiB）<input name="file" type="file" accept=".txt,.csv,.text,.list,.conf"></label><button class="btn btn-sm" type="submit">解析并预览</button></form><div id="px-import-result"></div>`);
    $('#px-import').addEventListener('input',()=>$('#px-import-result').replaceChildren());
    $('#px-import').onsubmit=async e=>{e.preventDefault();const f=e.currentTarget,data=new FormData(f);data.set('csrf_token',csrf());data.set('phase','preview');const submit=f.querySelector('button');submit.disabled=true;
      try{const response=await fetch(cfg.path+'/import',{method:'POST',body:data,credentials:'same-origin'}),p=await response.json();if(!response.ok)throw Error(p.detail);
        $('#px-import-result').innerHTML=`<h3>导入预览</h3><p>新增 ${p.counts.created} · 更新 ${p.counts.changed} · 重复 ${p.counts.skipped} · 无效 ${p.counts.failed}</p><div>${p.items.map(i=>`<p>${i.line}. ${escape(i.alias||i.raw)} · ${escape({created:'新增',changed:'更新（含凭据或备注变化）',skipped:'重复',failed:'无效'}[i.action])} ${escape(i.message)}</p>`).join('')}</div><a href="${escape(p.report_url)}">下载脱敏报告</a><p><button class="btn btn-sm" id="px-import-commit">确认导入并检测</button></p>`;
        const importKey=crypto.randomUUID();
        $('#px-import-commit').onclick=async ev=>{ev.target.disabled=true;try{const c=await request(cfg.path+'/import',{phase:'commit',preview_id:p.preview_id,idempotency_key:importKey});const ids=c.items.filter(i=>i.action!=='failed').map(i=>i.id);await refresh();if(ids.length)await test(ids);else $('#px-dialog-message').textContent='没有可导入的节点';}catch(err){$('#px-dialog-message').textContent=err.message;ev.target.disabled=false;}};
      }catch(err){$('#px-dialog-message').textContent=err.message;}finally{submit.disabled=false;}};
  }
  function migrate(id){const r=model.rows.find(r=>r.id===id);if(!r?.accounts.length)throw Error('此节点没有绑定账号');const targets=model.rows.filter(n=>n.id!==id&&n.assignable).sort((a,b)=>a.unique_accounts-b.unique_accounts);
    open('迁移账号',`<form id="px-migrate"><p>来源：${escape(r.alias)}。同一上游账号的凭据一起迁移；正在聊天或研究的账号需要先等待结束。</p><h3>选择账号</h3>${r.accounts.map(a=>`<label><input type="checkbox" name="selected" value="${a.anons[0]}" checked> ${escape(a.email)} · ${escape(a.tier)}</label>`).join('')}<label>目标节点（优先显示绑定较少的节点）<select name="to_id" required>${targets.map(n=>`<option value="${n.id}">${escape(n.alias)} · ${n.unique_accounts} 个账号 · ${n.latest?.ok?Math.round(n.latest.latency_ms)+' ms':'未检测'}</option>`).join('')}</select></label><label>原因<input name="reason" required placeholder="例如：原出口持续连接失败"></label><button class="btn btn-sm" type="submit" ${targets.length?'':'disabled'}>预览迁移</button></form><div id="px-migration-preview"></div>`);
    $('#px-migrate').addEventListener('input',()=>$('#px-migration-preview').replaceChildren());
    $('#px-migrate').onsubmit=async e=>{e.preventDefault();const f=e.currentTarget,selected=[...f.querySelectorAll('input:checked')].map(i=>i.value).join(',');if(!selected){$('#px-dialog-message').textContent='请至少选择一个账号';return;}const fields={phase:'preview',from_id:id,to_id:f.elements.to_id.value,reason:f.elements.reason.value,selected};try{const p=await request(cfg.root+'/api/nodes/migrate',fields);$('#px-migration-preview').innerHTML=`<h3>确认影响范围</h3><p>本次迁移 ${p.unbind_count} 份凭据。目标迁移后承载 ${p.target_will_carry} 份凭据。其他账号不会补分配或迁移。</p><p>${escape(p.from_alias)} → ${escape(p.to_alias)}</p><button class="btn btn-sm" id="px-migrate-commit">确认迁移</button>`;
      $('#px-migrate-commit').onclick=async ev=>{ev.target.disabled=true;try{const done=await request(cfg.root+'/api/nodes/migrate',{...fields,phase:'commit',preview_token:p.preview_token});await refresh();open('迁移完成',`<p>已迁移 ${done.moved} 份凭据。配置绑定已保存，可在目标节点检查网络。</p>${button('detail','查看目标',fields.to_id)}`);}catch(err){$('#px-dialog-message').textContent=err.message;ev.target.disabled=false;}};
    }catch(err){$('#px-dialog-message').textContent=err.message;}};
  }
  function edit(id){const r=model.rows.find(r=>r.id===id),fields=[['alias','别名',r.alias],['note','备注',r.note],['country','填写地区',r.country],['ptype','节点类型',r.proxy_type],['provider','供应商',r.provider],['tags','标签（逗号分隔）',r.tags.join(',')],['group','分组',r.group]];open('编辑节点',`<form id="px-edit">${fields.map(([k,t,v])=>`<label>${t}<input name="${k}" value="${escape(v)}"></label>`).join('')}<button class="btn btn-sm">保存</button></form>`);$('#px-edit').onsubmit=async e=>{e.preventDefault();try{await request(cfg.path+'/edit',{...Object.fromEntries(new FormData(e.currentTarget)),node_id:id});await refresh();detail(id);}catch(err){$('#px-dialog-message').textContent=err.message;}};}
  function cleanup(ids){const rows=model.rows.filter(r=>ids.includes(r.id));open('清理预览',`<p>有绑定的节点必须先迁移，单次失败不会自动删除。删除前保存受控恢复记录。</p>${rows.map(r=>`<div class="px-event"><strong>${escape(r.alias)}</strong><p>${r.unique_accounts} 个账号 · ${date(r.latest?.ts)} · ${escape(r.error||labels[r.health])}</p>${r.unique_accounts?button('migrate','先迁移账号',r.id):''}</div>`).join('')}<label>删除原因<input id="px-delete-reason" required></label><button class="btn btn-sm" id="px-delete-confirm">确认删除 ${rows.filter(r=>!r.unique_accounts).length} 个未绑定节点</button>`);$('#px-delete-confirm').onclick=async e=>{const reason=$('#px-delete-reason').value.trim();if(!reason){$('#px-dialog-message').textContent='请填写删除原因';return;}e.target.disabled=true;const failures=[];for(const r of rows.filter(r=>!r.unique_accounts)){try{await request(cfg.path+'/delete',{node_id:r.id,confirm:r.id,reason});}catch(err){failures.push(r.alias+': '+err.message);}}await refresh();open('清理结果',`<p>${failures.length?escape(failures.join('；')):'已完成。仍有绑定的节点已保留。'}</p>`);};}
  function exportSelected(){const rows=model.rows.filter(r=>chosen.has(r.id));const csv=[['ID','节点','协议','入口（脱敏）','健康','账号数'],...rows.map(r=>[r.id,r.alias,r.scheme,r.entry,labels[r.health],r.unique_accounts])].map(r=>r.map(c=>'"'+String(c).replaceAll('"','""')+'"').join(',')).join('\r\n');const url=URL.createObjectURL(new Blob(['\uFEFF'+csv],{type:'text/csv'})),a=document.createElement('a');a.href=url;a.download='proxy-nodes.csv';a.click();URL.revokeObjectURL(url);}
  function credentials(id){open('更新代理凭据',`<p>保持节点身份与账号绑定不变；保存后进行检测。</p><form id="px-credentials"><label>新密码<input name="password" type="password" required autocomplete="new-password"></label><button class="btn btn-sm">保存并检测</button></form>`);$('#px-credentials').onsubmit=async e=>{e.preventDefault();const b=e.currentTarget.querySelector('button');b.disabled=true;try{const result=await request(cfg.root+'/api/nodes/credentials',{node_ids:id,password:e.currentTarget.elements.password.value});await refresh();open('凭据已更新',`<p>检测通过 ${result.passed}，失败 ${result.failed}。账号绑定保持不变。</p>`);}catch(err){$('#px-dialog-message').textContent=err.message;b.disabled=false;}};}
  function assign(id){open('分配账号',`<form id="px-assign"><label>账号<select name="account">${model.accounts.map(a=>`<option value="${a.anons[0]}">${escape(a.email)} · ${escape(a.tier)}</option>`).join('')}</select></label><label>方式<select name="mode"><option value="manual">当前节点</option><option value="auto">自动（绑定较少优先）</option><option value="rule">按最小延迟</option></select></label><button class="btn btn-sm">确认分配</button></form>`);$('#px-assign').onsubmit=async e=>{e.preventDefault();try{await request(cfg.root+'/api/nodes/assign',{...Object.fromEntries(new FormData(e.currentTarget)),node_id:id,rule:'min_latency'});await refresh();detail(id,'accounts');}catch(err){$('#px-dialog-message').textContent=err.message;}};}
  document.addEventListener('click',async e=>{const b=e.target.closest('[data-action]');if(!b)return;const a=b.dataset.action,id=b.dataset.id;b.disabled=true;try{
    if(a==='refresh')await refresh();if(a==='view'){view=view==='cards'?'table':'cards';localStorage.setItem('proxy-view',view);renderList();}
    if(a==='reset'){fields.filter(k=>!['sort','size'].includes(k)).forEach(k=>$('#px-'+k).value='');$('#px-tier').querySelectorAll('input').forEach(i=>i.checked=false);changed();}
    if(a==='prev'){page=Math.max(1,page-1);renderList();}if(a==='next'){page++;renderList();}
    if(a==='health')setFilter('#px-health',id);
    if(a==='summary'){$('[data-action=reset]').click();if(id!=='all')setFilter('#px-health',id==='healthy'?'healthy':'attention');}
    if(a==='select-all'){filtered.forEach(r=>chosen.add(r.id));renderList();}if(a==='clear'){chosen.clear();renderList();}
    if(a==='detail')detail(id);if(a==='tab')detail(id,b.dataset.tab);if(a==='migrate')migrate(id);if(a==='edit')edit(id);if(a==='assign')assign(id);
    if(a==='test'||a==='test-selected')await test(a==='test'?[id]:[...chosen]);
    if(a==='tasks')tasks();if(a==='import')importForm();if(a==='credentials')credentials(id);
    if(a==='tasks-refresh'){await refresh();tasks();}
    if(a==='migrate-selected')open('选择迁移来源',model.rows.filter(r=>chosen.has(r.id)&&r.unique_accounts).map(r=>`<div class="px-event">${escape(r.alias)} · ${r.unique_accounts} 个账号 ${button('migrate','选择账号与目标',r.id)}</div>`).join('')||'<p>所选节点没有绑定账号。</p>');
    if(a==='toggle'||a==='pause'||a==='enable'){const ids=a==='toggle'?[id]:[...chosen];const failed=[];for(const key of ids){try{await request(cfg.path+'/disable',{node_id:key,disabled:String(a==='toggle'?!model.rows.find(r=>r.id===key).disabled:a==='pause')});}catch(err){failed.push(err.message);}}await refresh();if(a==='toggle')detail(id);note(failed.length?failed.join('；'):'新增分配设置已更新',!!failed.length);}
    if(a==='cancel-task'){await request(cfg.tasks+id+'/cancel',{});await refresh();tasks(id);}
    if(a==='retry-task'){const t=model.tasks.find(t=>t.task_id===id),passed=new Set(t.results.filter(r=>r.latency_state==='ok').map(r=>r.id));const ids=t.node_ids.filter(n=>!passed.has(n)&&model.rows.some(r=>r.id===n));if(ids.length)await test(ids);else $('#px-dialog-message').textContent='没有需要重试的节点';}
    if(a==='delete'||a==='cleanup')cleanup(a==='delete'?[id]:[...chosen]);if(a==='export')exportSelected();
    if(a==='reveal'){if(confirm('即将显示此节点的明文凭据，操作会记录审计。继续？')){const r=await request(cfg.path+'/reveal',{node_id:id});open('节点凭据',`<p>查看后请关闭此窗口。</p><textarea readonly rows="3">${escape(r.proxy_url||r.url||r.value||'')}</textarea>`);}}
    if(a==='advanced'){open('更多维护工具',`<p>保留原有订阅与导出能力；账号分配、凭据更新在节点详情中完成。</p><div class="px-actions">${button('tool','订阅更新','subscription')}${button('tool','完整 / 筛选 / 凭据导出','export')}${button('trash','已移除节点')}</div>`);}
    if(a==='tool'){
      open(id==='subscription'?'订阅更新':'导出节点',`<iframe title="代理维护工具" src="${cfg.path}?legacy=1"></iframe>`);
      body.querySelector('iframe').onload=ev=>{const doc=ev.target.contentDocument,section=doc.querySelector(id==='subscription'?'.admin-subscription':'.admin-export');if(section){doc.body.replaceChildren(section);doc.body.style.padding='16px';}else $('#px-dialog-message').textContent='维护工具加载失败，请刷新重试';};
    }
    if(a==='trash')open('已移除节点',model.deleted.map(r=>`<section class="px-event">${escape(r.alias)} · ${date(r.at)} ${button('restore','恢复并检测',r.id)}</section>`).join('')||'<p>暂无恢复记录。仅保留新版操作移除的节点。</p>');
    if(a==='restore'){await request(cfg.path+'/restore',{node_id:id});await refresh();await test([id]);}
    if(a==='history-all'){const result=await request(cfg.root+'/api/nodes/'+id+'/history');open('最近7天检测记录',result.rows.map(h=>`<div class="px-event">${date(h.ts)} · ${h.ok?'✓ '+Math.round(h.latency_ms)+' ms':'! '+escape(h.error)} · 第 ${h.tier} 层</div>`).join('')||'<p>暂无记录。</p>');}
  }catch(err){if(dialog.open)$('#px-dialog-message').textContent=err.message;else note(err.message,true);}finally{b.disabled=false;}});
  (async()=>{try{await refresh();const query=new URLSearchParams(location.search);fields.forEach(k=>{if(query.has(k))$('#px-'+k).value=query.get(k);});$('#px-tier').querySelectorAll('input').forEach(i=>i.checked=(query.get('tiers')||'').split(',').includes(i.value));renderList();if(query.get('node'))detail(query.get('node'));if(query.get('egress')){const r=model.rows.find(r=>r.egress===query.get('egress'));if(r)detail(r.id);else note('此账号记录的出口已不在当前代理池中',true);}}catch(e){/* refresh preserves the previous data and displays the failure */}})();
})();
