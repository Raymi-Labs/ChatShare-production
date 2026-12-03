/* Body-free observations. Never interfere with fetch, inspect bodies or retry. */
(() => {
  if (window.__chatshareDiagnostics || !window.fetch || !window.crypto) return;
  window.__chatshareDiagnostics = true;
  const page = Array.from(crypto.getRandomValues(new Uint8Array(16)), b => b.toString(16).padStart(2, '0')).join('');
  const original = window.fetch.bind(window);
  const endpoint = '/diagnostics/client';
  let sent = 0;
  const seen = new Set();
  function report(category, status = 0, related_request_id = '', operation = 'other') {
    const key = category + ':' + status + ':' + related_request_id + ':' + operation;
    if (sent >= 24 || seen.has(key)) return;
    seen.add(key); sent++;
    original(endpoint, {method: 'POST', credentials: 'same-origin', keepalive: true,
      headers: {'Content-Type': 'application/json', 'X-Chatshare-Page': page},
      body: JSON.stringify({category, status, related_request_id, page_id: page, operation})}).catch(() => {});
  }
  window.fetch = function(input, options) {
    let own = false, settings = options, operation = 'other';
    try {
      const url = new URL(input instanceof Request ? input.url : input, location.href);
      own = url.origin === location.origin && url.pathname !== endpoint;
      if (own) {
        const p = url.pathname;
        operation = p.endsWith('/conversation/init') ? 'init' : p.endsWith('/models') ? 'models' :
          p.startsWith('/chat/') ? 'entry' : /\/conversation\/[^/]+/.test(p) ? 'history' :
          p.endsWith('/conversation') ? 'conversation' : 'other';
        const headers = new Headers(options && options.headers || (input instanceof Request ? input.headers : undefined));
        headers.set('X-Chatshare-Page', page);
        settings = {...options, headers};
      }
    } catch (_) { /* Native fetch remains the authority for invalid input. */ }
    return original(input, settings).then(response => {
      if (own && response.status >= 400) report('http_error', response.status, response.headers.get('x-request-id') || '', operation);
      return response;
    }, error => {
      if (own && error.name !== 'AbortError') report('fetch_failed', 0, '', operation);
      throw error;
    });
  };
  addEventListener('error', event => report(event.target && event.target !== window ? 'resource_error' : 'javascript_error'), true);
  addEventListener('unhandledrejection', () => report('unhandled_rejection'));
  // Prerender must not claim the user actually opened a page.
  if (document.prerendering) document.addEventListener('prerenderingchange', () => report('observer_ready'), {once: true});
  else report('observer_ready');
})();
