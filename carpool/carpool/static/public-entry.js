/* Serialize only anonymous identity establishment; never store credentials in JS. */
'use strict';
for (const form of document.querySelectorAll('form[action^="/enter/"]')) {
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
