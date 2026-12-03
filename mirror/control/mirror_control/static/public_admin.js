'use strict';
for (const el of document.querySelectorAll('time[data-unix]')) {
  const seconds = Number(el.dataset.unix);
  el.textContent = seconds ? new Date(seconds * 1000).toLocaleString() : '尚未检查';
}
const form = document.querySelector('[data-st-form]');
let submitting = false;
if (form) form.addEventListener('submit', async event => {
  event.preventDefault();
  if (submitting) return;
  submitting = true;
  const data = new FormData(form);
  form.elements.session_token.value = '';
  const button = form.querySelector('button');
  const status = form.querySelector('[data-submit-status]');
  button.disabled = true;
  status.textContent = '正在提交，请稍候…';
  try {
    const response = await fetch(form.action, {method: 'POST', body: data, credentials: 'same-origin'});
    data.delete('session_token');
    if (!response.ok) throw new Error('rejected');
    location.assign(response.url);
  } catch (_) {
    data.delete('session_token');
    status.textContent = '提交未确认。请先刷新查看导入记录，避免重复提交；需要重试时重新粘贴 ST。';
    button.disabled = false;
    submitting = false;
  }
});
if (document.body.dataset.pending === 'true') setTimeout(() => {
  if (!submitting && !document.querySelector('form[data-dirty]') && (!form || !form.elements.session_token.value)) location.reload();
}, 4000);
window.addEventListener('pageshow', event => { if (event.persisted && form) form.elements.session_token.value = ''; });

for (const f of document.querySelectorAll('form')) f.addEventListener('input',()=>{ f.dataset.dirty='true'; });
const create=document.querySelector('.slot-create');
if(create) for(const box of create.querySelectorAll('[name=tiers]')) box.addEventListener('change',()=>{
 const selected=[...create.querySelectorAll('[name=tiers]:checked')].map(x=>x.value);
 create.querySelector('[data-exclusive]').checked=selected.length===1 && selected[0]==='pro';
});
