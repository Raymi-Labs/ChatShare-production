/* Prepare eligible entries fairly; download only a bounded set of public assets. */
(() => {
  'use strict';
  let root, scope, epoch = 0, timer, target = null, loading = 0;
  let requested = 0, assetCursor = 0;
  const prepared = new Map(), pending = [], controllers = new Set();
  const assets = new Set(), links = new Set(), downloaded = new Map();
  const navigations = new Map();
  let speculation = null, speculationTimer;
  const MAX_ASSETS = 128, MAX_DOWNLOADS = 6;
  function constrained() {
    const connection = navigator.connection;
    return connection?.saveData === true;
  }
  function clear() {
    epoch++;
    clearTimeout(timer);
    clearTimeout(speculationTimer);
    speculation?.remove(); speculation = null; navigations.clear();
    controllers.forEach(controller => controller.abort()); controllers.clear();
    links.forEach(link => link.remove()); links.clear();
    prepared.clear(); pending.length = 0; assets.clear(); downloaded.clear();
    requested = 0; assetCursor = 0; target = null; loading = 0;
  }
  function entry(link) {
    if (!link || !root?.contains(link) || !link.hasAttribute('data-chat-entry')) return null;
    const url = new URL(link.href, location.href);
    return url.origin === location.origin && /^\/chat\/enter\/[^/]+$/.test(url.pathname) &&
      !url.search && !url.hash ? url : null;
  }
  function recent(value) {
    try {
      const key = 'chatshare-preparation:' + scope;
      if (value) sessionStorage.setItem(key, value);
      return sessionStorage.getItem(key);
    } catch (_) { return null; }
  }
  function publicAsset(value) {
    try {
      const url = new URL(value);
      return url.protocol === 'https:' && !url.username && !url.password && url.port === location.port &&
        !url.search && !url.hash && ['free.', 'plus.', 'pro.'].some(prefix => url.hostname === prefix + location.hostname) &&
        /^\/(?:cdn\/)?assets\/[A-Za-z0-9_./-]+\.(?:js|css|svg|woff2?|ttf|png|jpe?g|gif|webp|avif|ico|wasm)$/.test(url.pathname)
        ? url.href : null;
    } catch (_) { return null; }
  }
  function preparedNavigation(value, destination) {
    try {
      const url = new URL(value);
      return url.protocol === 'https:' && !url.username && !url.password && url.port === location.port && !url.hash &&
        ['free.', 'plus.', 'pro.'].some(prefix => url.hostname === prefix + location.hostname) &&
        url.pathname === '/chat/start' && url.searchParams.get('prepare_only') === '1' &&
        url.searchParams.get('entitlement_id') === decodeURIComponent(new URL(destination).pathname.split('/').pop())
        ? url.href : null;
    } catch (_) { return null; }
  }
  function primePage() {
    if (constrained() || document.hidden || !HTMLScriptElement.supports?.('speculationrules')) return;
    const choice = navigations.get(target);
    if (!choice || choice.until <= Date.now()) return;
    if (speculation?.dataset.destination === choice.url) return;
    speculation?.remove(); clearTimeout(speculationTimer);
    speculation = document.createElement('script'); speculation.type = 'speculationrules';
    speculation.dataset.destination = choice.url;
    speculation.textContent = JSON.stringify({prerender:[{source:'list', urls:[choice.url], eagerness:'immediate'}]});
    document.head.append(speculation);
    speculationTimer = setTimeout(() => { speculation?.remove(); speculation = null; }, choice.until - Date.now());
  }
  function pumpAssets() {
    if (constrained() || document.hidden || requested >= MAX_ASSETS) return;
    // Fill the browser cache while the Dashboard is visible. A 3g estimate is
    // precisely where early downloading helps; explicit data-saving is obeyed.
    // Round-robin prevents a tier with a large bundle starving other entries.
    const choices = [...prepared.entries()].filter(([, values]) => Array.isArray(values));
    choices.sort(([a], [b]) => Number(b === target) - Number(a === target));
    const grouped = new Map();
    for (const [, values] of choices) for (const value of values) {
      const url = publicAsset(value);
      if (!url || assets.has(url)) continue;
      const origin = new URL(url).origin;
      if (!grouped.has(origin)) grouped.set(origin, []);
      grouped.get(origin).push(url);
    }
    const groups = [...grouped];
    // Reserve room for tiers whose preparation response has not arrived yet.
    // Once all entries are known, a single available tier can use every slot.
    const origins = new Set(choices.flatMap(([, values]) => values.map(publicAsset).filter(Boolean).map(url => new URL(url).origin)));
    const perOrigin = loading || pending.length ? 2 : Math.max(2, Math.floor(MAX_DOWNLOADS / Math.max(1, origins.size)));
    while (links.size < MAX_DOWNLOADS && requested < MAX_ASSETS) {
      let scheduled = false;
      for (let offset = 0; offset < groups.length; offset++) {
        const index = (assetCursor + offset) % groups.length;
        const [origin, values] = groups[index];
        if ((downloaded.get(origin) || 0) >= 48 || [...links].filter(link => new URL(link.href).origin === origin).length >= perOrigin) continue;
        const url = values.find(value => !assets.has(value));
        if (!url) continue;
        assetCursor = (index + 1) % groups.length;
        assets.add(url); requested++;
        downloaded.set(origin, (downloaded.get(origin) || 0) + 1);
        const link = document.createElement('link'), generation = epoch;
        link.rel = 'prefetch'; link.href = url; link.fetchPriority = 'low';
        links.add(link);
        link.onload = link.onerror = () => {
          link.remove(); links.delete(link);
          if (generation === epoch) pumpAssets();
        };
        document.head.append(link);
        scheduled = true;
        break;
      }
      if (!scheduled) break;
    }
    // Never prerender /chat/enter: its nonce cookie belongs to the real click.
  }
  async function pumpEntries() {
    if (loading >= 2 || constrained() || document.hidden || !pending.length) return;
    loading++;
    const generation = epoch;
    try {
      while (pending.length && generation === epoch && !document.hidden && !constrained()) {
        const url = pending.shift(), controller = new AbortController();
        controllers.add(controller);
        void pumpEntries();
        const timeout = setTimeout(() => controller.abort(), 10000);
        try {
          const response = await fetch(url.pathname.replace('/chat/enter/', '/chat/prepare/'),
            {credentials:'same-origin', cache:'no-store', signal:controller.signal});
          if (generation !== epoch) return;
          if (!response.ok) continue;
          const payload = await response.json();
          if (generation !== epoch) return;
          if (Array.isArray(payload.assets)) prepared.set(url.href, payload.assets.slice(0, 256));
          const navigation = preparedNavigation(payload.prepared_url, url.href);
          if (navigation) navigations.set(url.href, {url:navigation, until:Date.now() + 45000});
          primePage();
          pumpAssets();
        } catch (_) { /* Explicit navigation retains its normal error handling. */ }
        finally { clearTimeout(timeout); controllers.delete(controller); }
      }
    } finally { if (generation === epoch) { loading--; pumpAssets(); } }
  }
  function intend(url, remember = false) {
    if (!url || !scope || constrained()) return;
    if (target !== url.href) assetCursor = 0;
    target = url.href;
    if (remember) recent(url.pathname);
    const index = pending.findIndex(value => value.href === url.href);
    if (index > 0) pending.unshift(...pending.splice(index, 1));
    primePage(); pumpAssets(); void pumpEntries();
  }
  function refresh(content) {
    root = content;
    const currentScope = document.body.dataset.navigationSession;
    if (scope !== currentScope) { clear(); scope = currentScope; }
    if (!scope || location.pathname !== '/dashboard') { clear(); return; }
    if (constrained()) return;
    const choices = [...root.querySelectorAll('a[data-chat-entry][href]')].map(entry).filter(Boolean);
    for (const url of choices) {
      if (!prepared.has(url.href)) { prepared.set(url.href, null); pending.push(url); }
    }
    // A real prior click is a better download hint than the first card's tier.
    const last = recent();
    if (!target) target = choices.find(url => url.pathname === last)?.href || choices[0]?.href || null;
    clearTimeout(timer);
    timer = setTimeout(() => { void pumpEntries(); }, 500);
  }
  for (const type of ['pointerover', 'focusin', 'pointerdown', 'click']) document.addEventListener(type, event => {
    if (location.pathname !== '/dashboard') return;
    const link = event.target.closest?.('a[href]'), url = entry(link);
    intend(url, type === 'click');
    const choice = url && navigations.get(url.href);
    if (link && type === 'click' && !event.defaultPrevented && event.button === 0 && !event.metaKey && !event.ctrlKey &&
        !event.shiftKey && !event.altKey && (!link.target || link.target === '_self') &&
        HTMLScriptElement.supports?.('speculationrules') && choice && choice.until > Date.now()) {
      event.preventDefault(); location.assign(choice.url);
    }
  });
  document.addEventListener('visibilitychange', () => {
    if (!document.hidden && location.pathname === '/dashboard') { void pumpEntries(); pumpAssets(); primePage(); }
  });
  window.addEventListener('pagehide', clear);
  window.addEventListener('pageshow', event => {
    if (event.persisted) { clear(); refresh(root || document); }
  });
  window.ChatsharePreparation = {refresh, clear};
})();
