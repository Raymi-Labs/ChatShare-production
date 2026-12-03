/* Recover the observed empty/failed core CSS once; never reload Chat or its draft. */
(() => {
  const states = new WeakMap();
  let notice, waiting = false;
  function isLocalStyle(link) {
    if (!(link instanceof HTMLLinkElement) || !link.matches('[rel="stylesheet"][href]')) return false;
    const url = new URL(link.href, location.href);
    return url.origin === location.origin && /^\/(?:cdn\/)?assets\/[A-Za-z0-9_./-]+\.css$/.test(url.pathname);
  }
  function hasRules(link) {
    try { return !!link.sheet?.cssRules.length; } catch (_) { return false; }
  }
  function check() {
    const links = [...document.querySelectorAll('link[rel="stylesheet"][href]')].filter(isLocalStyle);
    for (const link of links) {
      const state = states.get(link);
      // No event means pending, even after a long wait. Changing href would
      // cancel that request, so retry only a completed failure or empty sheet.
      if (!state || state.retried || state.result === 'pending' || hasRules(link)) continue;
      state.retried = true;
      state.result = 'pending';
      const url = new URL(link.href);
      url.searchParams.set('chatshare_recover', '1');
      link.href = url.href;
    }
    const roots = links.filter(link => /\/root-[^/]+\.css$/.test(new URL(link.href).pathname));
    if (!roots.length || roots.some(hasRules)) {
      notice?.remove();
      notice = null;
      return;
    }
    const recovering = links.some(link => states.get(link)?.retried);
    if (!document.body || (!waiting && !recovering)) return;
    if (!notice) {
      notice = document.createElement('aside');
      notice.setAttribute('role', 'status');
      Object.assign(notice.style, {position:'fixed',bottom:'20px',left:'20px',zIndex:'2147483647',
        background:'#fff',color:'#222',padding:'16px',border:'1px solid #bbb',borderRadius:'12px',font:'14px/1.6 sans-serif'});
      document.body.append(notice);
    }
    const failed = roots.every(link => {
      const state = states.get(link);
      return state?.retried && state.result !== 'pending';
    });
    if (!failed) {
      notice.textContent = recovering ? '正在恢复页面样式，请稍候…' : '页面样式仍在加载，请稍候…';
      return;
    }
    notice.textContent = '页面样式未能加载。请重新加载，或返回 Dashboard 后再次进入。 ';
    const retry = document.createElement('a');
    retry.href = location.href; retry.textContent = '重新加载';
    const home = document.createElement('a');
    home.href = __CHATSHARE_DASHBOARD_URL__; home.textContent = '返回 Dashboard';
    notice.append(retry, document.createTextNode(' · '), home);
  }
  // This script is injected before the stylesheet links. Capture their
  // non-bubbling events, including a retry that completes after a long delay.
  function settled(event) {
    const link = event.target;
    if (!isLocalStyle(link)) return;
    const state = states.get(link) || {retried:false};
    state.result = event.type;
    states.set(link, state);
    check();
  }
  document.addEventListener('load', settled, true);
  document.addEventListener('error', settled, true);
  if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', check, {once:true});
  else check();
  // Pending CSS can delay DOMContentLoaded. This is a notice, not a deadline.
  setTimeout(() => { waiting = true; check(); }, 10000);
})();
