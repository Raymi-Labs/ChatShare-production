/* QQ entry remains a normal help link if scripts, storage or the optional API fail. */
(() => {
  'use strict';
  let current = null, timer;
  function csrf() {
    const cookie = document.cookie.split('; ').find(value => value.startsWith('user_csrf='));
    return cookie ? decodeURIComponent(cookie.slice(10)) : document.querySelector('[name=csrf_token]')?.value || '';
  }
  async function record(event) {
    const response = await fetch('/api/user/community', {method:'POST', credentials:'same-origin',
      cache:'no-store', signal:AbortSignal.timeout(6000),
      body:new URLSearchParams({event, csrf_token:csrf()})});
    if (!response.ok) throw new Error('community unavailable');
    return response.json();
  }
  function track(event) { void record(event).catch(() => {}); }
  function refresh(root) {
    clearTimeout(timer);
    const dialog = root.querySelector('#community-join-dialog');
    current = dialog;
    if (!dialog || dialog.dataset.bound || typeof dialog.showModal !== 'function') return;
    dialog.dataset.bound = '1';
    const status = dialog.querySelector('[data-community-status]');
    let opener, attempted = false, manualOpened = false;
    const authenticated = dialog.dataset.authenticated === '1';
    const trackHere = event => { if (authenticated) track(event); };
    function show(button) {
      if (!dialog.isConnected || dialog.open) return;
      opener = button || document.activeElement;
      const qr = dialog.querySelector('[data-community-qr]');
      qr.src = qr.dataset.src;
      status.textContent = '';
      dialog.showModal();
    }
    dialog.addEventListener('close', () => { if (opener?.isConnected) opener.focus({preventScroll:true}); });
    dialog.querySelectorAll('[data-community-close]').forEach(button => button.addEventListener('click', () => dialog.close()));
    dialog.querySelector('[data-community-joined]')?.addEventListener('click', async event => {
      const button = event.currentTarget; button.disabled = true;
      try { await record('joined'); if (dialog.isConnected) dialog.close(); }
      catch (_) { status.textContent = '未能保存“不再提醒”。请稍后重试，或先关闭弹窗。'; }
      finally { button.disabled = false; }
    });
    dialog.querySelector('[data-community-copy]').addEventListener('click', async () => {
      const number = dialog.querySelector('#community-number');
      try { await navigator.clipboard.writeText(number.value); status.textContent = '群号已复制，到 QQ 搜索群即可加入。'; trackHere('copy'); }
      catch (_) { number.focus(); number.select(); status.textContent = '请长按或按复制快捷键，复制已选中的群号。'; }
    });
    dialog.querySelectorAll('[data-community-event]').forEach(link => link.addEventListener('click', () => trackHere(link.dataset.communityEvent)));
    dialog.querySelector('[data-community-qr]').addEventListener('error', () => { status.textContent = '二维码暂未加载，请复制群号或点击“打开 QQ 加群”。'; });
    root.querySelectorAll('[data-community-open]').forEach(link => link.addEventListener('click', event => {
      if (event.button !== 0 || event.ctrlKey || event.metaKey || event.shiftKey || event.altKey) return;
      event.preventDefault(); manualOpened = true; attempted = true; clearTimeout(timer); show(link); trackHere('manual');
    }));
    async function auto() {
      if (attempted || current !== dialog || !dialog.isConnected || document.hidden || document.prerendering || dialog.dataset.autoCommunity !== '1') return;
      if (document.querySelector('dialog[open]') || document.activeElement?.matches('input,textarea,select')) return;
      attempted = true;
      try {
        const value = await record('claim');
        if (value.show && !manualOpened && current === dialog && dialog.isConnected && !document.hidden && !document.querySelector('dialog[open]')) show();
      } catch (_) { /* Chat remains available; permanent group links still work. */ }
    }
    timer = setTimeout(auto, 1000);
    const visible = () => { if (!dialog.isConnected) document.removeEventListener('visibilitychange', visible); else if (!document.hidden) void auto(); };
    document.addEventListener('visibilitychange', visible);
  }
  window.addEventListener('pagehide', () => { clearTimeout(timer); current?.close(); current = null; });
  window.ChatshareCommunity = {refresh};
})();
