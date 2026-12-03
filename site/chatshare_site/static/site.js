'use strict';
// Progressive behavior only: money, inventory, identity and grants remain server-authoritative.
(() => {
  document.documentElement.classList.add('js');
  const csrf = () => document.querySelector('meta[name="csrf-token"]')?.content || '';
  const messages = {
    invalid_credentials: '邮箱或登录信息不正确，请重新核对。', invalid_code: '验证码无效或已过期，请重新获取。',
    code_expired: '验证码已过期，请重新获取。', rate_limited: '操作较频繁，请稍后再试。', sold_out: '当前没有可售席位，请选择其他套餐或稍后重试。',
    csrf_invalid: '页面验证已过期，请刷新后再试。', unauthorized: '请先登录后继续。', forbidden: '你没有执行此操作的权限。',
    active_grant_exists: '此档位已有有效服务，请从我的服务续费。', idempotency_conflict: '订单状态已变化，请核对原订单后继续。',
    use_renewal: '当前已有同档有效服务，本次未创建订单。请点击下方入口，重新核对现有服务与续费方式。',
    mirror_unavailable: '镜像服务暂时无法连接，已保留订单，请勿重复付款。', invalid_request: '请检查输入内容。'
  };
  function announce(text) {
    const region = document.getElementById('global-status');
    if (!region) return;
    region.textContent = text; region.hidden = false;
    clearTimeout(announce.timer); announce.timer = setTimeout(() => { region.hidden = true; }, 6500);
  }
  function showError(form, text) {
    const target = form.querySelector('[data-form-error]');
    if (target) { target.textContent = text; target.scrollIntoView({block: 'nearest'}); }
    else announce(text);
  }
  function codeStatus(form, text, state) {
    const target = form.querySelector('[data-code-status]');
    if (!target) return;
    target.textContent = text; target.dataset.state = state; target.hidden = !text;
  }
  function errorText(data, status, fallback) {
    const detail = typeof data?.detail === 'string' ? data.detail : typeof data?.error === 'string' ? data.error : data?.error?.code || data?.code;
    if (messages[detail]) return messages[detail];
    if (data?.message && typeof data.message === 'string') return data.message;
    if (status === 401) return '登录已过期，请重新登录后继续。';
    if (status === 403) return '当前操作无法通过权限验证，请刷新页面或重新登录。';
    if (status === 409) return '库存或订单状态已变化，请检查原订单，勿重复付款。';
    if (status === 422) return '输入格式不正确，请检查邮箱、验证码或必填内容。';
    if (status === 429) return '操作较频繁，请稍后再试。';
    return fallback || '操作暂未完成，请稍后重试。原订单和已付款事实不会因此被清除。';
  }
  async function api(url, method = 'GET', payload) {
    const parsed = new URL(url, location.origin);
    if (parsed.origin !== location.origin) throw new Error('请求地址不正确。');
    const response = await fetch(parsed, {method, credentials: 'same-origin', cache: 'no-store',
      headers: {'Accept': 'application/json', ...(method !== 'GET' ? {'Content-Type': 'application/json', 'x-csrf-token': csrf()} : {})},
      ...(payload !== undefined ? {body: JSON.stringify(payload)} : {})});
    const fallback = parsed.pathname.startsWith('/api/auth/') ? '请求暂未完成，请稍后重试。' : undefined;
    let data = {}; try { data = await response.json(); } catch { if (!response.ok) throw new Error(errorText({}, response.status, fallback)); }
    if (!response.ok) throw new Error(errorText(data, response.status, fallback));
    return data;
  }
  function safeNext(fallback = '/app') {
    const next = new URLSearchParams(location.search).get('next');
    if (!next || !next.startsWith('/') || next.startsWith('//')) return fallback;
    try { const url = new URL(next, location.origin); return url.origin === location.origin ? url.pathname + url.search : fallback; } catch { return fallback; }
  }
  function syncAuthTab(mode) {
    document.querySelectorAll('[data-auth-tab]').forEach(button => {
      const active = button.dataset.authTab === mode;
      button.classList.toggle('active', active); button.setAttribute('aria-pressed', String(active));
    });
    document.querySelectorAll('[data-auth-field]').forEach(section => {
      const active = section.dataset.authField === mode; section.hidden = !active;
      section.querySelectorAll('input').forEach(input => { input.disabled = !active; input.required = active; input.value = ''; });
    });
  }
  if (location.hash === '#code') syncAuthTab('code');
  window.addEventListener('hashchange', () => { if (location.hash === '#code') syncAuthTab('code'); });
  document.addEventListener('input', event => {
    if (event.target.matches('[name="email"]')) {
      const form = event.target.closest('form');
      if (form) codeStatus(form, '', 'idle');
    }
  });
  document.addEventListener('click', async event => {
    const tab = event.target.closest('[data-auth-tab]'); if (tab) { syncAuthTab(tab.dataset.authTab); return; }
    const copy = event.target.closest('[data-copy]');
    if (copy) {
      try { await navigator.clipboard.writeText(copy.dataset.copy); announce('群号已复制：' + copy.dataset.copy); }
      catch { announce('无法自动复制，请手动复制群号：' + copy.dataset.copy); const number = document.querySelector('.group-number'); if (number) { const range = document.createRange(); range.selectNodeContents(number); const selection = getSelection(); selection.removeAllRanges(); selection.addRange(range); } }
      return;
    }
    if (event.target.closest('[data-refresh-page]')) { location.reload(); return; }
    const send = event.target.closest('[data-send-code]');
    if (send) {
      const form = send.closest('form'), email = form.querySelector('[name="email"]');
      if (!email?.reportValidity()) return;
      if (send.disabled) return;
      const requestedEmail = email.value.trim(), purpose = send.dataset.sendCode;
      const errors = form.querySelector('[data-form-error]'); if (errors) errors.textContent = '';
      send.disabled = true; const original = send.textContent; send.textContent = '正在发送…';
      codeStatus(form, '正在提交验证码请求…', 'pending');
      try {
        await api('/api/auth/code', 'POST', {email: requestedEmail, purpose});
        const feedback = {
          register: '请求已受理。仅未注册邮箱会收到注册验证码；若已注册，请使用下方“用验证码登录”。',
          login: '首次使用请先注册，无需等待登录验证码。已有账户请查看注册邮箱的收件箱或垃圾邮件。',
          reset: '请求已受理。已注册邮箱会收到重设密码验证码，请检查收件箱和垃圾邮件。'
        };
        if (email.value.trim() === requestedEmail) codeStatus(form, feedback[purpose], 'accepted');
        let remaining = 60; send.textContent = remaining + ' 秒后重发';
        const timer = setInterval(() => { remaining--; send.textContent = remaining + ' 秒后重发'; if (remaining <= 0) { clearInterval(timer); send.disabled = false; send.textContent = original; } }, 1000);
      } catch (error) {
        if (email.value.trim() === requestedEmail) codeStatus(form, error instanceof TypeError ? '网络连接失败，暂时无法确认请求结果。请检查网络和收件箱，稍后重试。' : error.message, 'error');
        send.disabled = false; send.textContent = original;
      }
      return;
    }
    const enter = event.target.closest('[data-enter]');
    if (enter) {
      enter.disabled = true; const original = enter.textContent; enter.textContent = '正在进入…';
      try {
        const data = await api('/api/entitlements/' + encodeURIComponent(enter.dataset.enter) + '/entry');
        const entry = new URL(data.entry_url, location.origin);
        if (!['https:', 'http:'].includes(entry.protocol) || (location.protocol === 'https:' && entry.protocol !== 'https:')) throw new Error('返回的入口地址无效，请联系管理员。');
        location.assign(entry.href);
      } catch (error) { announce(error.message); enter.disabled = false; enter.textContent = original; }
    }
  });
  document.addEventListener('submit', async event => {
    const form = event.target;
    if (!form.matches('[data-api-form]')) return;
    event.preventDefault(); if (form.dataset.busy === 'true') return;
    if (!form.reportValidity()) return;
    if (form.hasAttribute('data-confirm-password') && form.elements.password.value !== form.elements.password_confirm.value) { showError(form, '两次输入的密码不一致，请重新确认。'); return; }
    if (form.dataset.confirm && !window.confirm(form.dataset.confirm)) return;
    const payload = {};
    for (const [key,value] of new FormData(form)) if (!['csrf_token','password_confirm','acknowledged'].includes(key)) payload[key] = key === 'enabled' ? value === 'true' : value;
    if (payload.email) payload.email = payload.email.trim();
    if (form.dataset.success === 'order') {
      if (payload.expected_price !== undefined) payload.expected_price=Number(payload.expected_price);
      if (payload.campaign_version !== undefined) payload.campaign_version=Number(payload.campaign_version);
      if (!form.dataset.requestKey) form.dataset.requestKey = crypto.randomUUID ? crypto.randomUUID() : String(Date.now()) + '-' + Math.random().toString(36).slice(2);
      payload.request_key = form.dataset.requestKey;
    }
    form.dataset.busy = 'true'; const submits = [...form.querySelectorAll('[type="submit"]')]; submits.forEach(b => b.disabled = true);
    const errors = form.querySelector('[data-form-error]'); if (errors) errors.textContent = '';
    try {
      const data = await api(form.action, (form.method || 'POST').toUpperCase(), payload);
      const result = form.dataset.success;
      if (result === 'auth') { location.assign(safeNext()); return; }
      if (result === 'reset') { announce('密码已重设，请重新登录。'); location.assign('/login'); return; }
      if (result === 'logout') { location.assign('/login'); return; }
      if (result === 'order') { if (!data.order?.id) throw new Error('未收到订单编号。请先检查订单列表，不要重复付款。'); location.assign('/pay?order_id=' + encodeURIComponent(data.order.id)); return; }
      if (result === 'payment-check') {
        const target = form.querySelector('[data-payment-status]');
        const feedback = {unpaid:'支付平台暂未确认收款。如已扣款，请稍后再次查询，不要重复付款。', cooldown:'刚刚已查询，系统正在继续核对，请稍后刷新。', error:'暂时无法确认付款结果，系统会继续核对。请勿重复支付；持续异常请联系管理员。', not_eligible:'此订单需要管理员核对，请提供订单号。'};
        if (data.result === 'paid' || data.result === 'already_confirmed') { location.reload(); return; }
        if (target) target.textContent = feedback[data.result] || '请稍后刷新订单状态。';
        return;
      }
      if (result === 'reload') { location.reload(); return; }
      announce('操作完成。');
    } catch (error) {
      showError(form, error.message || '网络连接失败，请稍后重试。');
      if (form.dataset.success === 'order') {
        const recovery = form.parentElement.querySelector('[data-renewal-recovery]');
        if (recovery) recovery.hidden = false;
      }
    }
    finally { form.dataset.busy = 'false'; submits.forEach(b => b.disabled = false); }
  });
  document.querySelector('.plan-filters')?.addEventListener('change', event => event.currentTarget.requestSubmit());
  document.querySelectorAll('time[data-epoch]').forEach(element => {
    const seconds = Number(element.dataset.epoch);
    if (!Number.isFinite(seconds) || seconds <= 0) return;
    const date = new Date(seconds * 1000); element.dateTime = date.toISOString();
    element.textContent = new Intl.DateTimeFormat('zh-CN', {year:'numeric', month:'2-digit', day:'2-digit', hour:'2-digit', minute:'2-digit', timeZoneName:'short'}).format(date);
  });
  const paymentPoll = document.querySelector('[data-payment-poll]');
  if (paymentPoll) {
    let attempts = 0;
    const poll = async () => {
      if (++attempts > 24) return;
      if (!document.hidden) {
        try {
          const data = await api('/api/orders/' + encodeURIComponent(paymentPoll.dataset.paymentPoll));
          if (data.order?.status && data.order.status !== paymentPoll.dataset.orderStatus) { location.reload(); return; }
        } catch { /* Preserve the visible order and manual query on transient failure. */ }
      }
      setTimeout(poll, 5000);
    };
    setTimeout(poll, 5000);
  }
  const sideToggle = document.querySelector('[data-side-toggle]'), side = document.getElementById('account-side');
  sideToggle?.addEventListener('click', () => { const open = sideToggle.getAttribute('aria-expanded') !== 'true'; sideToggle.setAttribute('aria-expanded', String(open)); side?.classList.toggle('expanded', open); });
})();
