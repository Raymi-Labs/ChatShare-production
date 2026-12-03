(() => {
  const config = __CHATSHARE_CONTINUITY__;
  if (!config || (!config.legacy && !Object.keys(config.routes).length)) return;
  const cid = path => /^\/c\/([a-f0-9-]{36})\/?$/i.exec(path)?.[1] || '';
  const group = path => config.routes[cid(path)] || '';
  const fetchOriginal = window.fetch.bind(window);
  window.fetch = function(input, init) {
    const url = new URL(input instanceof Request ? input.url : input, location.href);
    if (url.origin === location.origin && /^\/(backend-(api|alt)|api)\//.test(url.pathname)) {
      const headers = new Headers(init?.headers || (input instanceof Request ? input.headers : undefined));
      const parent = cid(location.pathname);
      if (parent) headers.set('X-Chatshare-Conversation', parent);
      else headers.delete('X-Chatshare-Conversation');
      return fetchOriginal(input, {...init, headers});
    }
    return fetchOriginal(input, init);
  };
  // A full document transition replaces account-scoped model/bootstrap caches.
  // Never switch cookies or global backend bindings when another tab navigates.
  document.addEventListener('click', event => {
    const link = event.target instanceof Element && event.target.closest('a[href]');
    if (!link || event.button !== 0 || event.ctrlKey || event.metaKey || event.shiftKey || event.altKey) return;
    const url = new URL(link.href, location.href);
    if (url.origin === location.origin && (url.pathname === '/' || cid(url.pathname)) && group(url.pathname) !== config.active) {
      event.preventDefault(); event.stopImmediatePropagation(); location.assign(url.href);
    }
  }, true);
  for (const method of ['pushState', 'replaceState']) {
    const original = history[method].bind(history);
    history[method] = function(state, unused, url) {
      if (url != null) {
        const next = new URL(url, location.href);
        if (next.origin === location.origin && (next.pathname === '/' || cid(next.pathname)) && group(next.pathname) !== config.active) {
          location.assign(next.href); return;
        }
      }
      return original(state, unused, url);
    };
  }
  addEventListener('popstate', () => { if (group(location.pathname) !== config.active) location.reload(); });
  if (!config.legacy) return;
  function showNotice() {
    const form = document.querySelector('#prompt-textarea')?.closest('form');
    if (!form || document.getElementById('chatshare-continuation-notice')) return;
    const notice = document.createElement('p');
    notice.id = 'chatshare-continuation-notice'; notice.setAttribute('role', 'note');
    notice.style.cssText = 'font-size:12px;line-height:1.6;margin:6px 12px;text-align:center;color:var(--text-secondary,#646464)';
    notice.textContent = `试用历史 · 仍由原 ${config.tier === 'pro' ? 'Pro' : 'Plus'} 试用账号服务，受原账号额度与可用性限制。`;
    const link = document.createElement('a'); link.href = '/'; link.textContent = ' 新对话使用当前套餐';
    link.style.cssText = 'text-decoration:underline;color:inherit'; notice.appendChild(link); form.appendChild(notice);
  }
  function start() { showNotice(); new MutationObserver(showNotice).observe(document.body, {childList:true,subtree:true}); }
  if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', start, {once:true}); else start();
})();
