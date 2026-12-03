/* Serialize only anonymous identity establishment; never store credentials in JS. */
'use strict';
for (const form of document.querySelectorAll('form[action^="/enter/"]:not([data-authenticated-entry])')) {
  form.addEventListener('submit', async event => {
    event.preventDefault();
    const status = document.getElementById('entry-status');
    const button = form.querySelector('button');
    button.disabled = true;
    try {
      if (!navigator.locks) throw new Error('unsupported');
      await navigator.locks.request('chatshare-anonymous-entry', async () => {
        const response = await fetch('/identity', {method: 'POST', credentials: 'same-origin'});
        if (!response.ok) throw new Error('unavailable');
        // No other tab can create a competing identity after this cookie lands.
        HTMLFormElement.prototype.submit.call(form);
      });
    } catch (error) {
      status.textContent = error.message === 'unsupported'
        ? '请使用支持安全匿名身份的新版浏览器。'
        : '暂时无法进入，请稍后重试。';
      button.disabled = false;
    }
  });
}

document.getElementById('account-search')?.addEventListener('input', event => {
  const query = event.target.value.trim().toLowerCase();
  for (const row of document.querySelectorAll('[data-account-name]')) row.hidden = !row.dataset.accountName.toLowerCase().includes(query);
  for (const group of document.querySelectorAll('.account-group')) group.hidden = Boolean(query) && !group.querySelector('[data-account-name]:not([hidden])');
  document.getElementById('search-empty').hidden = !query || Boolean(document.querySelector('[data-account-name]:not([hidden])'));
});
for (const button of document.querySelectorAll('.copy-account')) button.addEventListener('click', async () => {
  const value = button.dataset.name + ' ' + new URL(button.dataset.link, location.origin).href;
  try { await navigator.clipboard.writeText(value); document.getElementById('entry-status').textContent = '已复制 ' + button.dataset.name + ' 的账号入口'; }
  catch (_) { document.getElementById('entry-status').textContent = '请收藏账号名称链接，或手动记录：' + value; }
});
document.querySelector('[data-dismiss-transition]')?.addEventListener('click', event => event.target.closest('.transition').remove());
