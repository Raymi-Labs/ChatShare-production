"""The courtesy layer: close what the wall refuses, before anybody clicks it.

The wall in `policy.py` is the thing that works, and it works by refusing a
request. What it cannot do is tell anyone in advance, so without this a passenger
clicks `分享` and reads whatever the page's own error path produces. This module
closes that gap and nothing else: it is decoration on top of a wall, and if it
ever fails the wall is unchanged.

**A stylesheet first, a script only where a stylesheet cannot reach.** That split
is not a preference, it is what two rounds of passenger reports taught:

  * A stylesheet matches an element *when it appears*. Marking by script means
    marking *after* each render, and the interface arrives in several renders — so
    the marks arrived in several waves, one MutationObserver tick apart, and the
    controls were briefly bright on every load. A rule has no such lag and no
    first-paint gap, because it is in the document before anything is painted.
  * `pointer-events: none` closes a control completely: no click, no keyboard
    landing, and — the part a click handler cannot do — **no hover**, so a row
    whose hover opens a submenu can no longer open one. A click interceptor is
    powerless against a menu that opens on pointer-enter; measured: the closed
    `更多` row still popped its two submenu entries out on hover.
  * `!important` is load-bearing. React re-renders these controls and writes
    their `style` attribute itself, which is why the first version re-marked on
    every mutation; a stylesheet rule with `!important` simply wins, and the
    observer is no longer needed for correctness.

What is left for the script is the controls with nothing stable to select on —
measured: the sidebar's `更多` row is a bare `div` with no role, no id, no test
id, no href, and a class shared with every other menu row. The script applies the
same two properties to those, and to every marked row it also attaches the
reason, because a control that is dimmed with no explanation reads as a bug.

Three things it deliberately does not do:

  * **No inline script.** Upstream sends a Content-Security-Policy for the page,
    and an inline `<script>` would be the first thing it blocks. The script is
    served from our own origin, which `script-src 'self'` allows. The `<style>`
    travels inline, which that policy also allows (`style-src 'unsafe-inline'`) —
    and if it ever stops allowing it, the script still applies the same
    properties, one render later. The two paths are redundant on purpose.
  * **No hard failure.** Everything is wrapped, so a broken marker leaves a page
    that works and a wall that still refuses.
  * **No matching on user text.** A conversation titled `projects` is not the
    Projects entry; links into user content are skipped.
"""
from __future__ import annotations

import hashlib
import json

from . import policy
from dataclasses import dataclass
from functools import lru_cache

# Our own namespace, served by `app.py` before the whitelist is consulted: it is
# ours, not upstream's, so the wall has no opinion about it.
PREFIX = "__chatshare"
SCRIPT_PATH = f"{PREFIX}/guard.js"

# The two properties that make a control inert and visibly so. Written once
# because the stylesheet and the script must agree.
INERT = "opacity:.45 !important;pointer-events:none !important;"

# What counts as an interactive control inside a scope. One definition, used by
# the stylesheet, the script and the tests — it used to be this tuple *and* a
# hand-written copy of the same list inside the script, which is two places to
# keep in step for no gain.
SCOPE_ITEMS = ("a[href]", "button", '[role="button"]', '[role="radio"]',
               '[role="menuitem"]', '[role="menuitemcheckbox"]')
SCRIPT_ITEMS = ",".join(SCOPE_ITEMS)

# What counts as one of the surface switcher's choices. Broader than
# `SCOPE_ITEMS`: the second measured build renders its two buttons with
# `aria-pressed` rather than `role="radio"`, and the container is a plain
# `role="group"`. Keyed on the child control so the container's padding can be
# told apart from a real choice.
SWITCH_ITEMS = ("button", '[role="radio"]', '[role="button"]', '[aria-pressed]')
SCRIPT_SWITCH_ITEMS = ",".join(SWITCH_ITEMS)

_SCRIPT_BODY = r"""
(function(){
try{
  var me=document.currentScript;
  var plan=JSON.parse(me.getAttribute('data-closed')||'{}');
  var within=plan.within||[], labels=plan.labels||[], css=plan.css||[];
  var scopes=plan.scopes||[];
  var spent=plan.spent||[];
  // Selectors that must keep their colour. Checked before anything dims, so a
  // text match cannot undo the stylesheet's decision — the account's own name
  // is inside one of these, and "Lipke Novik Plus，打开…" would otherwise match
  // the profile phrase and go grey.
  var SHOWN=(plan.shown||[]).join(',');
  function isShown(node){
    if(!SHOWN||!node.closest) return false;
    try{ return !!node.closest(SHOWN); }catch(error){ return false; }
  }
  var MAX_LABEL=26, MAX_TEXT=72;
  var USER_CONTENT=plan.user_content||'a[href^="/c/"]';
  var ITEMS=__ITEMS__;

  // What a control calls itself. Used where the node is already known to be a
  // control — a scope's own items, or the thing that was clicked — so a
  // container's concatenated text cannot be mistaken for a label here.
  // `textOf` below is the careful version, for sweeping arbitrary nodes.
  function labelOf(node){
    var a=(node.getAttribute&&node.getAttribute('aria-label')||'').trim();
    return a||(node.textContent||'').trim();
  }

  // A scope's selector may be one the browser cannot parse — `:has()` is in
  // use, and an engine without it throws. Wrapped per scope rather than left to
  // the outer `try`, because that one would take every *other* scope down with
  // it and the stylesheet half would be enforcing rules the script no longer
  // explains.
  function hosts(selector){
    try{ return document.querySelectorAll(selector); }
    catch(error){ return []; }
  }

  function scopeFor(node){
    for(var i=0;i<scopes.length;i++){
      var found=hosts(scopes[i][0]);
      for(var h=0;h<found.length;h++){
        if(found[h].contains(node)) return scopes[i];
      }
    }
    return null;
  }

  // Inside a scope the rule is inverted: the stylesheet closed everything the
  // moment it existed, and this re-opens the exceptions and explains the rest.
  // Inline `!important` is the only thing that outranks a rule that is also
  // `!important` — a plain inline style would lose to it.
  //
  // A passenger's own content is exempted by the stylesheet, not here. Doing it
  // here was a measured mistake twice over: `continue` only skipped *adding* a
  // mark, so the rule that had already closed the control stayed in force, and
  // the "is it in a conversation row" walk answered wrongly in both directions —
  // `最近` was called user content because a conversation link sits under it,
  // while a row's own pin button was not, because the link is its *ancestor*
  // rather than its descendant.
  function isHistoryRetry(node){
    if(!node.matches('button[type="button"]')||!node.closest('nav')) return false;
    var label=labelOf(node);
    if(label!=='重试'&&label!=='Retry') return false;
    var status=node.closest('[role="status"]');
    if(!status||status.getAttribute('aria-busy')!=='false') return false;
    var controls=status.querySelectorAll(ITEMS);
    if(controls.length!==1||controls[0]!==node) return false;
    var text=(status.textContent||'').replace(/\s+/g,' ').trim();
    return text==='无法加载历史记录 '+label||text==='无法加载历史记录'+label
      ||text==='Unable to load history '+label||text==='Unable to load history'+label;
  }

  function applyScopes(){
    for(var i=0;i<scopes.length;i++){
      var scope=scopes[i], allow=scope[1], note=scope[2];
      var found=hosts(scope[0]);
      for(var h=0;h<found.length;h++){
        var items=found[h].querySelectorAll(scope[3]||ITEMS);
        for(var j=0;j<items.length;j++){
          var node=items[j];
          var historyRetry=scope[0]==='nav'&&isHistoryRetry(node);
          if(node.getAttribute('data-chatshare-history-retry')&&!historyRetry){
            node.style.removeProperty('pointer-events');
            node.style.removeProperty('opacity');
            node.removeAttribute('data-chatshare-history-retry');
          }
          if(historyRetry){
            node.setAttribute('data-chatshare-history-retry','1');
            if(node.getAttribute('title')===note) node.removeAttribute('title');
          }
          if(historyRetry||allow.indexOf(labelOf(node))!==-1){
            if(node.style.getPropertyValue('pointer-events')!=='auto'){
              node.style.setProperty('pointer-events','auto','important');
              node.style.setProperty('opacity','1','important');
            }
          }else if(note&&!node.getAttribute('title')){
            // Only when nothing more specific has already explained it: the
            // label list knows why `资料库` is closed, and this does not.
            node.setAttribute('title',note);
          }
        }
      }
    }
  }

  function noteFor(text){
    if(!text||text.length>MAX_TEXT)return null;
    if(text.length<=MAX_LABEL){
      for(var i=0;i<labels.length;i++){ if(text===labels[i][0]) return labels[i][1]; }
      for(var j=0;j<labels.length;j++){
        var key=labels[j][0];
        if(text.indexOf(key)===0&&text.length<=key.length+12) return labels[j][1];
      }
    }
    for(var k=0;k<within.length;k++){
      if(text.indexOf(within[k][0])!==-1) return within[k][1];
    }
    return null;
  }

  function inert(node,note){
    node.style.opacity='0.45';
    node.style.pointerEvents='none';
    if(note) node.setAttribute('title',note);
  }

  // Close a control and the row it sits in. The row matters twice over: it is
  // what looks like a button, and it is what still receives a hover once the
  // control inside it does not — measured: `更多`'s hover-opened submenu belongs
  // to the row, so closing only the inner element left the submenu working.
  // The title goes on the row too, for the same reason: a tooltip on an element
  // that cannot be hovered is never read.
  function close(node,note){
    inert(node,note);
    var row=rowOf(node);
    if(row) inert(row,note);
  }

  // The row is what looks like a button, and for a hover-opened submenu it is the
  // row that owns the handler — not the label inside it.
  //
  // Found by upstream's own row marker rather than by walking while the cursor
  // says "clickable": that heuristic climbed all the way to the sidebar's `nav`
  // and made the whole sidebar inert, so an allowed control two rows away stopped
  // responding. `pointer-events` is inherited, so one level too high is not a
  // cosmetic mistake. If the marker ever changes, a label is dim while the rest of
  // its row still works, which is the direction to fail in. Note most of the closed
  // entries *are* rows — the marker sits on the anchor itself — so they need no
  // walk at all.
  //
  // `[role="menuitem"]` is the second marker, and it is upstream's too. Measured
  // on the conversation options menu, which is portaled to `body` (ancestors
  // `div < div < div < body`) so no region rule reaches it: the `分享` entry has
  // `childElementCount=1`, text is read off leaves, so the label list closed the
  // inner leaf and left the clickable `[role="menuitem"]` around it open. The
  // wall refused the request anyway (403 on `share/create` and `share/v2/create`,
  // measured), so this was the cosmetic half — a control that looks available and
  // answers with the app's own error.
  function rowOf(node){
    var up=node.parentElement;
    for(var depth=0; up&&up!==document.body&&depth<3; depth++){
      if((''+up.className).indexOf('__menu-item')!==-1) return up;
      if(up.getAttribute&&/^menuitem/.test(up.getAttribute('role')||'')) return up;
      up=up.parentElement;
    }
    return null;
  }

  // What no selector can reach. A control's own label is always the text of one
  // of its leaves; an avatar names itself through an attribute instead, and its
  // text is the account's name — the one string this must never match on.
  //
  // `textOf` is why the leaf rule exists and where it stops. Reading
  // `textContent` off any element would match a container on the text of
  // everything inside it — measured on the options menu, whose container reads
  // `分享重命名置顶聊天归档删除`, so a rule keyed on `分享` would close the whole
  // menu. A leaf cannot have that problem. But a leaf is too strict for an
  // interactive control: the menu's `分享` entry wraps its text in one child, so
  // the leaf that matched was the inner span and the clickable
  // `[role="menuitem"]` around it stayed bright. So a control is also allowed to
  // speak for itself, on the condition that its text is the *whole* of its
  // subtree's text — which is what distinguishes a label from a container.
  function textOf(node){
    var aria=(node.getAttribute&&node.getAttribute('aria-label')||'').trim();
    if(aria) return aria;
    var text=(node.textContent||'').trim();
    if(node.childElementCount===0) return text;
    // An interactive control whose text is its own, not a summary of a subtree.
    if(node.matches&&node.matches(ITEMS)){
      var inner=node.querySelectorAll('*'), seen=0;
      for(var i=0;i<inner.length;i++){
        if(inner[i].childElementCount===0&&(inner[i].textContent||'').trim()) seen++;
      }
      if(seen<=1) return text;
    }
    return '';
  }

  // Scoped to a subtree and run on the nodes that were just inserted, rather than
  // sweeping the document on a timer. The timer was the second half of the wave
  // problem: a control that appeared at t was dimmed at t + 400ms, so a render
  // that arrived in four pieces produced four waves. Touching only what changed
  // costs less than the sweep did and needs no delay at all.
  function closeWithin(root){
    if(!root||root.nodeType!==1) return;
    byText(root,textOf(root));
    var nodes=root.querySelectorAll('*');
    for(var i=0;i<nodes.length;i++) byText(nodes[i],textOf(nodes[i]));
    for(var k=0;k<css.length;k++){
      try{
        if(root.matches&&root.matches(css[k][0])&&!isShown(root)) close(root,css[k][1]);
        var hits=root.querySelectorAll(css[k][0]);
        for(var h=0;h<hits.length;h++){
          if(!isShown(hits[h])) close(hits[h],css[k][1]);
        }
      }catch(e){}
    }
  }

  function byText(node,text){
    var note=noteFor(text);
    if(!note||node.closest(USER_CONTENT)||isShown(node)) return;
    close(node,note);
  }

  // Backstop only. `pointer-events: none` already stops every pointer route, but
  // a control reached by keyboard fires a click without ever being hit, and a
  // selector can go stale. Refusing it here costs one listener.
  //
  // It stops at the control, and that bound is the whole correctness of it.
  // Measured: the conversation options menu holds 分享 / 重命名 / 置顶聊天 / 归档 /
  // 删除, so the container's `textContent` is `分享重命名置顶聊天归档删除` — 13
  // characters, under the length cap, and it *contains* `分享`. Walking up from
  // 重命名 reached that container, matched the closed sibling's label, and
  // refused the click. So one closed entry silently killed every other entry in
  // the menu, while all five still looked open (nothing was dimmed: the wall
  // allowed the write, and `PATCH conversation/<id> {title}` answered 200). A
  // walk up a tree cannot tell "this control is closed" from "a closed control
  // is nearby", because `textContent` is the concatenation of the whole subtree.
  //
  // The row is still closed by `close()`, which goes *down* from a match. What
  // this listener must not do is infer a verdict from an ancestor's text.
  function stopClosedControl(event){
    var node=event.target;
    if(!node||!node.closest) return;
    // A passenger's own content is never refused — the same exemption the
    // stylesheet makes, which this must agree with or a control that looks open
    // refuses the click anyway.
    if(node.closest(USER_CONTENT)) return;
    var control=node.closest(ITEMS)||node;
    var scope=scopeFor(control);
    var note=null;
    if(scope&&scope[1].indexOf(labelOf(control))===-1
       &&getComputedStyle(control).pointerEvents==='none'){
      // Inside a scope the stylesheet already closed, reached by keyboard or by a
      // selector that went stale. The computed style is what decides, so an
      // exemption the stylesheet grants is honoured without repeating it here.
      note=scope[2];
    }
    if(!note) note=noteFor(labelOf(control));
    if(!note) return;
    event.preventDefault();
    event.stopPropagation();
  }
  document.addEventListener('click',stopClosedControl,true);
  document.addEventListener('keydown',function(event){
    if(['Enter',' ','ArrowLeft','ArrowRight','ArrowUp','ArrowDown','Home','End'].indexOf(event.key)!==-1)
      stopClosedControl(event);
  },true);

  // What a seat has run out of, in the page's own words.
  //
  // The app leaves a spent feature enabled and answers the refusal with its own
  // generic rate-limit wording, which points at the account rather than at this
  // seat's share. So the sentence is supplied here instead of hoped for: it
  // appears only when something is actually spent, it never takes a click, and
  // it puts itself back if the app re-renders over it.
  //
  // It stays out of the way, so it can be dismissed: the ✕ is the only part of
  // the box that takes a pointer, and the dismissal is recorded against the
  // sentence it hid. Session storage, not a page variable, because the app
  // re-renders the box away and this function runs again from the observer —
  // without a record the same sentence would come straight back. A different
  // sentence is a different notice and is shown once, as it should be.
  var DISMISS_KEY='__chatshare_quota_dismissed', MAX_DISMISSED=20;
  function dismissedNotices(){
    try{
      var list=JSON.parse(window.sessionStorage.getItem(DISMISS_KEY)||'[]');
      return Array.isArray(list)?list:[];
    }catch(error){ return []; }
  }
  function isDismissed(text){
    return dismissedNotices().indexOf(text)!==-1;
  }
  function rememberDismissal(text){
    try{
      var list=dismissedNotices();
      if(list.indexOf(text)===-1) list.push(text);
      if(list.length>MAX_DISMISSED) list=list.slice(list.length-MAX_DISMISSED);
      window.sessionStorage.setItem(DISMISS_KEY,JSON.stringify(list));
    }catch(error){}
  }
  function allowanceNotice(){
    if(!spent.length) return;
    var say=spent.join(' · ');
    var box=document.getElementById('__chatshare_quota');
    if(isDismissed(say)){
      if(box&&box.parentNode) box.parentNode.removeChild(box);
      return;
    }
    if(box){ if(box.getAttribute('data-say')===spent.join(' | ')) return;
             box.parentNode.removeChild(box); }
    box=document.createElement('div');
    box.id='__chatshare_quota';
    box.setAttribute('data-say',spent.join(' | '));
    box.style.cssText='position:fixed;left:12px;bottom:12px;z-index:2147483646;'
      +'display:flex;align-items:flex-start;gap:10px;'
      +'max-width:min(60vw,520px);padding:8px 12px;border-radius:9px;'
      +'background:rgba(28,28,26,.92);color:#fff;font-size:12.5px;line-height:1.5;'
      +'font-family:system-ui,-apple-system,"PingFang SC",sans-serif;'
      +'box-shadow:0 2px 10px rgba(0,0,0,.22);pointer-events:none;';
    var text=document.createElement('span');
    text.textContent=say;
    text.style.cssText='flex:1;min-width:0;';
    box.appendChild(text);
    var dismiss=document.createElement('button');
    dismiss.type='button';
    dismiss.textContent='✕';
    dismiss.setAttribute('aria-label','关闭提示');
    dismiss.setAttribute('title','关闭提示');
    // The box is `pointer-events:none`, so this has to name itself back in.
    dismiss.style.cssText='pointer-events:auto;flex:none;margin:-2px -4px 0 0;'
      +'padding:0 2px;border:0;background:none;color:inherit;font:inherit;'
      +'line-height:1;cursor:pointer;opacity:.75;';
    dismiss.addEventListener('click',function(event){
      event.preventDefault();
      event.stopPropagation();
      rememberDismissal(say);
      if(box.parentNode) box.parentNode.removeChild(box);
    });
    box.appendChild(dismiss);
    (document.body||document.documentElement).appendChild(box);
  }

  // The Chat/Work surface switcher. It is deliberately **not** in `scopes`: a
  // scope closes a region, and closing this one whole is what made 聊天
  // unusable. The bug is the container's own hit area — measured, a pointer-down
  // anywhere in `[757, 8, 216, 36]` (twice the radio's width) starts the app's
  // drag gesture and switches to 工作, even when the pointer landed on 聊天.
  //
  // So: the stylesheet gives the container `pointer-events: none` and the child
  // controls `auto`, and this stops the container's pointer-down before the app
  // captures it. Ordinary clicks and keyboard activation still reach the radios,
  // so **both** surfaces are reachable — which is the requirement.
  var SWITCHES=plan.switches||[], SWITCH_CONTROLS=__SWITCH_ITEMS__;
  function switchHost(node){
    if(!node||!node.closest) return null;
    for(var i=0;i<SWITCHES.length;i++){
      try{ var host=node.closest(SWITCHES[i]); if(host) return host; }catch(error){}
    }
    return null;
  }
  function guardSurfaceSwitch(event){
    if(!(event.target instanceof Element)) return;
    var host=switchHost(event.target);
    if(!host) return;
    // Stop the drag gesture. A click is a separate event and still fires.
    if(event.type==='pointerdown'||event.type==='mousedown'){
      event.preventDefault();
      event.stopImmediatePropagation();
      return;
    }
    // A click on the container's own padding/gap is not a surface choice.
    if(event.type==='click'){
      var control=event.target.closest(SWITCH_CONTROLS);
      if(!control||!host.contains(control)){
        event.preventDefault();
        event.stopImmediatePropagation();
      }
    }
  }
  var SWITCH_EVENTS=['pointerdown','mousedown','click'];
  for(var sw=0;sw<SWITCH_EVENTS.length;sw++)
    window.addEventListener(SWITCH_EVENTS[sw],guardSurfaceSwitch,true);

  function mark(){ closeWithin(document.body); applyScopes(); allowanceNotice(); freeCopy(); }

  // Give a finished code block its copy button back.
  //
  // Upstream disables it for the whole turn, not for the block. Measured in its
  // own bundle — the code block header is rendered with
  //
  //     isStreaming: r, isTurnStreaming: r
  //
  // where `r` is `isActivelyStreaming`, a property of the *turn*. The copy
  // button takes `disabled: w` from the first of those, so a block whose code
  // finished twenty seconds ago stays disabled until the last sentence of the
  // answer lands. The run button beside it takes `w||T`, which is what shows
  // the two flags were meant to differ.
  //
  // Nothing on our side causes it — the event stream is passed through
  // untouched, measured at 63ms from last chunk to close. So this is a
  // deliberate divergence from upstream, asked for by a passenger: the block is
  // complete and on screen, and the button that would copy it does nothing.
  //
  // **Clearing `disabled` is not enough, and that is the whole reason this
  // function copies the text itself.** The handler closes over the same prop:
  //
  //     h=Zr(e=>{if(e.stopPropagation(),s)return; ...})
  //
  // `s` is React's `disabled` prop, not the DOM attribute, so a button we
  // un-disable in the DOM still runs a handler that returns immediately.
  // Measured: the click is not refused by anything of ours
  // (`defaultPrevented` false), upstream's `onClick` does fire, and **no
  // clipboard call is attempted at all** — the clipboard kept a sentinel value
  // written just before the click. Re-enabling alone produces a button that
  // looks fixed and silently does nothing, which is worse than a disabled one.
  //
  // **Only the code-block copy button**, and only once its own `<pre>` has
  // stopped changing. Everything else upstream disables mid-turn is left alone:
  // `分享` is ours to refuse anyway, and a control we do not understand is a
  // control we do not re-enable.
  var COPY='button[aria-label="复制"],button[aria-label="Copy"]';
  var lastCode={};
  function preFor(button){
    // The block this button belongs to, found through upstream's own `<pre>`
    // rather than a class name — the class names are hashed, the element is not.
    var box=button.closest('[class*="code"],pre,div');
    var pre=box?box.querySelector('pre'):null;
    for(var up=0; !pre&&box&&up<4; up++){ box=box.parentElement; if(box) pre=box.querySelector('pre'); }
    return pre;
  }
  function freeCopy(){
    var buttons=document.querySelectorAll(COPY);
    for(var i=0;i<buttons.length;i++){
      var button=buttons[i];
      var pre=preFor(button);
      if(!pre) continue;
      var code=pre.textContent||'';
      var id=button.getAttribute('data-chatshare-copy');
      if(!id){ id=''+(++freeCopy.n); button.setAttribute('data-chatshare-copy',id); }
      // Still changing: leave it alone. Two observer ticks holding the same text
      // is what "finished" means here — a block still receiving tokens differs
      // on every tick, and half a command on the clipboard is worse than a
      // button that waits.
      if(lastCode[id]!==code){ lastCode[id]=code; continue; }
      if(!button.disabled) continue;
      button.disabled=false;
      // Upstream pairs the disabled state with its own dimming classes. They go
      // too, or the button works and still reads as unavailable.
      button.className=button.className
        .replace(/\bcursor-not-allowed\b/g,'')
        .replace(/\bopacity-50\b/g,'')
        .replace(/\bhover:bg-transparent\b/g,'');
      if(button.getAttribute('data-chatshare-copies')) continue;
      button.setAttribute('data-chatshare-copies','1');
      // Our own copy, because upstream's will not run (see above). Capture
      // phase and `stopImmediatePropagation` so upstream's no-op handler never
      // gets the event — otherwise it would run, return, and leave the user
      // with nothing while we had already written the text.
      button.addEventListener('click',function(event){
        var target=event.currentTarget;
        if(target.disabled) return;
        var block=preFor(target);
        if(!block) return;
        event.preventDefault();
        event.stopImmediatePropagation();
        var text=block.textContent||'';
        try{ navigator.clipboard.writeText(text); }catch(e){}
      },true);
    }
  }
  freeCopy.n=0;

  // Only what was just inserted. No timer, so a control is closed in the same
  // frame it appears — and the rows the stylesheet already covers get their
  // explanation here, which is the one thing a rule cannot add.
  new MutationObserver(function(records){
    for(var i=0;i<records.length;i++){
      var added=records[i].addedNodes;
      for(var j=0;j<added.length;j++) closeWithin(added[j]);
    }
    applyScopes();
    allowanceNotice();
    freeCopy();
  }).observe(document.body,{childList:true,subtree:true});

  mark();
}catch(error){}
})();
"""

# The selector lists are substituted rather than repeated, so there is exactly
# one definition of what an interactive control is — for a region and for the
# surface switcher.
SCRIPT = (_SCRIPT_BODY.replace("__ITEMS__", json.dumps(SCRIPT_ITEMS))
           .replace("__SWITCH_ITEMS__", json.dumps(SCRIPT_SWITCH_ITEMS)))


@lru_cache(maxsize=8)
def _plan(closed: tuple, scopes: tuple = (), spent: tuple = (),
          shown: tuple = (), switches: tuple = ()) -> str:
    """The tables as one payload, escaped for an attribute.

    One payload rather than several attributes: they are read together, they are
    versioned together, and a single JSON object cannot arrive half-updated.
    """
    css = [[selector, item.note] for item in closed for selector in item.css]
    labels = [[label, item.note] for item in closed for label in item.labels]
    within = [[phrase, item.note] for item in closed for phrase in item.within]
    regions = [[scope.css, list(scope.allow), scope.note,
                list(scope.items) or list(SCOPE_ITEMS),
                list(scope.allow_css)] for scope in scopes]
    payload = json.dumps({"css": css, "labels": labels, "within": within,
                          "scopes": regions, "spent": list(spent),
                          # What must stay at full colour. The script needs it
                          # too: a dimming pass that matched on text could
                          # otherwise undo the stylesheet's decision.
                          "shown": [s for item in shown for s in item.css],
                          # The surface switcher containers. The script stops
                          # their pointer-down gesture and their padding clicks;
                          # the children stay live.
                          "switches": [switch.css for switch in switches],
                          "user_content": policy.USER_CONTENT_CSS},
                         ensure_ascii=False)
    return (payload.replace("&", "&amp;").replace('"', "&quot;")
            .replace("<", "&lt;").replace(">", "&gt;"))


@lru_cache(maxsize=8)
def _version(plan: str) -> str:
    """A fingerprint of the script *and* the payload.

    Both, because they travel separately: the payload rides in the page, which is
    always fresh, while the script is a cached asset. Measured: a stale script
    with a fresh payload gave a control that refused the click but still looked
    enabled — the worst of the two possible failures, since it looks like nothing
    is wrong. Versioning the URL makes the pair atomic.
    """
    return hashlib.sha256((SCRIPT + plan).encode()).hexdigest()[:10]


def _stylesheet(closed: tuple, scopes: tuple = (), removed: tuple = (),
                shown: tuple = (), switches: tuple = ()) -> str:
    """The rules that close a control the moment it exists.

    In the document before the first paint, so there is no frame in which a closed
    control looks available — which is what a passenger noticed first.
    """
    rules = []
    for item in removed:
        # Gone, not dimmed. A rule rather than a script pass for the usual reason
        # and one extra: the block fetched from upstream on hover, so it must
        # never exist, not merely be unclickable.
        rules.append(f"{','.join(item.css)}{{display:none !important;}}")
    for item in shown:
        # Inert at full colour: the half of `INERT` that closes a control,
        # without the half that says it is unavailable.
        rules.append(f"{','.join(item.css)}{{pointer-events:none !important;}}")
    for item in closed:
        if not item.css:
            continue
        rules.append(f"{','.join(item.css)}{{{INERT}}}")
    for scope in scopes:
        # The container has to be repeated on every selector: a bare comma list
        # would make everything after the first one unscoped, and an unscoped
        # `button` closes the entire page.
        items = scope.items or SCOPE_ITEMS
        # The exemptions travel in the rule itself, so an allowed link is never
        # grey for a frame — a stylesheet that closes everything and a script
        # that reopens the exceptions is two mechanisms for one decision, and the
        # gap between them is a flicker.
        exempt = "".join(f":not({selector})" for selector in scope.allow_css)
        selectors = [f"{scope.css} {item}{exempt}" for item in items]
        if scope.closes_itself:
            # The container, as well as what is inside it. A region is normally a
            # box around controls, but it can *be* one — measured on the mode
            # switcher, which is a `radiogroup` with `tabindex=0`,
            # `cursor:pointer` and `touch-pan-y`, whose box is twice the width of
            # the radio inside it. Closing only the descendants left the
            # container catching clicks, so clicking 聊天 switched to 工作.
            selectors.append(f"{scope.css}{exempt}")
        rules.append(f"{','.join(selectors)}{{{INERT}}}")
    for switch in switches:
        # The container's own hit area goes; its children keep theirs. Not
        # `INERT`: nothing here is unavailable, the container is simply not a
        # control a pointer should land on. `pointer-events` is inherited, so the
        # children have to be named back explicitly.
        items = switch.items or SWITCH_ITEMS
        rules.append(f"{switch.css}{{pointer-events:none !important;}}")
        rules.append(f"{','.join(f'{switch.css} {item}' for item in items)}"
                     f"{{pointer-events:auto !important;}}")
    return f"<style>{''.join(rules)}</style>" if rules else ""


def tags(closed: tuple, scopes: tuple = (), spent: tuple = (),
         removed: tuple = (), shown: tuple = (), switches: tuple = ()) -> str:
    """Everything the page needs, for the head: rules first, then the script.

    `spent` is what this *seat* has run out of, so it differs per request and per
    seat — which the version fingerprint has to see, or a page could be served a
    script that says the previous seat's allowances.
    """
    plan = _plan(closed, scopes, spent, shown, switches)
    sheet = _stylesheet(closed, scopes, removed, shown, switches)
    # The fingerprint covers the stylesheet too, not just the script payload.
    # Both travel in the page, but the script URL is what busts a browser cache,
    # and a rule added without changing that URL is a rule some loads never see.
    return (sheet
            + f'<script src="/{SCRIPT_PATH}?v={_version(plan + sheet)}"'
              f' data-closed="{plan}" defer></script>')


def inject(html: str, snippet: str) -> str:
    """Put it at the end of the head, where nothing has been painted yet."""
    lowered = html.lower()
    at = lowered.find("</head>")
    if at != -1:
        return html[:at] + snippet + html[at:]
    return snippet + html
