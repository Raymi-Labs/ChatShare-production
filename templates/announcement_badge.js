/* Per-user announcement reads live on the server, never in shared browser storage. */
(() => {
  'use strict';
  const dot = document.querySelector('[data-announcement-dot]');
  if (!dot) return;
  let busy = false, acknowledged = false, stopped = false;
  let channel;
  try { channel = new BroadcastChannel('chatshare-announcement-reads'); } catch (_) {}
  function show(unread) { dot.hidden = !unread; }
  async function sync() {
    if (busy || stopped || document.visibilityState !== 'visible' || document.prerendering) return;
    busy = true;
    try {
      const ids = [...document.querySelectorAll('main [data-announcement-id]')].map(node => node.dataset.announcementId);
      const reading = /^\/announcements(?:\/[^/]+)?$/.test(location.pathname);
      const csrf = document.querySelector('form[action="/signout"] input[name="csrf_token"]')?.value;
      const mark = reading && !acknowledged && ids.length && csrf;
      let response;
      if (mark) {
        const body = new URLSearchParams({csrf_token:csrf});
        ids.forEach(id => body.append('announcement_id', id));
        response = await fetch('/api/user/announcements/seen', {method:'POST',body,credentials:'same-origin',cache:'no-store'});
      } else {
        response = await fetch('/api/user/announcements/unread', {credentials:'same-origin',cache:'no-store'});
      }
      if (!response.ok) return; // Failed reads retain the red dot and retry on the next visible check.
      const state = await response.json();
      if (typeof state.unread !== 'boolean' || stopped) return;
      show(state.unread);
      if (mark) { acknowledged = true; channel?.postMessage({kind:'read'}); }
    } catch (_) { /* Offline state cannot acknowledge unseen announcements. */ }
    finally { busy = false; }
  }
  channel && (channel.onmessage = () => sync());
  window.addEventListener('focus', sync);
  document.addEventListener('visibilitychange', sync);
  document.addEventListener('prerenderingchange', sync);
  const timer = setInterval(sync, 30000);
  window.addEventListener('pagehide', () => { stopped = true; clearInterval(timer); channel?.close(); });
  sync();
})();
