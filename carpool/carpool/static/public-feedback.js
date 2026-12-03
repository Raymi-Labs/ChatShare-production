'use strict';
(async()=>{
  const form=document.getElementById('feedback-form'),status=document.getElementById('feedback-status'),button=form.querySelector('button');
  let session;
  try {
    if(!navigator.locks)throw new Error('请使用支持安全匿名身份的新版浏览器。');
    await navigator.locks.request('chatshare-anonymous-entry',async()=>{
      if(!(await fetch('/identity',{method:'POST',credentials:'same-origin'})).ok)throw new Error('匿名身份暂不可用，请刷新重试。');
      const response=await fetch('/feedback/session',{credentials:'same-origin'});
      if(!response.ok)throw new Error('反馈服务暂不可用，请刷新重试。');
      session=await response.json();
    });
    const history=document.getElementById('feedback-history');
    for(const ticket of session.tickets){const li=document.createElement('li'),a=document.createElement('a');a.href='/feedback/'+encodeURIComponent(ticket.id);a.textContent=ticket.id+' · '+({new:'未处理',working:'处理中',resolved:'已解决'}[ticket.status]);li.append(a);history.append(li);}
    if(!session.tickets.length)history.textContent='还没有提交过反馈。';
    status.textContent='';button.disabled=false;
  }catch(error){status.textContent=error.message;return;}
  form.addEventListener('submit',async event=>{
    event.preventDefault();button.disabled=true;status.textContent='正在提交…';
    try{
      const files=document.getElementById('images').files;
      if(files.length>3||[...files].some(f=>f.size>3*1024*1024))throw new Error('最多选择 3 张截图，每张不超过 3 MiB。');
      const data=new FormData(form);data.set('csrf_token',session.csrf_token);data.set('request_key',session.request_key);
      const response=await fetch('/feedback',{method:'POST',body:data,credentials:'same-origin'});
      let result;try{result=await response.json();}catch{throw new Error('提交未确认，请保留内容并重试。');}
      if(!response.ok)throw new Error(typeof result.detail==='string'?result.detail:'提交失败，请稍后重试。');
      location.assign('/feedback/'+encodeURIComponent(result.ticket_id));
    }catch(error){status.textContent=error.message;button.disabled=false;}
  });
})();
