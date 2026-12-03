"""Local notices for the server Work gate and exhausted trial admission."""
from html import escape
from html.parser import HTMLParser
import re
import json
from pathlib import Path

_STYLESHEET_RECOVERY = (Path(__file__).resolve().parents[1] / "templates/chat_stylesheet_recovery.js").read_text()

_TEMPLATES = Path(__file__).resolve().parents[1] / "templates"
# Exact upstream content-addressed asset, verified in tests; no account data.
_COMPOSER_SPRITES = {"sprites-composer-ece24c50.svg":
                    (_TEMPLATES / "chat_icons/sprites-composer-ece24c50.svg").read_text()}
_COMPOSER_ICONS = (_TEMPLATES / "chat_composer_icons.js").read_text().replace(
    "__CHATSHARE_COMPOSER_SPRITES__", json.dumps(_COMPOSER_SPRITES).replace("<", "\\u003c"))

_MARKER = "chatshare-work-policy"


class _ScriptNonce(HTMLParser):
    def __init__(self):
        super().__init__()
        self.nonce = None

    def handle_starttag(self, tag, attrs):
        if tag == "script" and self.nonce is None:
            values = dict(attrs)
            if values.get("nonce"):
                self.nonce = values["nonce"]


_STYLE = """
:is(#chatshare-work-notice, #chatshare-trial-notice, #chatshare-account-notice) {
  position:fixed; inset:0; margin:auto;
  box-sizing:border-box; width:min(380px,calc(100vw - 32px));
  border:1px solid #dededb; border-radius:16px; padding:24px;
  background:#fff; color:#202123; font:16px/1.6 system-ui,sans-serif;
}
:is(#chatshare-work-notice, #chatshare-trial-notice, #chatshare-account-notice)::backdrop { background:rgb(0 0 0 / 30%); }
:is(#chatshare-work-notice, #chatshare-trial-notice, #chatshare-account-notice) h2 { font-size:20px; line-height:1.4; margin:0 0 12px; }
:is(#chatshare-work-notice, #chatshare-trial-notice, #chatshare-account-notice) p { margin:0 0 20px; color:#555; }
:is(#chatshare-work-notice, #chatshare-trial-notice, #chatshare-account-notice) :is(button, a) {
  display:inline-flex; align-items:center; justify-content:center; box-sizing:border-box;
  min-height:44px; min-width:44px; padding:10px 20px; border:0; border-radius:8px;
  text-decoration:none;
  background:#202123; color:#fff; font:inherit; cursor:pointer;
}
:is(#chatshare-work-notice, #chatshare-trial-notice, #chatshare-account-notice) :is(button, a):focus-visible { outline:3px solid #1769aa; outline-offset:3px; }
#chatshare-trial-notice .actions { display:flex; flex-wrap:wrap; gap:12px; }
#chatshare-trial-notice button { background:#eee; color:#202123; }
#chatshare-composer-status {
  position:fixed; z-index:1000; top:72px; left:50%; transform:translateX(-50%);
  box-sizing:border-box; width:max-content; max-width:calc(100vw - 32px);
  margin:0; border:1px solid #dededb; border-radius:10px; padding:12px 16px;
  background:#fff; color:#202123; font:14px/1.6 system-ui,sans-serif;
}
#chatshare-history-recovery {
  position:fixed; z-index:10000; bottom:100px; left:50%; transform:translateX(-50%);
  box-sizing:border-box; width:min(420px,calc(100vw - 32px)); padding:16px;
  border:1px solid #dededb; border-radius:12px; background:#fff; color:#202123;
  font:14px/1.6 system-ui,sans-serif; box-shadow:0 4px 20px #0002; overflow-wrap:anywhere;
}
#chatshare-history-recovery p { margin:0 0 12px; }
#chatshare-history-recovery button {
  min-height:44px; padding:8px 12px; margin:0 8px 0 0; border:0; border-radius:8px;
  background:#202123; color:#fff; font:inherit; cursor:pointer;
}
#chatshare-history-recovery button:disabled { background:#eee; color:#666; cursor:wait; }
#chatshare-history-recovery button:focus-visible { outline:3px solid #1769aa; outline-offset:3px; }
"""

_SCRIPT = r"""
(() => {
  if (window.__chatshareWorkPolicy) return;
  window.__chatshareWorkPolicy = true;
  // Official surface selection persists in cookies (localStorage.clear is not
  // enough). Repair old Work sessions before any official module initializes.
  // Use the same four-hour explicit Chat override as the official switcher.
  document.cookie = 'oai-chat-surface-mode=chatgpt; Path=/; Max-Age=31536000; SameSite=Lax; Secure';
  document.cookie = 'oai-chat-surface-mode-chat-override-expires-at=' + (Date.now() + 14400000) + '; Path=/; Max-Age=14400; SameSite=Lax; Secure';
  document.cookie = 'oai-tpp-default-tab-recommendation=; Path=/; Max-Age=0; SameSite=Lax; Secure';
  const exclusive = __CHATSHARE_EXCLUSIVE__;
  const blockedPages = new Set(['projects','health','scheduled','plugins','sites','library','images','gpts','g']);
  const ownershipLabels = /^(?:Upgrade|升级|Upgrade plan|Update plan|Get Plus|Download apps|下载应用|Manage subscription|Delete account|Log out all devices|Set up MFA|Security and login|Parental controls|Trusted contact|Billing|升级套餐|升级方案|删除账户|账单|帐单|安全与登录|安全和登录|家长控制|可信联系人|设置多重身份验证|退出所有设备)$/i;
  const blockedToolLabels = /^(?:Add from library|Browse plugins|Connect|Connect Health|New project|从资料库添加|浏览插件|连接健康|连接|新建项目)$/i;
  function surfaceTarget(target) {
    if (!(target instanceof Element)) return null;
    const node = target.closest('a,button,[role="menuitem"],.__menu-item');
    if (!node) return null;
    const text = (node.getAttribute('aria-label') || node.textContent || '').trim();
    if (ownershipLabels.test(text)) return node;
    if (exclusive) return null;
    if (node.matches('[data-sidebar-item="true"][aria-haspopup="menu"]') && /^(More|更多)$/.test(text)) return node;
    if (node.matches('a[href]')) {
      try {
        const url = new URL(node.href, location.href);
        if (url.origin === location.origin && blockedPages.has(url.pathname.split('/')[1])) return node;
      } catch (_) {}
    }
    if (blockedToolLabels.test(text) || /^(?:Add from library|从资料库添加)/.test(text)) return node;
    return null;
  }
  function hideSurfaces() {
    for (const node of document.querySelectorAll('a[href],button,[role="menuitem"],.__menu-item')) {
      if (surfaceTarget(node) === node && node.style.display !== 'none') {
        node.style.setProperty('display','none','important');
        node.setAttribute('aria-hidden','true');
        node.setAttribute('tabindex','-1');
      }
    }
    if (!exclusive) {
      for (const card of document.querySelectorAll('li[data-suggestion-index]')) {
        if (Array.from(card.querySelectorAll('span')).some(e => /^(Connect|连接)$/.test(e.textContent.trim())))
          card.style.display = 'none';
      }
      for (const input of document.querySelectorAll('input[placeholder]'))
        if (/plugins, files, folders|插件.*文件/.test(input.placeholder)) input.style.display = 'none';
    }
  }
  function initializeSurfacePolicy() {
    hideSurfaces();
    const observer = new MutationObserver(hideSurfaces);
    observer.observe(document.body, {childList:true,subtree:true});
  }
  if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', initializeSurfacePolicy);
  else initializeSurfacePolicy();
  window.addEventListener('click', event => {
    if (surfaceTarget(event.target)) {event.preventDefault();event.stopImmediatePropagation();}
    const item = event.target instanceof Element && event.target.closest('[data-testid="log-out-menu-item"]');
    if (item) {event.preventDefault();event.stopImmediatePropagation();location.assign(__CHATSHARE_DASHBOARD_URL__);}
  }, true);
  let dialog, returnFocus;
  const label = node => (node.getAttribute('aria-label') || node.textContent || '').trim();
  function modeControl(target) {
    if (!(target instanceof Element)) return null;
    const group = target.closest('[role="radiogroup"]');
    if (!group) return null;
    const radio = target.closest('[role="radio"]') || group.querySelector('[role="radio"][aria-checked="true"]');
    const radios = Array.from(group.querySelectorAll('[role="radio"]'))
      .filter(item => item.closest('[role="radiogroup"]') === group);
    const chat = radios.find(item => item.getAttribute('data-tpp-toggle-value') === 'chatgpt' || /^(Chat|聊天)$/.test(label(item)));
    const work = radios.find(item => item.getAttribute('data-tpp-toggle-value') === 'work' || /^(Work|工作)$/.test(label(item)));
    return chat && work ? {radio, radios, chat, work} : null;
  }
  function notice(chat) {
    returnFocus = chat;
    if (!dialog) {
      dialog = document.createElement('dialog');
      dialog.id = 'chatshare-work-notice';
      dialog.setAttribute('aria-labelledby', 'chatshare-work-title');
      dialog.setAttribute('aria-describedby', 'chatshare-work-description');
      const title = document.createElement('h2');
      title.id = 'chatshare-work-title';
      title.textContent = 'Work 暂不可用';
      const description = document.createElement('p');
      description.id = 'chatshare-work-description';
      description.textContent = '请继续使用 Chat。当前草稿已保留。';
      const back = document.createElement('button');
      back.type = 'button';
      back.textContent = '返回 Chat';
      const closeNotice = () => {
        dialog.close();
        if (returnFocus && returnFocus.isConnected) returnFocus.focus();
      };
      back.addEventListener('click', closeNotice);
      dialog.addEventListener('cancel', event => {
        event.preventDefault();
        closeNotice();
      });
      dialog.append(title, description, back);
      document.body.append(dialog);
    }
    if (!dialog.open) dialog.showModal();
  }
  function targetOfKey(event, mode) {
    if (event.key === 'Enter' || event.key === ' ') return mode.radio;
    if (event.key === 'Home') return mode.radios[0];
    if (event.key === 'End') return mode.radios[mode.radios.length - 1];
    const delta = {ArrowRight:1, ArrowDown:1, ArrowLeft:-1, ArrowUp:-1}[event.key];
    if (!delta) return null;
    const index = mode.radios.indexOf(mode.radio);
    return mode.radios[(index + delta + mode.radios.length) % mode.radios.length];
  }
  function intercept(event) {
    const mode = modeControl(event.target);
    if (!mode) return;
    // The official container handles dragging starting on Chat or its padding.
    // Stop its gesture before it captures the pointer; ordinary click remains.
    if (event.type === 'pointerdown') {
      event.preventDefault();
      event.stopImmediatePropagation();
      return;
    }
    const target = event.type === 'keydown' ? targetOfKey(event, mode) : mode.radio;
    if (target !== mode.work) return;
    event.preventDefault();
    event.stopImmediatePropagation();
    // Avoid letting pointer-down handlers switch mode before the click guard.
    if (event.type !== 'pointerdown') notice(mode.chat);
  }
  // Window capture precedes React's root handlers. Delegation also covers a
  // mode picker mounted or replaced after initial hydration without polling.
  for (const type of ['pointerdown', 'click', 'keydown'])
    window.addEventListener(type, intercept, true);

  // Replace the entire upstream profile menu, including future menu entries.
  // Use its observed test id, never text matching against chat content.
  let accountDialog, accountTrigger;
  function openAccountMenu(trigger) {
    accountTrigger = trigger;
    if (!accountDialog) {
      accountDialog = document.createElement('dialog');
      accountDialog.id = 'chatshare-account-notice';
      accountDialog.setAttribute('aria-labelledby', 'chatshare-account-title');
      const title = document.createElement('h2');
      title.id = 'chatshare-account-title';
      title.textContent = '账号与套餐';
      const description = document.createElement('p');
      description.textContent = '套餐、账户设置和帮助请前往 Dashboard。';
      const exit = document.createElement('a');
      exit.href = __CHATSHARE_DASHBOARD_URL__;
      exit.textContent = '退出聊天，返回 Dashboard';
      const stay = document.createElement('button');
      stay.type = 'button';
      stay.textContent = '继续聊天';
      stay.style.cssText = 'margin-top:12px;background:#eee;color:#202123';
      function close() {
        accountDialog.close();
        if (accountTrigger && accountTrigger.isConnected) accountTrigger.focus();
      }
      stay.addEventListener('click', close);
      accountDialog.addEventListener('cancel', event => {event.preventDefault();close();});
      accountDialog.append(title, description, exit, stay);
    }
    // The mobile sidebar is an accessibility modal. Mount inside its scope,
    // otherwise the upstream focus manager marks our body-level dialog hidden.
    const host = trigger.closest('[role="dialog"]') || document.body;
    host.append(accountDialog);
    accountDialog.removeAttribute('aria-hidden');
    if (!accountDialog.open) accountDialog.showModal();
  }
  function interceptAccountMenu(event) {
    if (!(event.target instanceof Element)) return;
    const trigger = event.target.closest('[data-testid="accounts-profile-button"]');
    if (!trigger || exclusive) return;
    if (event.type === 'keydown' && !['Enter', ' ', 'ArrowDown', 'ArrowUp'].includes(event.key)) return;
    event.preventDefault();
    event.stopImmediatePropagation();
    if (event.type !== 'pointerdown') openAccountMenu(trigger);
  }
  for (const type of ['pointerdown', 'click', 'keydown', 'contextmenu'])
    window.addEventListener(type, interceptAccountMenu, true);

  // The official composer renders before its model catalog and init response.
  // Let the app consume both before allowing a submit with its current model.
  // This is a UI readiness guard, never model classification or substitution.
  let modelsLoaded = false, initLoaded = false, composerReady = false;
  let preparationFailed = false, composerStatus;
  const preparationContext = __CHATSHARE_PREPARATION_CONTEXT__;
  let activationVerified = !document.prerendering;
  if (preparationContext && !activationVerified) {
    document.documentElement.style.setProperty('visibility', 'hidden', 'important');
    document.documentElement.style.setProperty('opacity', '0', 'important');
    document.addEventListener('prerenderingchange', async () => {
      try {
        performance.mark('chatshare-activation-validation-start');
        const response = await nativeFetch.call(window,
          '/chat/validate?context=' + encodeURIComponent(preparationContext),
          {credentials:'same-origin', cache:'no-store'});
        if (response.status !== 204) throw new Error('Prepared session changed');
        performance.mark('chatshare-activation-validation-end');
        activationVerified = true;
        document.documentElement.style.removeProperty('visibility');
        document.documentElement.style.removeProperty('opacity');
        readyAfterConsumption();
      } catch (_) {
        location.replace(__CHATSHARE_DASHBOARD_URL__);
      }
    }, {once:true});
  }
  function readyAfterConsumption() {
    if (!modelsLoaded || !initLoaded || (preparationContext && !activationVerified)) return;
    if (preparationContext) performance.mark('chatshare-ready-render-scheduled');
    requestAnimationFrame(() => {
      if (preparationContext) performance.mark('chatshare-ready-render-first-frame');
      requestAnimationFrame(() => {
      if (preparationContext && (!activationVerified || document.prerendering)) return;
      if (composerReady) return;
      composerReady = true;
      performance.mark('chatshare-composer-ready');
      resumeAuxiliary();
      if (composerStatus) showComposerStatus();
      });
    });
  }

  // Delay only observed auxiliary GETs. Core identity/model/init/consent and all
  // mutations remain immediate. Any user interaction releases deferred work.
  let releaseAuxiliary;
  const auxiliaryReady = new Promise(resolve => { releaseAuxiliary = resolve; });
  const auxiliaryDeadline = setTimeout(releaseAuxiliary, 5000);
  function resumeAuxiliary() { clearTimeout(auxiliaryDeadline); releaseAuxiliary(); }
  document.addEventListener('pointerdown', resumeAuxiliary, {capture:true, once:true});
  document.addEventListener('keydown', resumeAuxiliary, {capture:true, once:true});
  const auxiliaryPaths = new Set([
    '/backend-api/user_surveys/active', '/backend-api/prompt_library/',
    '/backend-api/settings/voices', '/backend-api/amphora/notifications',
    '/backend-api/beacons/home', '/backend-api/pageConfigs/billing',
    '/backend-api/tpp/default-tab-recommendation',
    '/backend-api/calpico/chatgpt/rooms/summary', '/backend-api/gizmos/snorlax/sidebar'
  ]);
  function waitForCore(signal) {
    if (!signal) return auxiliaryReady;
    if (signal.aborted) return Promise.reject(signal.reason);
    return new Promise((resolve, reject) => {
      const abort = () => {signal.removeEventListener('abort', abort); reject(signal.reason);};
      signal.addEventListener('abort', abort, {once:true});
      auxiliaryReady.then(() => {signal.removeEventListener('abort', abort); resolve();});
    });
  }

  function showComposerStatus() {
    if (!composerStatus) {
      composerStatus = document.createElement('p');
      composerStatus.id = 'chatshare-composer-status';
      composerStatus.setAttribute('role', 'status');
      document.body.append(composerStatus);
    }
    composerStatus.textContent = composerReady
      ? '聊天已就绪，请点击发送。草稿已保留。'
      : preparationFailed
        ? '聊天准备未完成，请刷新页面重试。草稿已保留，可先复制。'
        : '正在准备聊天，请稍候再发送。草稿已保留。';
  }
  function guardComposer(event) {
    if (!(event.target instanceof Element)) return;
    const target = event.target;
    const submit = event.type === 'submit'
      ? target.matches('form') && target.querySelector('#prompt-textarea')
      : event.type === 'keydown'
        ? event.key === 'Enter' && !event.shiftKey && !event.isComposing &&
          target.closest('#prompt-textarea')
        : target.closest('#composer-submit-button[data-testid="send-button"]');
    if (!submit) return;
    if (composerReady) {
      if (composerStatus) { composerStatus.remove(); composerStatus = null; }
      return;
    }
    event.preventDefault();
    event.stopImmediatePropagation();
    showComposerStatus();
  }
  for (const type of ['pointerdown', 'click', 'keydown', 'submit'])
    window.addEventListener(type, guardComposer, true);
  async function observePreparation(response, preparation) {
    if (composerReady) return;
    try {
      if (!response.ok) throw new Error('Preparation unavailable');
      const body = await response.clone().json();
      const valid = preparation === 'models'
        ? Array.isArray(body.models) && body.models.length > 0
        : typeof body.default_model_slug === 'string' && body.default_model_slug.length > 0;
      if (!valid) throw new Error('Preparation incomplete');
      if (preparationContext) performance.mark('chatshare-official-' + preparation + '-consumed');
      if (preparation === 'models') modelsLoaded = true;
      else initLoaded = true;
      readyAfterConsumption();
    } catch (_) {
      preparationFailed = true;
      showComposerStatus();
    }
  }

  let trialDialog, trialFocus;
  function trialNotice() {
    if (trialDialog && trialDialog.open) return;
    trialFocus = document.activeElement;
    if (!trialDialog) {
      trialDialog = document.createElement('dialog');
      trialDialog.id = 'chatshare-trial-notice';
      trialDialog.setAttribute('aria-labelledby', 'chatshare-trial-title');
      trialDialog.setAttribute('aria-describedby', 'chatshare-trial-description');
      const title = document.createElement('h2');
      title.id = 'chatshare-trial-title';
      title.textContent = '试用机会已用尽';
      const description = document.createElement('p');
      description.id = 'chatshare-trial-description';
      description.textContent = '购买套餐后即可继续聊天。当前草稿已保留。';
      const purchase = document.createElement('a');
      purchase.href = __CHATSHARE_STORE_URL__;
      purchase.textContent = '选购套餐';
      const close = document.createElement('button');
      close.type = 'button';
      close.textContent = '关闭';
      const dismiss = () => {
        trialDialog.close();
        if (trialFocus && trialFocus.isConnected) trialFocus.focus();
      };
      close.addEventListener('click', dismiss);
      trialDialog.addEventListener('cancel', event => {
        event.preventDefault();
        dismiss();
      });
      const actions = document.createElement('div');
      actions.className = 'actions';
      actions.append(purchase, close);
      trialDialog.append(title, description, actions);
      document.body.append(trialDialog);
    }
    trialDialog.showModal();
  }
  const nativeFetch = window.fetch;
  // Only the observed new-conversation init and models read are speculated. Results stay in this
  // document and are handed to one matching official caller for 15s after completion.
  const earlyPreparation = new Map();
  const earlySlots = new Set();
  function disposeEarly(key, slot) {
    clearTimeout(slot.timeout);
    slot.controller.abort();
    earlySlots.delete(slot);
    if (earlyPreparation.get(key) === slot) earlyPreparation.delete(key);
  }
  // Captured from the official new-conversation init, not a generation body.
  const initialInit = preparationContext ? {
    requested_default_model:null, conversation_id:null,
    timezone:Intl.DateTimeFormat().resolvedOptions().timeZone,
    timezone_offset_min:new Date().getTimezoneOffset(), conversation_origin:null
  } : null;
  function matchesInitialInit(body) {
    if (!initialInit || typeof body !== 'string') return false;
    try {
      const value = JSON.parse(body);
      const fields = body.match(/"(?:\\.|[^"\\])*"\s*:/g) || [];
      return value && !Array.isArray(value) && fields.length === Object.keys(initialInit).length &&
        Object.keys(value).length === Object.keys(initialInit).length &&
        Object.keys(initialInit).every(key => Object.hasOwn(value, key) && value[key] === initialInit[key]);
    } catch (_) { return false; }
  }
  if (preparationContext) {
    for (const [method, path] of [
      ['GET', '/backend-api/models?iim=false&is_gizmo=false&supports_model_picker_upgrade_presets=true'],
      ['POST', '/backend-api/conversation/init']
    ]) {
      const controller = new AbortController();
      const name = method === 'GET' ? 'models' : 'init';
      const slot = {completedAt:null, controller, name};
      earlySlots.add(slot);
      performance.mark('chatshare-early-' + name + '-start');
      const key = method + ':' + path;
      slot.timeout = setTimeout(() => disposeEarly(key, slot), 15000);
      slot.promise = nativeFetch.call(window, path,
        {method, credentials:'same-origin', signal:controller.signal,
         ...(method === 'POST' ? {headers:{'Content-Type':'application/json'}, body:JSON.stringify(initialInit)} : {})})
        .then(async response => {
          if (!response.ok) throw new Error('Preparation failed');
          const body = await response.clone().json();
          if (!(name === 'models' ? Array.isArray(body.models) && body.models.length > 0
              : typeof body.default_model_slug === 'string' && body.default_model_slug.length > 0)) {
            throw new Error('Preparation incomplete');
          }
          if (controller.signal.aborted) return null;
          clearTimeout(slot.timeout);
          slot.completedAt = performance.now();
          slot.timeout = setTimeout(() => disposeEarly(key, slot), 15000);
          performance.mark('chatshare-early-' + name + '-end');
          return response;
        }).catch(() => { disposeEarly(key, slot); return null; });
      earlyPreparation.set(key, slot);
    }
    window.addEventListener('pagehide', () => {
      earlySlots.forEach(slot => {clearTimeout(slot.timeout); slot.controller.abort();});
      earlySlots.clear();
      earlyPreparation.clear();
    }, {once:true});
  }
  function waitForPrepared(promise, signal) {
    signal.throwIfAborted();
    return new Promise((resolve, reject) => {
      const abort = () => { signal.removeEventListener('abort', abort); reject(signal.reason); };
      signal.addEventListener('abort', abort, {once:true});
      promise.then(value => { signal.removeEventListener('abort', abort); resolve(value); },
        error => { signal.removeEventListener('abort', abort); reject(error); });
    });
  }
  async function reusedPreparation(request) {
    if (!preparationContext) return null;
    const url = new URL(request.url);
    if (url.origin !== location.origin) return null;
    const key = request.method + ':' + url.pathname + url.search;
    const slot = earlyPreparation.get(key);
    if (!slot) return null;
    if (request.method === 'POST' && !matchesInitialInit(await request.clone().text())) return null;
    // POST body inspection yields: another matching caller may consume first.
    if (earlyPreparation.get(key) !== slot) return null;
    earlyPreparation.delete(key);
    try {
      const response = await waitForPrepared(slot.promise, request.signal);
      request.signal.throwIfAborted();
      if (response && !slot.controller.signal.aborted && slot.completedAt !== null &&
          performance.now() - slot.completedAt < 15000) {
        performance.mark('chatshare-early-' + slot.name + '-reused');
        return response.clone();
      }
      return null;
    } finally {
      // A consumed or cancelled caller never leaves private responses/timers behind.
      clearTimeout(slot.timeout);
      earlySlots.delete(slot);
      if (slot.completedAt === null) slot.controller.abort();
    }
  }
  function allowedBackground(method, url, body) {
    if (['GET', 'HEAD', 'OPTIONS'].includes(method)) return true;
    if (method !== 'POST' || url.origin !== location.origin || url.search) return false;
    if (['/backend-api/sentinel/chat-requirements/prepare',
         '/backend-api/sentinel/chat-requirements/finalize'].includes(url.pathname)) return true;
    if (url.pathname === '/backend-api/conversation/init' && matchesInitialInit(body)) return true;
    return ['/backend-api/f/conversation/prepare', '/backend-alt/f/conversation/prepare'].includes(url.pathname) &&
      (body == null || (typeof body === 'string' && ['', '{}'].includes(body.trim())));
  }
  function blockedWrite() { return new DOMException('Writes are unavailable before activation', 'AbortError'); }
  async function prerenderReadOnly(input, init) {
    if (!preparationContext || activationVerified) return;
    // Inspect a clone: constructing from the official Request transfers its
    // body, which would otherwise break the later native dispatch.
    const request = new Request(input instanceof Request ? input.clone() : input, init);
    const body = request.body ? await request.clone().text() : null;
    if (!allowedBackground(request.method, new URL(request.url), body)) throw blockedWrite();
  }
  if (preparationContext) {
    // Alternate browser transports must not bypass the concealed-document guard.
    const opened = new WeakMap(), open = XMLHttpRequest.prototype.open, send = XMLHttpRequest.prototype.send;
    XMLHttpRequest.prototype.open = function(method, url, ...args) {
      opened.set(this, {method:String(method).toUpperCase(), url:new URL(url, location.href)});
      return open.call(this, method, url, ...args);
    };
    XMLHttpRequest.prototype.send = function(body) {
      const request = opened.get(this);
      if (!activationVerified && (!request || !allowedBackground(request.method, request.url, body))) throw blockedWrite();
      return send.call(this, body);
    };
    const beacon = navigator.sendBeacon.bind(navigator);
    navigator.sendBeacon = (...args) => activationVerified ? beacon(...args) : false;
    window.addEventListener('submit', event => {
      if (!activationVerified) { event.preventDefault(); event.stopImmediatePropagation(); }
    }, true);
  }
  function observeOfficialConsumption(response, preparation) {
    for (const name of ['json', 'text', 'arrayBuffer', 'blob', 'formData']) {
      const consume = response[name].bind(response);
      response[name] = async function(...args) {
        // Inspect a native clone before the caller's normal cleanup aborts it.
        const inspection = Response.prototype.clone.call(response);
        const value = await consume(...args);
        await observePreparation(inspection, preparation);
        return value;
      };
    }
    const clone = response.clone.bind(response);
    response.clone = () => observeOfficialConsumption(clone(), preparation);
    return response;
  }
  async function fetchPreparation(input, init, receiver) {
    // Only models/init use this path. The official app must consume the recovered
    // response itself so its model state and our readiness state agree.
    const request = new Request(input, init);
    const prepared = await reusedPreparation(request);
    if (prepared) return prepared;
    for (let attempt = 0; ; attempt++) {
      request.signal.throwIfAborted();
      const controller = new AbortController();
      const abort = () => controller.abort(request.signal.reason);
      request.signal.addEventListener('abort', abort, {once:true});
      const timeout = setTimeout(() => controller.abort(
        new DOMException('Chat preparation timed out', 'TimeoutError')), 15000);
      let response;
      try {
        response = await nativeFetch.call(receiver, request.clone(), {signal:controller.signal});
        if (![502, 503, 504].includes(response.status) || attempt === 2) {
          // Initialization is small JSON, not a generation stream. Complete its
          // body inside the same budget; preserve the native response for the app.
          await response.clone().arrayBuffer();
          request.signal.throwIfAborted();
          return response;
        }
        if (response.body) await response.body.cancel();
      } catch (error) {
        if (request.signal.aborted) throw request.signal.reason;
        // Body readers report AbortError even when our deadline caused abort.
        if (controller.signal.aborted) error = controller.signal.reason;
        if (attempt === 2 || (response && [401, 403, 429].includes(response.status)) ||
            !['TypeError', 'TimeoutError'].includes(error.name)) throw error;
      } finally {
        clearTimeout(timeout);
        request.signal.removeEventListener('abort', abort);
      }
      // Cancellation also interrupts the retry delay, without dispatching again.
      await new Promise((resolve, reject) => {
        request.signal.throwIfAborted();
        const abort = () => {
          clearTimeout(timer);
          request.signal.removeEventListener('abort', abort);
          reject(request.signal.reason);
        };
        const timer = setTimeout(() => {
          request.signal.removeEventListener('abort', abort);
          resolve();
        }, 400 * (attempt + 1));
        request.signal.addEventListener('abort', abort, {once:true});
      });
    }
  }

  let lastDraft = '';
  document.addEventListener('input', event => {
    if (event.target instanceof Element && event.target.closest('#prompt-textarea'))
      lastDraft = event.target.closest('#prompt-textarea').innerText || '';
  }, true);
  function pendingNotice(controller, draft) {
    const box = document.createElement('aside');
    box.id = 'chatshare-request-status';
    box.setAttribute('role', 'status');
    box.style.cssText = 'position:fixed;bottom:100px;left:50%;transform:translateX(-50%);z-index:10000;background:#fff;color:#171717;border:1px solid #ddd;padding:12px 16px;border-radius:12px;max-width:90vw;box-shadow:0 4px 20px #0002';
    const text = document.createElement('span');
    text.textContent = '请求处理中… ';
    const cancel = document.createElement('button');
    cancel.textContent = '取消等待';
    cancel.onclick = () => {controller.abort(); text.textContent = '已取消等待。'; preserve();};
    let preserved = false;
    function preserve() {
      if (preserved) return;
      preserved = true;
      cancel.remove();
      if (draft) {
        const area = document.createElement('textarea');
        area.readOnly = true; area.value = draft; area.setAttribute('aria-label', '保留的草稿');
        area.style.cssText = 'display:block;width:100%;margin:8px 0';
        box.append(area);
      }
      const close = document.createElement('button');
      close.textContent = '关闭'; close.onclick = () => box.remove(); box.append(close);
    }
    box.append(text, cancel); document.body.append(box);
    return {remove: () => box.remove(), failed: message => {text.textContent = message; preserve();}};
  }
  const historyUuid = '[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}';
  const historyPage = new RegExp('^/c/(' + historyUuid + ')/?$');
  const historyDetail = new RegExp('^/backend-(?:api|alt)/conversations?/(' + historyUuid + ')/?$');
  const currentHistoryId = () => location.pathname.match(historyPage)?.[1] || '';
  function retryAfterSeconds(response) {
    const raw = response.headers.get('Retry-After') || '';
    const seconds = Number(raw);
    const delay = Number.isNaN(seconds) ? (Date.parse(raw) - Date.now()) / 1000 : seconds;
    return Number.isFinite(delay) && delay > 0 ? Math.ceil(delay) : 0;
  }
  let historyRecovery;
  function showHistoryRecovery(cid, delay) {
    historyRecovery?.close();
    const box = document.createElement('aside');
    box.id = 'chatshare-history-recovery'; box.setAttribute('role', 'status');
    const text = document.createElement('p');
    const reopen = document.createElement('button'), dismiss = document.createElement('button');
    reopen.type = dismiss.type = 'button';
    reopen.textContent = '重新打开此会话'; dismiss.textContent = '关闭';
    // Tick in small steps: a valid long Retry-After can exceed the browser's
    // maximum timeout. Expiry only enables this explicit navigation action.
    const deadline = performance.now() / 1000 + delay;
    const remaining = () => Math.max(0, Math.ceil(deadline - performance.now() / 1000));
    let timer, closed = false;
    const navigationMethods = [];
    function close() {
      if (closed) return;
      closed = true;
      clearTimeout(timer);
      window.removeEventListener('pagehide', close);
      window.removeEventListener('popstate', navigated);
      for (const [name, original, wrapped] of navigationMethods)
        if (history[name] === wrapped) history[name] = original;
      box.remove();
      if (historyRecovery?.close === close) historyRecovery = null;
    }
    function navigated() {
      // The official error handler returns to '/', where recovery must remain.
      const current = currentHistoryId();
      if (current && current !== cid) close();
    }
    function update() {
      if (closed) return;
      const wait = remaining();
      reopen.disabled = wait > 0;
      text.textContent = wait ? `历史暂时无法读取，请等待 ${wait} 秒后再试。`
        : '可以尝试重新打开此会话。此操作不会重新发送消息。';
      if (wait) timer = setTimeout(update, 1000);
    }
    reopen.onclick = () => {
      if (closed || remaining()) return;
      close();
      location.assign('/c/' + cid);
    };
    dismiss.onclick = close;
    for (const name of ['pushState', 'replaceState']) {
      const original = history[name];
      const wrapped = function(...args) {
        const result = original.apply(this, args);
        navigated();
        return result;
      };
      navigationMethods.push([name, original, wrapped]);
      history[name] = wrapped;
    }
    window.addEventListener('pagehide', close);
    window.addEventListener('popstate', navigated);
    box.append(text, reopen, dismiss); document.body.append(box);
    historyRecovery = {cid, close};
    update();
  }
  window.fetch = async function(input, init) {
    await prerenderReadOnly(input, init);
    let generation = false, preparation, auxiliary = false;
    let detailId = '', requestedHistoryId = '';
    const requestSignal = (init && init.signal) || (input instanceof Request ? input.signal : null);
    try {
      const url = new URL(input instanceof Request ? input.url : input, location.href);
      const method = String((init && init.method) || (input instanceof Request ? input.method : 'GET')).toUpperCase();
      generation = method === 'POST' && url.origin === location.origin &&
        /^\/backend-(?:api|alt)\/(?:f\/)?conversation$/.test(url.pathname);
      if (url.origin === location.origin) {
        if (method === 'GET') {
          detailId = url.pathname.match(historyDetail)?.[1] || '';
          if (detailId && detailId === currentHistoryId()) requestedHistoryId = detailId;
        }
        auxiliary = method === 'GET' && auxiliaryPaths.has(url.pathname);
        if (method === 'GET' && /^\/backend-(?:api|alt)\/models\/?$/.test(url.pathname)) preparation = 'models';
        if (['GET', 'POST'].includes(method) && /^\/backend-(?:api|alt)\/conversation\/init$/.test(url.pathname)) preparation = 'init';
      }
    } catch (_) { /* Let native fetch own malformed inputs and their errors. */ }
    let notice, timer, controller, sourceSignal;
    const draft = generation ? (document.querySelector('#prompt-textarea')?.innerText || lastDraft) : '';
    if (generation) {
      controller = new AbortController();
      sourceSignal = (init && init.signal) || (input instanceof Request ? input.signal : null);
      init = {...init, signal: sourceSignal ? AbortSignal.any([sourceSignal, controller.signal]) : controller.signal};
      timer = setTimeout(() => {notice = pendingNotice(controller, draft);}, 800);
    }
    function finishPending() {
      if (timer) clearTimeout(timer);
    }
    const pending = preparation
      ? fetchPreparation(input, init, this)
      : auxiliary && !composerReady
        ? waitForCore((init && init.signal) || (input instanceof Request ? input.signal : null))
          .then(() => nativeFetch.call(this, input, init))
        : nativeFetch.call(this, input, init);
    return pending.then(async response => {
      finishPending();
      if (detailId && !requestSignal?.aborted) {
        if (response.ok && historyRecovery?.cid === detailId) historyRecovery.close();
        const delay = retryAfterSeconds(response);
        if (requestedHistoryId && (currentHistoryId() === requestedHistoryId || location.pathname === '/') &&
            (response.status === 429 || (response.status === 503 && delay))) {
          showHistoryRecovery(requestedHistoryId, delay || 30);
        }
      }
      if (generation && (response.status === 429 || response.headers.get('X-Antiban-Denial-Reason'))) {
        if (!notice) notice = pendingNotice(controller, draft);
        const delay = retryAfterSeconds(response) || (response.status === 429 ? 30 : 0);
        notice.failed(delay ? `当前请求受限，请等待 ${delay} 秒后手动重试。草稿已保留。`
          : '当前功能暂不可用，请稍后重试。草稿已保留。');
      } else if (notice) notice.remove();
      // The caller may abort its signal immediately after consuming JSON.
      // Finish inspecting this small initialization body first; otherwise that
      // normal cleanup aborts our clone and permanently locks a ready composer.
      // Generation streams are never inspected or delayed here.
      if (preparation) {
        if (preparationContext) observeOfficialConsumption(response, preparation);
        else await observePreparation(response, preparation);
      }
      if (generation && response.status === 402) {
        // The official client aborts denied requests as soon as fetch resolves.
        // Finish this small denial read before handing back the native Response;
        // successful streams never wait for inspection or lose their body.
        try {
          const payload = await response.clone().json();
          if (payload && payload.detail === 'Trial unavailable; choose a subscription') trialNotice();
        } catch (_) { /* Preserve the native response and caller abort semantics. */ }
      }
      return response;
    }, error => {
      finishPending();
      if (generation) {
        if (!notice) notice = pendingNotice(controller, draft);
        notice.failed('本次请求未完成。草稿已保留，请确认聊天记录后再发送。');
      }
      if (preparation && !composerReady) {
        preparationFailed = true;
        showComposerStatus();
      }
      throw error;
    });
  };
})();
"""


_QUOTA_SCRIPT = r"""
(() => {
  let badge, currentQuota;
  const originalMenuAttributes = new WeakMap();
  const researchSelector = '[data-composer-plugin-impression-id="connector_openai_deep_research"] [tabindex]';
  function annotateResearch() {
    if (!currentQuota) return;
    document.querySelectorAll(researchSelector).forEach(item => {
      const exhausted = currentQuota.available === 0;
      if (exhausted) {
        if (!originalMenuAttributes.has(item)) originalMenuAttributes.set(item, {disabled:item.getAttribute('aria-disabled'),title:item.getAttribute('title')});
        item.dataset.chatshareQuotaDisabled = 'true';
        if (item.getAttribute('aria-disabled') !== 'true') item.setAttribute('aria-disabled', 'true');
        item.title = '个人深度研究额度已用尽；普通聊天仍可使用';
      } else if (item.dataset.chatshareQuotaDisabled) {
        delete item.dataset.chatshareQuotaDisabled;
        const original = originalMenuAttributes.get(item);
        for (const [attribute,value] of [['aria-disabled',original?.disabled],['title',original?.title]]) {
          if (value == null) item.removeAttribute(attribute); else item.setAttribute(attribute,value);
        }
        originalMenuAttributes.delete(item);
      }
    });
  }
  function guardResearch(event) {
    const item = event.target instanceof Element && event.target.closest(researchSelector);
    if (!item || currentQuota?.available !== 0 || (event.type === 'keydown' && !['Enter',' '].includes(event.key))) return;
    event.preventDefault(); event.stopImmediatePropagation();
    if (badge) { badge.textContent = '个人深度研究额度已用尽，请等待恢复；普通聊天仍可使用。草稿已保留。'; badge.scrollIntoView({block:'nearest'}); }
  }
  document.addEventListener('click', guardResearch, true);
  document.addEventListener('keydown', guardResearch, true);
  const quotaObserver = new MutationObserver(annotateResearch);
  function observeMenu() { quotaObserver.observe(document.documentElement,{childList:true,subtree:true,attributes:true,attributeFilter:['aria-disabled']}); }
  if (document.body) observeMenu(); else document.addEventListener('DOMContentLoaded',observeMenu,{once:true});
  async function updateQuota() {
    if (document.hidden || !document.querySelector('#prompt-textarea')) return;
    try {
      const response = await fetch('/backend-api/chatshare/feature-quotas');
      if (!response.ok) return;
      const quota = await response.json();
      if (quota.status === 'shared_pool') return;
      currentQuota = quota;
      annotateResearch();
      const form = document.querySelector('#prompt-textarea')?.closest('form');
      if (!form) return;
      if (!badge || !badge.isConnected) {
        badge = document.createElement('p');
        badge.id = 'chatshare-personal-quota';
        badge.setAttribute('role', 'status');
        badge.style.cssText = 'font-size:12px;line-height:1.5;text-align:center;margin:4px 8px;color:var(--text-secondary,#71717a)';
        form.appendChild(badge);
      }
      badge.textContent = Number.isInteger(quota.available)
        ? `深度研究：个人剩余 ${quota.available} 次 · 进行中 ${quota.reserved} 次 · 新研究占用1次${quota.status !== 'measured' ? ' · 待同步' : ''}`
        : '深度研究：个人额度待同步；普通聊天不受影响';
      badge.title = quota.reset_at
        ? '预计恢复：' + new Date(quota.reset_at * 1000).toLocaleString('zh-CN', {timeZone:'Asia/Shanghai'}) + '（北京时间）。新研究将占用1次，取消后也可能扣次。'
        : '新研究将占用1次，取消后也可能扣次。';
    } catch (_) { /* Preserve labelled last observation and the native composer. */ }
  }
  setInterval(updateQuota, 30000);
  document.addEventListener('visibilitychange', updateQuota);
  setTimeout(updateQuota, 5000);
})();
"""


def inject_chat_ui_policy(document: str, *, preparation_context: str | None = None) -> str:
    """Install before upstream scripts; preserve an existing CSP script nonce."""
    if re.search(r'\bid=["\']' + _MARKER + r'["\']', document):
        return document
    parser = _ScriptNonce()
    parser.feed(document)
    nonce = f' nonce="{escape(parser.nonce, quote=True)}"' if parser.nonce else ''
    from utils import configs
    store_url = json.dumps(configs.chat_website_origin.rstrip('/') + '/store').replace('<', '\\u003c')
    from gateway.account_surface import dashboard_url
    dashboard = json.dumps(dashboard_url()).replace('<', '\\u003c')
    from gateway.account_surface import is_exclusive
    script = (_SCRIPT.replace('__CHATSHARE_STORE_URL__', store_url)
              .replace('__CHATSHARE_DASHBOARD_URL__', dashboard)
              .replace('__CHATSHARE_EXCLUSIVE__', json.dumps(is_exclusive()))
              .replace('__CHATSHARE_PREPARATION_CONTEXT__', json.dumps(preparation_context).replace('<', '\\u003c')))
    recovery = _STYLESHEET_RECOVERY.replace('__CHATSHARE_DASHBOARD_URL__', dashboard)
    from gateway.chat_access import current
    from gateway.history_continuity import browser_config
    from pathlib import Path
    context = current()
    continuity = Path(__file__).with_name('history_continuity.js').read_text().replace(
        '__CHATSHARE_CONTINUITY__', json.dumps(browser_config(context) if context else None).replace('<', '\\u003c'))
    diagnostics_script = (_TEMPLATES / 'diagnostics.js').read_text()
    fragment = (f'<style{nonce}>{_STYLE}</style>'
                f'<script id="{_MARKER}"{nonce}>{diagnostics_script}{_COMPOSER_ICONS}{continuity}{script}{_QUOTA_SCRIPT}</script>'
                f'<script id="chatshare-stylesheet-recovery"{nonce}>{recovery}</script>')
    opening = re.search(r'<head\b[^>]*>', document, re.IGNORECASE)
    if opening:
        from gateway.chat_module_hints import route_hints
        return document[:opening.end()] + fragment + route_hints(document) + document[opening.end():]
    # Official templates have a head; keep the helper well-defined for small
    # operator fixtures while still installing before any application script.
    return fragment + document
