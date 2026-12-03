'use strict';
for (const form of document.querySelectorAll('[data-campaign-form]')) {
  form.addEventListener('submit', async event => {
    event.preventDefault(); if (form.dataset.busy) return;
    if (form.dataset.confirm && !window.confirm(form.dataset.confirm)) return;
    const button=form.querySelector('button[type=submit]'), status=form.querySelector('[role=status]');
    const data=Object.fromEntries(new FormData(form));
    for (const el of form.querySelectorAll('[data-number]')) data[el.name]=Number(el.value);
    for (const el of form.querySelectorAll('[data-beijing]')) data[el.name]=Math.floor(new Date(el.value+'+08:00').getTime()/1000);
    form.dataset.busy='1'; button.disabled=true; status.textContent='正在处理，请勿重复提交…';
    try {
      const response=await fetch(form.action,{method:'POST',headers:{'content-type':'application/json','x-csrf-token':document.querySelector('meta[name=csrf-token]').content},body:JSON.stringify(data)});
      const result=await response.json(); if(!response.ok) throw new Error((result.message||'操作未完成')+(result.request_id?' 编号：'+result.request_id:''));
      if(form.dataset.next) location.assign(form.dataset.next); else location.reload();
    } catch(error) { status.textContent=error.message+'；可刷新核对结果，不要重复付款。'; button.disabled=false; delete form.dataset.busy; }
  });
}
document.querySelector('[data-copy-invite]')?.addEventListener('click',async()=>{
  const input=document.querySelector('#invite-link'),status=document.querySelector('#copy-status');
  try{await Promise.race([navigator.clipboard.writeText(input.value),new Promise((_,reject)=>setTimeout(()=>reject(new Error('clipboard_timeout')),1500))]);status.textContent='已复制，可发送给好友。';}
  catch{input.focus();input.select();status.textContent='请手动复制选中的链接。';}
});

document.querySelector('[data-campaign-classify]')?.addEventListener('submit',async event=>{
 event.preventDefault();const form=event.target,button=form.querySelector('button'),status=form.querySelector('[role=status]');if(button.disabled)return;
 button.disabled=true;const data=Object.fromEntries(new FormData(form));
 try{const response=await fetch('/api/campaign/users/'+encodeURIComponent(data.uid)+'/classify',{method:'POST',headers:{'content-type':'application/json','x-csrf-token':document.querySelector('meta[name=csrf-token]').content},body:JSON.stringify({excluded:data.classification==='excluded',review_required:data.classification==='review',reason:data.reason})});const result=await response.json();if(!response.ok)throw new Error(result.message||'未完成');status.textContent='资格核验已记录。';}catch(error){status.textContent=error.message;}finally{button.disabled=false;}
});
