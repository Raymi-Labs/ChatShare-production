"""注入到官方页面里的脚本（方案 3.8）。

**注入不违反「干净代理」，但每一项都必须能说清理由**，否则就是又一层不受控的
改写——旧系统有 25 处字符串替换加约 700 行启发式，没人说得清哪些还在起作用。

所以这份清单是封闭的：六项，每项开头写明它对应 PRD 的哪一条。**加第七项之前
先改方案。**

明确不在清单里的（旧系统有、新系统删掉）：清空本地存储、隐藏按钮、
替换头像菜单、硬编码哈希的预加载。

脚本只有一段、整体可审计，所有可变部分集中在开头的配置对象里。
"""
from __future__ import annotations

import json
from dataclasses import dataclass, field

from chatshare.mirror.allowlist import NEVER_PAGES, PERSONAL_PAGES, SETTINGS_PAGES


@dataclass(frozen=True)
class PagePolicy:
    """下发到页面里的策略配置。服务端是唯一的事实来源，页面只负责执行。"""

    exclusive: bool
    tier: str
    outcome_url: str = "/backend-api/chatshare/turn-outcome"
    quota_url: str = "/backend-api/chatshare/quota"
    # 拼车档要置灰的入口。独享档是空的——那些入口对他本来就是开的。
    locked_entries: tuple[str, ...] = field(default_factory=tuple)
    # 给用户看的说明，按入口给（PRD 第 54 题的要求：不能只是「不给你」）
    locked_reason: str = "这个账号由平台统一管理，这里不开放。需要帮助请联系客服。"


def policy_for(*, exclusive: bool, tier: str) -> PagePolicy:
    if exclusive:
        return PagePolicy(exclusive=True, tier=tier)
    return PagePolicy(
        exclusive=False,
        tier=tier,
        locked_entries=tuple(sorted(PERSONAL_PAGES | SETTINGS_PAGES | NEVER_PAGES)),
        locked_reason="拼车账号不开放这个入口——账号设置由全车人共用，一个人改了会影响其他人。"
                      "需要这些功能可以换乘独享车型。",
    )


# 页面里置灰时用的中文标签。官方前端的可访问名是英文，两边都要认。
_ENTRY_LABELS = {
    "projects": ("Projects", "项目"),
    "settings": ("Settings", "设置"),
    "profile": ("Profile", "个人资料"),
    "personalization": ("Personalization", "个性化"),
    "library": ("Library", "资料库"),
    "images": ("Images", "图像"),
    "gpts": ("GPTs",),
    "g": ("GPTs",),
    "sites": ("Sites", "站点"),
    "plugins": ("Plugins", "插件"),
    "scheduled": ("Scheduled", "已安排"),
    "health": ("Health", "健康"),
    "help": ("Help", "帮助"),
    "pricing": ("Upgrade", "升级", "Pricing", "定价"),
    "upgrade": ("Upgrade", "升级"),
}


def entry_labels() -> dict[str, list[str]]:
    return {k: list(v) for k, v in _ENTRY_LABELS.items()}


_SCRIPT = r"""
(function () {
  "use strict";
  var CFG = __CONFIG__;

  // ---- 1. 发送结局上报（PRD 第 10 题）
  // 用户发不出消息要能从日志看出来。六种结局里「已离开」是专门加的：
  // 正常关页也会让浏览器来不及上报，混进「未知」会把故障告警淹没。
  var turn = null;
  function report(outcome, detail) {
    if (!turn) return;
    var body = JSON.stringify({
      turn_id: turn, outcome: outcome, detail: detail || "", at: Date.now()
    });
    turn = null;
    // 页面正在关闭时 fetch 会被掐断，beacon 不会。
    if (navigator.sendBeacon) {
      navigator.sendBeacon(CFG.outcomeUrl, new Blob([body], { type: "application/json" }));
    } else {
      fetch(CFG.outcomeUrl, { method: "POST", body: body, keepalive: true,
                              headers: { "Content-Type": "application/json" } });
    }
  }
  window.__csBeginTurn = function (turnId) { turn = turnId; };
  window.__csSettleTurn = function (outcome, detail) { report(outcome, detail); };

  document.addEventListener("visibilitychange", function () {
    // 「已离开」不是失败，不计入故障。
    if (document.hidden) report("left", "页面被切走或关闭");
  });
  window.addEventListener("pagehide", function () { report("left", "页面卸载"); });

  // ---- 2. 失败与冷却的用户提示（PRD 第 49、50 题）
  // 3 秒内给步骤提示，15 秒内给原因和重试。不留空白回复。
  var banner = null;
  function showNotice(text, retryable) {
    if (!banner) {
      banner = document.createElement("div");
      banner.setAttribute("role", "status");
      banner.style.cssText =
        "position:fixed;left:50%;transform:translateX(-50%);bottom:24px;z-index:2147483647;" +
        "max-width:min(560px,90vw);padding:12px 16px;border-radius:10px;font-size:14px;" +
        "line-height:1.5;background:#1f2023;color:#ececf1;box-shadow:0 4px 16px rgba(0,0,0,.28)";
      document.body.appendChild(banner);
    }
    banner.textContent = text;
    banner.style.display = "block";
    if (!retryable) return;
    var btn = document.createElement("button");
    btn.textContent = "重试";
    btn.style.cssText = "margin-left:12px;padding:4px 12px;border-radius:6px;cursor:pointer;" +
                        "background:#10a37f;color:#fff;border:0;font-size:13px";
    btn.onclick = function () { banner.style.display = "none"; window.__csRetry && window.__csRetry(); };
    banner.appendChild(btn);
  }
  window.__csNotice = showNotice;
  window.__csSlowHint = function () {
    showNotice("还在等回复，请稍候……", false);
  };

  // ---- 3. 研究额度显示（PRD 第 64 题）
  // 只显示本席位的余量和下次恢复时间，不显示整号的总量——那是全车人共用的池子。
  function renderQuota(data) {
    var host = document.querySelector("[data-cs-quota]");
    if (!host) return;
    host.textContent = "本席位深度研究剩余 " + data.remaining + " 次" +
      (data.resets_at ? "，" + new Date(data.resets_at * 1000).toLocaleString() + " 恢复" : "");
  }
  if (CFG.showQuota) {
    fetch(CFG.quotaUrl, { credentials: "same-origin" })
      .then(function (r) { return r.ok ? r.json() : null; })
      .then(function (d) { if (d) renderQuota(d); })
      .catch(function () { /* 额度显示失败不打扰用户 */ });
  }

  // ---- 4. 界面策略：置灰拼车关闭的入口并给说明（PRD 第 54 题）
  // 按钮保留在原位、置灰、点击给说明——不让它整个消失。
  // 官方前端的可访问名会变，这里的匹配是已知的维护点。
  function labelOf(el) {
    return (el.getAttribute("aria-label") || el.textContent || "").trim();
  }
  function greyOut() {
    var wanted = CFG.lockedEntries || [];
    if (!wanted.length) return;
    var nodes = document.querySelectorAll("a,button,[role=menuitem],[role=link]");
    for (var i = 0; i < nodes.length; i++) {
      var el = nodes[i];
      if (el.dataset && el.dataset.csLocked) continue;
      var label = labelOf(el);
      if (!label) continue;
      for (var key in CFG.lockedLabels) {
        if (wanted.indexOf(key) < 0) continue;
        if (CFG.lockedLabels[key].indexOf(label) < 0) continue;
        el.dataset.csLocked = "1";
        el.style.opacity = "0.45";
        el.style.cursor = "not-allowed";
        el.setAttribute("aria-disabled", "true");
        el.addEventListener("click", function (e) {
          e.preventDefault();
          e.stopPropagation();
          showNotice(CFG.lockedReason, false);
        }, true);
        break;
      }
    }
  }
  var greyTimer = setInterval(greyOut, 1500);
  window.addEventListener("pagehide", function () { clearInterval(greyTimer); });

  // ---- 5. 拦截 Work 切换（PRD：Work 不在销售范围）
  document.addEventListener("click", function (e) {
    var el = e.target && e.target.closest && e.target.closest("a,button,[role=menuitem]");
    if (!el) return;
    var label = labelOf(el).toLowerCase();
    if (label === "work" || label === "chatgpt work" || label === "工作") {
      e.preventDefault();
      e.stopPropagation();
      showNotice("Work 不在本服务的范围内。", false);
    }
  }, true);

  // ---- 6. 样式表加载失败时重试（旧系统已有，成本低收益高）
  // 官方 CDN 偶发失败会让页面变成无样式的一堆文字，用户以为我们坏了。
  var retried = 0;
  window.addEventListener("error", function (e) {
    var el = e.target;
    if (!el || el.tagName !== "LINK" || el.rel !== "stylesheet") return;
    if (retried >= 3 || el.dataset.csRetried) return;
    retried += 1;
    el.dataset.csRetried = "1";
    var href = el.href;
    setTimeout(function () {
      var fresh = el.cloneNode();
      fresh.href = href + (href.indexOf("?") < 0 ? "?" : "&") + "cs_retry=" + retried;
      el.parentNode.insertBefore(fresh, el.nextSibling);
    }, 300 * retried);
  }, true);
})();
"""


def script_tag(policy: PagePolicy) -> str:
    """拼出要插进页面的那一段。

    配置对象先转 JSON 再嵌进脚本。`</` 必须转义——否则内容里出现 `</script>`
    会把标签提前闭合，后面的脚本变成页面正文。
    """
    config = {
        "exclusive": policy.exclusive,
        "tier": policy.tier,
        "outcomeUrl": policy.outcome_url,
        "quotaUrl": policy.quota_url,
        "showQuota": policy.tier in ("plus", "pro"),
        "lockedEntries": list(policy.locked_entries),
        "lockedLabels": entry_labels(),
        "lockedReason": policy.locked_reason,
    }
    payload = json.dumps(config, ensure_ascii=False, separators=(",", ":")).replace("</", "<\\/")
    body = _SCRIPT.replace("__CONFIG__", payload)
    return f"<script data-chatshare-inject>{body}</script>"


def inject(html: str, policy: PagePolicy) -> str:
    """把注入脚本插到 `</body>` 前。没有 `</body>` 就追加到末尾。"""
    tag = script_tag(policy)
    index = html.rfind("</body>")
    if index < 0:
        return html + tag
    return html[:index] + tag + html[index:]
