'use strict';
(() => {
  const status = document.getElementById('queue-status');
  async function post(path, body) {
    const response = await fetch(path, {method: 'POST', credentials: 'same-origin', headers: {'Content-Type': 'application/json'}, body: JSON.stringify(body)});
    const result = await response.json();
    if (!response.ok) throw new Error(result.error || '暂时无法处理，请稍后重试。');
    return result;
  }
  const form = document.getElementById('queue-form');
  if (form) form.addEventListener('submit', async event => {
    event.preventDefault();
    const button = form.querySelector('button'); button.disabled = true;
    try {
      const data = new FormData(form);
      status.textContent = (await post('/queue/join', {email: data.get('email'), tier: data.get('tier')})).message;
    } catch (error) { status.textContent = error.message; }
    finally { button.disabled = false; }
  });
  const button = document.getElementById('queue-action');
  if (!button) return;
  const match = location.hash.match(/^#(confirm|claim|cancel)\/([A-Za-z0-9_-]{32}\.[a-f0-9]{64})$/);
  if (!match) return;
  window.addEventListener('hashchange', () => location.reload());
  const [, action, token] = match;
  if (action !== 'cancel') return; // Only old cancellation capabilities remain useful.
  const labels = {confirm: '确认加入预约队列', claim: '领取保留席位', cancel: '取消预约通知'};
  document.getElementById('queue-heading').textContent = labels[action];
  document.getElementById('queue-description').textContent = action === 'claim' ? '请在收到通知后尽快领取。使用原浏览器可保留原聊天身份；邮箱不会恢复其他设备的历史。' : '请点击下方按钮确认操作。';
  button.textContent = labels[action]; button.hidden = false;
  button.addEventListener('click', async () => {
    button.disabled = true;
    try {
      let result;
      if (action === 'claim') {
        if (!navigator.locks) throw new Error('请使用支持安全匿名身份的新版浏览器。');
        result = await navigator.locks.request('chatshare-anonymous-entry', async () => {
          const response = await fetch('/identity', {method: 'POST', credentials: 'same-origin'});
          if (!response.ok) throw new Error('暂时无法建立匿名身份，请重试。');
          return post('/queue/claim', {token});
        });
      } else result = await post('/queue/' + action, {token});
      if (result.redirect) { location.replace(result.redirect); return; }
      status.textContent = result.message;
      if (result.cancel) {
        const link = document.getElementById('queue-cancel');
        link.href = '/queue#cancel/' + result.cancel; link.hidden = false;
      }
      button.hidden = true;
    } catch (error) { status.textContent = error.message; button.disabled = false; }
  });
})();
