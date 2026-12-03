(() => {
  const clock = stamp => new Date(stamp * 1000).toLocaleString('zh-CN', {timeZone:'Asia/Shanghai',hour12:false});
  function render(root, value) {
    const known = Number.isInteger(value.available);
    root.querySelector('[data-quota-summary]').textContent = known ? `${value.available} 次可用${value.status !== 'measured' ? ' · 待同步' : ''}` : '待同步';
    root.querySelector('[data-quota-detail]').textContent = known
      ? `本周期获配 ${value.allocated} 次，已用 ${value.consumed} 次，进行中 ${value.reserved} 次。预计恢复 ${clock(value.reset_at)}（北京时间）；同步于 ${clock(value.observed_at)}。`
      : '尚未取得可信额度。同步不会发送消息，也不会开始研究。';
  }
  async function refreshVisible() {
    if(document.hidden)return;
    await Promise.all([...document.querySelectorAll('[data-feature-quota]')].map(async root=>{
      try {
        const response=await fetch('/api/feature-quotas/'+encodeURIComponent(root.dataset.featureQuota));
        if(response.ok)render(root,await response.json());
      }catch{ /* Keep the last labelled observation; never replace it with zero. */ }
    }));
  }
  setInterval(refreshVisible,30000);
  document.addEventListener('visibilitychange',refreshVisible);
  if(document.readyState==='loading')document.addEventListener('DOMContentLoaded',refreshVisible,{once:true});
  else refreshVisible();
  document.addEventListener('click', async event => {
    const button=event.target.closest('[data-quota-sync]');if(!button)return;
    const root=button.closest('[data-feature-quota]'),status=root.querySelector('[data-quota-status]');
    const uri='/api/feature-quotas/'+encodeURIComponent(root.dataset.featureQuota);
    button.disabled=true;status.textContent='正在同步…';
    try {
      const r=await fetch(uri+'/sync',{method:'POST',headers:{'X-CSRF-Token':root.dataset.csrf}});
      const value=await r.json();
      if(!r.ok)throw new Error(value.detail||'同步失败，请稍后重试。');
      render(root,value);status.textContent='已同步';
    }catch(error){status.textContent=error.message||'同步失败，请稍后重试。';}
    finally{button.disabled=false;}
  });
})();
