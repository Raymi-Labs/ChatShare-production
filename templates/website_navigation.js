/* Private navigation snapshots live only in this document, never in browser storage. */
(() => {
  'use strict';

  function initCopy(root) {
    root.querySelectorAll('[data-copy-reference]').forEach(button => {
      if (button.dataset.copyBound) return;
      button.dataset.copyBound = '1';
      button.addEventListener('click', async () => {
        const wrapper = button.closest('.reference-copy');
        const value = wrapper.querySelector('[data-copy-value]');
        const status = wrapper.querySelector('[data-copy-status]');
        button.disabled = true;
        status.textContent = '';
        try {
          await navigator.clipboard.writeText(value.textContent);
          status.textContent = '编号已复制，可粘贴给客服。';
        } catch (_) {
          const range = document.createRange();
          range.selectNodeContents(value);
          const selection = window.getSelection();
          selection.removeAllRanges();
          selection.addRange(range);
          status.textContent = '浏览器未允许复制。已选中编号，请手动复制。';
        } finally {
          button.disabled = false;
          button.focus({preventScroll:true});
        }
      });
    });
  }

  function initStore(root) {
    const data = root.querySelector('#website-store-data');
    if (!data) return;
    const state = JSON.parse(data.textContent);
    root.querySelector('#tier-choices').replaceChildren();

const OFFERS = state.offers;
const AVAILABILITY = state.availability;
const tierInput = document.getElementById('catalog-tier');
const vehicleInput = document.getElementById('catalog-vehicle');
const offerInput = document.getElementById('catalog-offer');
let selected = OFFERS.find(item => item.id === state.selected);
const vehicleKey = item => item.density + ':' + item.seat_count;
function options(input, rows, value) {
  input.replaceChildren(...rows.map(item => new Option(item.label, item.value)));
  input.value = value;
}
function tierChoices(tiers) {
  const container=document.getElementById('tier-choices');
  if(!container.childElementCount) tiers.forEach(tier=>{
    const button=document.createElement('button');button.type='button';button.className='catalog-choice';button.dataset.tier=tier;button.textContent=tier==='plus'?'Plus':'Pro';
    button.addEventListener('click',()=>{tierInput.value=tier;tierInput.dispatchEvent(new Event('change'));});container.append(button);
  });
  container.querySelectorAll('button').forEach(button=>button.setAttribute('aria-pressed',String(button.dataset.tier===selected.tier)));
  tierInput.classList.add('sr-only');tierInput.tabIndex=-1; tierInput.setAttribute('aria-hidden','true');
}
function render() {
  const tiers = [...new Set(OFFERS.map(item => item.tier))];
  options(tierInput, tiers.map(tier => ({value:tier,label:tier === 'plus' ? 'Plus' : 'Pro'})),selected.tier);
  tierChoices(tiers);
  const sameTier = OFFERS.filter(item => item.tier === selected.tier);
  const vehicles = [...new Map(sameTier.map(item => [vehicleKey(item),item])).values()];
  options(vehicleInput,vehicles.map(item => ({value:vehicleKey(item),label:item.sharing_label})),vehicleKey(selected));
  const cycles = sameTier.filter(item => vehicleKey(item) === vehicleKey(selected));
  options(offerInput,cycles.map(item => ({value:item.id,label:item.days + ' 天' + (item.days === 30 ? '（推荐）' : '') + ' · ¥' + item.price})),selected.id);
  document.getElementById('sel-name').textContent = (selected.tier === 'plus' ? 'Plus' : 'Pro') + ' · ' + selected.sharing_label + ' · ' + selected.days + ' 天';
  document.getElementById('sel-price').textContent = selected.price;
  document.getElementById('sel-daily').textContent = '日均 ¥' + (selected.amount_minor / 100 / selected.days).toFixed(2) + ' / 天';
  document.getElementById('plan-id').value = selected.id;
  const capacity = AVAILABILITY[selected.id];
  const summary = document.querySelector('.summary');
  summary.dataset.sku = selected.tier + '-' + selected.density;
  summary.dataset.seatCount = selected.seat_count;
  summary.dataset.soldOut = 'false';
  document.getElementById('sel-stock').textContent = capacity.ok ? '当前可购买' : '可先付款，当前暂无正式空位；付款后保留订单并等待分配，请勿重复付款。';
  document.getElementById('store-submit').disabled = false;
}
tierInput.addEventListener('change', () => { selected = OFFERS.find(item => item.tier === tierInput.value && vehicleKey(item) === vehicleKey(selected) && item.days === selected.days) || OFFERS.find(item => item.tier === tierInput.value && vehicleKey(item) === vehicleKey(selected)) || OFFERS.find(item => item.tier === tierInput.value); render(); });
vehicleInput.addEventListener('change', () => { selected = OFFERS.find(item => item.tier === selected.tier && vehicleKey(item) === vehicleInput.value && item.days === selected.days) || OFFERS.find(item => item.tier === selected.tier && vehicleKey(item) === vehicleInput.value); render(); });
offerInput.addEventListener('change', () => { selected = OFFERS.find(item => item.id === offerInput.value); render(); });
render();

  }

  function initBenefits(root) {
    const region = root.querySelector('[data-benefits-region]');
    if (!region || !region.dataset.benefitSignature || region.dataset.benefitSignature === 'idle') return;
    const key = 'chatshare:benefit-seen:' + document.body.dataset.navigationSession + ':' + region.dataset.benefitSignature;
    try {
      if (sessionStorage.getItem(key)) return;
      sessionStorage.setItem(key, '1');
      region.classList.add('benefits-glow');
      window.setTimeout(() => region.classList.remove('benefits-glow'), 4000);
    } catch (_) { /* The static ring remains when browser storage is unavailable. */ }
  }

  // Explicit initializers only. Scripts from fetched HTML are never executed.
  function initialize(root) {
    window.ChatshareCommunity?.refresh(root);
    window.ChatsharePreparation?.refresh(root);
    initStore(root);
    initCopy(root);
    initBenefits(root);
    root.querySelectorAll('[data-referral-copy]').forEach(button => {
      if (button.dataset.bound) return;
      button.dataset.bound = '1';
      button.addEventListener('click', async () => {
        const input = root.querySelector('#' + button.dataset.referralCopy);
        const status = root.querySelector('[data-referral-status]');
        try { await navigator.clipboard.writeText(input.value); status.textContent = '已复制，分享给好友即可。'; }
        catch (_) { input.focus({preventScroll:true}); input.select(); status.textContent = '请手动复制已选中的内容。'; }
      });
    });
    const guide = root.querySelector('#first-run-guide');
    if (guide) {
      const key = 'chatshare:onboarding-skipped';
      try { guide.hidden = localStorage.getItem(key) === '1'; } catch (_) { /* Optional preference. */ }
      if (location.hash === '#first-run-guide') { guide.hidden = false; guide.open = true; }
      guide.querySelector('[data-onboarding-skip]').addEventListener('click', () => {
        try { localStorage.setItem(key, '1'); } catch (_) { /* Optional preference. */ }
        guide.hidden = true;
        root.querySelector('.dash-head a')?.focus();
      });
    }
  }

  const main = document.getElementById('website-content');
  if (!main) return;
  initialize(main);
  const scope = document.body.dataset.navigationSession;
  const params = {
    '/dashboard': [], '/benefits': ['code', 'campaign_id', 'tab'], '/store': ['plan', 'expired'],
    '/wallet': ['order_id', 'status', 'since', 'until'],
    '/usage': ['generation_kind', 'outcome', 'request_id', 'since', 'until', 'limit']
  };
  function eligible(value) {
    const url = new URL(value, location.href);
    if (url.origin !== location.origin || !(url.pathname in params) || url.username || url.password) return null;
    if ([...url.searchParams].some(([k, v]) => !params[url.pathname].includes(k) || v.length > 512)) return null;
    return url;
  }
  let active = Boolean(scope && eligible(location.href));
  const cache = new Map();
  const pending = new Map();
  const queue = [];
  let background = 0;
  let epoch = 0;
  let navigation = 0;
  let dirty = false;
  let visibleURL = location.href;
  let probe = null;
  const status = document.getElementById('website-navigation-status');
  const key = url => scope + ':' + url.href;
  const fresh = entry => entry && Date.now() - entry.time < 10000;
  let channel;
  try { channel = new BroadcastChannel('chatshare-website-session'); } catch (_) { /* Focus probe remains available. */ }

  function feedback(message, retry) {
    status.replaceChildren();
    status.hidden = !message;
    if (!message) return;
    status.append(document.createTextNode(message));
    if (retry) {
      const button = document.createElement('button');
      button.type = 'button';
      button.className = 'btn btn-ghost';
      button.textContent = '重试';
      button.addEventListener('click', retry, {once:true});
      status.append(button);
    }
  }
  function clear() {
    epoch++;
    navigation++;
    cache.clear();
    queue.length = 0;
    pending.forEach(item => item.controller.abort());
    pending.clear();
    probe = null;
  }
  function expire() {
    window.ChatsharePreparation?.clear();
    if (!active) return;
    clear();
    active = false;
    main.replaceChildren();
    location.replace('/signin');
  }
  async function verify() {
    if (!active) return false;
    if (probe) return probe;
    const generation = epoch;
    const task = (async () => {
      const response = await fetch('/api/user/navigation-session', {cache:'no-store', credentials:'same-origin'});
      if (generation !== epoch || !active) return false;
      if (response.status === 401 || response.status === 403) { expire(); return false; }
      if (!response.ok) throw new Error('session unavailable');
      if ((await response.json()).scope !== scope) { expire(); return false; }
      return true;
    })();
    probe = task;
    try { return await task; } finally { if (probe === task) probe = null; }
  }
  function snapshot(doc) {
    const content = doc.getElementById('website-content');
    const style = doc.getElementById('website-page-style');
    if (!content || !style || content.dataset.navigationSession !== scope) throw new Error('invalid page');
    // JSON data is inert; all executable scripts (including unfamiliar ones) are discarded.
    const clean = content.cloneNode(true);
    clean.querySelectorAll('[data-copy-bound]').forEach(button => button.removeAttribute('data-copy-bound'));
    clean.querySelectorAll('script').forEach(script => {
      if (script.id !== 'website-store-data' || script.type !== 'application/json') script.remove();
    });
    return {html:clean.innerHTML, css:style.textContent, title:doc.title, time:Date.now()};
  }
  function remember(url, entry) {
    const id = key(url);
    cache.delete(id);
    cache.set(id, entry);
    while (cache.size > 12) cache.delete(cache.keys().next().value);
  }
  function fetchPage(url) {
    const id = key(url);
    if (pending.has(id)) return pending.get(id).promise;
    const generation = epoch;
    const controller = new AbortController();
    const promise = (async () => {
      const response = await fetch(url.href, {cache:'no-store', credentials:'same-origin',
        headers:{'X-Website-Navigation':'1'}, signal:controller.signal});
      if (generation !== epoch || !active) throw new DOMException('Canceled', 'AbortError');
      if (response.status === 401 || response.status === 403 || response.redirected ||
          (response.ok && response.headers.get('X-Navigation-Session') !== scope)) {
        expire(); throw new DOMException('Session changed', 'AbortError');
      }
      if (!response.ok) throw new Error('page unavailable');
      const doc = new DOMParser().parseFromString(await response.text(), 'text/html');
      if (generation !== epoch || !active) throw new DOMException('Canceled', 'AbortError');
      const entry = snapshot(doc);
      remember(url, entry);
      return entry;
    })().finally(() => { if (pending.get(id)?.promise === promise) pending.delete(id); });
    pending.set(id, {promise, controller});
    return promise;
  }
  function pump() {
    while (active && background < 2 && queue.length) {
      const url = queue.shift();
      if (fresh(cache.get(key(url))) || pending.has(key(url))) continue;
      background++;
      fetchPage(url).catch(() => { /* Retry on real navigation; speculative errors stay local. */ })
        .finally(() => { background--; pump(); });
    }
  }
  function prefetch(url, priority = false) {
    if (!active || !url || fresh(cache.get(key(url)))) return;
    const existing = queue.findIndex(item => item.href === url.href);
    if (existing >= 0) queue.splice(existing, 1);
    if (priority) queue.unshift(url); else queue.push(url);
    pump();
  }
  function display(entry, url, moveFocus) {
    document.getElementById('website-page-style').textContent = entry.css;
    main.innerHTML = entry.html;
    main.removeAttribute('aria-busy');
    document.title = entry.title;
    document.querySelectorAll('.nav-links a').forEach(link => {
      const selected = new URL(link.href).pathname === url.pathname;
      link.classList.toggle('is-active', selected);
      if (selected) link.setAttribute('aria-current', 'page'); else link.removeAttribute('aria-current');
      link.removeAttribute('aria-busy');
    });
    visibleURL = url.href;
    dirty = false;
    initialize(main);
    if (moveFocus) {
      main.focus({preventScroll:true});
      if (url.hash) document.getElementById(url.hash.slice(1))?.scrollIntoView();
      else window.scrollTo(0, 0);
    }
    feedback('');
  }
  async function navigate(url, push = true) {
    if (url.pathname !== '/dashboard') window.ChatsharePreparation?.clear();
    if (!active) { location.assign(url.href); return; }
    const sequence = ++navigation;
    if (push && url.href !== location.href) history.pushState(null, '', url.href);
    const candidate = cache.get(key(url));
    const cached = candidate && Date.now() - candidate.time < 60000 ? candidate : null;
    if (cached) display(cached, url, true);
    else {
      // A draft belongs to the previous page, not this new destination.
      dirty = false;
      main.replaceChildren();
      main.setAttribute('aria-busy', 'true');
      feedback('正在加载…');
    }
    try {
      // Refresh even fresh snapshots on an actual visit: transactions in another tab may have changed.
      const entry = await fetchPage(url);
      if (!active || sequence !== navigation || location.href !== url.href) return;
      // Never reset a selection/draft or steal focus when background data arrives.
      if (!dirty && !(main.contains(document.activeElement) && document.activeElement !== main)) {
        display(entry, url, !cached);
      }
      main.removeAttribute('aria-busy');
      feedback('');
    } catch (error) {
      if (!active || sequence !== navigation || error.name === 'AbortError') return;
      main.removeAttribute('aria-busy');
      feedback('暂时无法更新，请重试。', () => navigate(url, false));
    }
  }

  main.addEventListener('input', () => { dirty = true; });
  main.addEventListener('change', () => { dirty = true; });
  // Buttons can change package choices without a native input event.
  main.addEventListener('click', event => { if (event.target.closest('button')) dirty = true; });
  function leave(writing, signingOut = false) {
    clear();
    // A full navigation can be canceled (or become a download). Disable only on pagehide.
    if (writing) window.ChatsharePreparation?.clear();
    if (writing) channel?.postMessage({kind: signingOut ? 'signout' : 'invalidate'});
  }
  document.addEventListener('click', event => {
    const preview = event.target.closest('[data-benefits-preview]');
    if (preview) {
      const code = preview.closest('form').querySelector('[name=code]').value.trim();
      if (code) location.assign('/benefits?' + new URLSearchParams({code}));
      return;
    }
    const link = event.target.closest('a[href]');
    if (!link || event.defaultPrevented || event.button || event.metaKey || event.ctrlKey || event.shiftKey || event.altKey ||
        link.hasAttribute('download') || (link.target && link.target !== '_self')) return;
    const destination = new URL(link.href);
    if (destination.origin === location.origin && ['/wallet/export.csv', '/usage/export.csv'].includes(destination.pathname)) return;
    const url = eligible(link.href);
    if (active && url) { event.preventDefault(); navigate(url); return; }
    if (link.hasAttribute('data-chat-entry')) {
      if (link.getAttribute('aria-busy') === 'true') { event.preventDefault(); return; }
      const label = [...link.childNodes], from = location.href;
      feedback('');
      link.setAttribute('aria-busy','true'); link.textContent = '正在进入…';
      // A canceled/blocked document navigation leaves this page alive. Do not
      // permanently disable its only entry, and never retry activation silently.
      const timeout = setTimeout(() => {
        link.removeAttribute('aria-busy');
        link.replaceChildren(...label);
        if (link.isConnected && location.href === from) {
          feedback('聊天页面尚未打开。可以再次点击入口重试；若在 QQ 内打开，可改用系统浏览器；仍失败请将错误提示发到 QQ 群。');
        }
      }, 15000);
      window.addEventListener('pagehide', () => clearTimeout(timeout), {once:true});
    }
    if (new URL(link.href).href.split('#')[0] !== location.href.split('#')[0]) leave(false);
  });
  async function submitBenefit(form) {
    const region = form.closest('[data-benefits-region]');
    if (!region || region.getAttribute('aria-busy') === 'true') return;
    const currentURL = location.href, currentScope = document.body.dataset.navigationSession;
    const count = Number(region.dataset.signins || 0), payload = new FormData(form);
    const controls = [...region.querySelectorAll('button[type="submit"]:not(:disabled)')];
    const loading = region.querySelector('[data-benefits-loading]');
    const originalLabels = controls.map(button => button.textContent);
    region.setAttribute('aria-busy', 'true');
    controls.forEach(button => { button.disabled = true; });
    const submitted = form.querySelector('button[type="submit"]');
    if (submitted) submitted.textContent = form.action.endsWith('/activate') ? '正在准备聊天…' : '领取中…';
    if (loading) loading.textContent = '处理中，请稍候…';
    // Invalidate cached overview before writing, including preparation in other tabs.
    leave(true);
    try {
      const response = await fetch(form.action, {method:'POST', body:payload,
        credentials:'same-origin', cache:'no-store', headers:{'X-Benefits-Request':'1'}});
      if (!region.isConnected || location.href !== currentURL || document.body.dataset.navigationSession !== currentScope) return;
      if ([401,403].includes(response.status) || (response.redirected && new URL(response.url).pathname === '/signin')) {
        location.assign('/signin?next=' + encodeURIComponent(location.pathname)); return;
      }
      if (response.headers.get('content-type')?.includes('application/json')) {
        const result = await response.json();
        if (!region.isConnected || location.href !== currentURL || document.body.dataset.navigationSession !== currentScope) return;
        const target = new URL(result.entry_url, location.origin);
        if (!response.ok || target.origin !== location.origin || !target.pathname.startsWith('/chat/enter/')) throw new Error('Invalid chat entry');
        location.assign(target.href); return;
      }
      const parsed = new DOMParser().parseFromString(await response.text(), 'text/html');
      if (!region.isConnected || location.href !== currentURL || document.body.dataset.navigationSession !== currentScope) return;
      const next = parsed.getElementById(region.id);
      if (!next) throw new Error('Unable to verify result');
      // Never insert executable scripts from a response. Only this region is replaced.
      next.querySelectorAll('script').forEach(script => script.remove());
      const scroll = {x:scrollX, y:scrollY};
      region.replaceWith(next);
      const badge = document.querySelector('[data-benefits-badge]');
      if (badge) badge.textContent = parsed.querySelector('[data-benefits-badge]')?.textContent || '';
      if (response.ok) {
        next.classList.add('benefits-fresh');
        if (Number(next.dataset.signins) > count && next.querySelector('.is-pro')) next.classList.add('benefits-milestone');
      }
      initBenefits(main);
      window.ChatsharePreparation?.refresh(next);
      window.scrollTo(scroll.x, scroll.y);
      next.querySelector('[data-benefits-result]')?.focus({preventScroll:true});
      dirty = true; // Preserve the just-completed action when focus returns from chat.
    } catch (_) {
      if (loading && region.isConnected) {
        loading.textContent = '暂时无法确认操作结果，请先核对；重复提交不会重复发奖。';
        const retry = document.createElement('a'); retry.href = location.pathname;
        retry.textContent = '核对结果'; retry.className = 'btn btn-ghost'; loading.append(' ', retry);
      }
    } finally {
      region.removeAttribute('aria-busy');
      controls.forEach((button, index) => { button.disabled = false; button.textContent = originalLabels[index]; });
    }
  }

  document.addEventListener('submit', event => {
    if (event.defaultPrevented) return;
    const form = event.target;
    if (form.matches('[data-benefit-form]')) { event.preventDefault(); submitBenefit(form); return; }
    // Named controls (e.g. checkout's name=method) shadow HTMLFormElement properties.
    const method = (form.getAttribute('method') || 'get').toLowerCase();
    const action = form.getAttribute('action') || location.href;
    const target = form.getAttribute('target');
    const url = eligible(action);
    if (active && method === 'get' && url && (!target || target === '_self')) {
      url.search = new URLSearchParams(new FormData(form)).toString();
      if (eligible(url.href)) { event.preventDefault(); navigate(url); return; }
    }
    leave(method !== 'get', new URL(action, location.href).pathname === '/signout');
  });
  for (const type of ['pointerover', 'focusin']) {
    document.addEventListener(type, event => {
      const link = event.target.closest('a[href]');
      if (link && !link.hasAttribute('download') && (!link.target || link.target === '_self')) prefetch(eligible(link.href), true);
    });
  }
  window.addEventListener('popstate', () => {
    const url = eligible(location.href);
    if (active && url) navigate(url, false); else location.reload();
  });
  window.addEventListener('pagehide', () => {
    leave(false);
    active = false;
    main.hidden = true; // Prevent stale private data flashing during a bfcache restoration.
    channel?.close();
  });
  window.addEventListener('pageshow', event => { if (event.persisted) location.reload(); });
  window.addEventListener('focus', () => {
    if (!active) return;
    verify().then(valid => {
      if (valid && !dirty && visibleURL === location.href) navigate(new URL(location.href), false);
    }).catch(() => { feedback('暂时无法更新，请重试。', () => navigate(new URL(location.href), false)); });
  });
  if (channel) {
    channel.onmessage = event => {
      if (!active) return;
      if (event.data?.kind === 'signout') { expire(); return; }
      if (event.data?.kind === 'invalidate' || (event.data?.kind === 'session' && event.data.scope !== scope)) {
        window.ChatsharePreparation?.clear();
        clear();
        const url = new URL(location.href);
        const sequence = navigation;
        verify().then(async valid => {
          if (!valid || sequence !== navigation) return;
          const entry = await fetchPage(url);
          if (!active || sequence !== navigation || location.href !== url.href) return;
          // Another tab's write invalidates data, not the draft currently being edited.
          if (!dirty && !(main.contains(document.activeElement) && document.activeElement !== main)) {
            display(entry, url, false);
          }
        })
          .catch(() => { feedback('暂时无法更新，请重试。', () => navigate(new URL(location.href), false)); });
      }
    };
    if (scope) channel.postMessage({kind:'session', scope});
  }
  if (active) {
    remember(new URL(location.href), snapshot(document));
    if (location.pathname === '/dashboard') {
      // Yield until the core page has painted; idle preparation never blocks its first render.
      requestAnimationFrame(() => requestAnimationFrame(() => {
        const prepare = () => ['/store', '/wallet', '/usage'].forEach(path => prefetch(eligible(path)));
        if ('requestIdleCallback' in window) requestIdleCallback(prepare, {timeout:1000}); else setTimeout(prepare, 0);
      }));
    }
  }
})();
