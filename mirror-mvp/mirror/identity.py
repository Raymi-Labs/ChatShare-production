"""一个号对外只有一台固定机器；乘客只贡献 prompt。

## 为什么（实测）

镜像原来把乘客浏览器的请求原样转发给上游，只换 Host/Cookie/Authorization。
于是同一条请求里同时有两个客户端：账号 jar 里的 `oai-did`（会话是在哪台机器
上创建的）和乘客浏览器发来的 `oai-device-id`；UA/TLS 一套是账号的、页面尺寸
和时区是乘客的。实测（2026-10-17）：同一会话的第二条消息被上游回
`403 Unusual activity has been detected from your device`，绕过我们自己的
边缘、直连镜像重放也一样——问题不在入站。

## 口径（docs/V3-IDENTITY.md，interview 定稿）

- 一个号 = 一台固定机器：UA / TLS 指纹 / 设备号 / 屏幕 / 时区 / 语言不随乘客变；
- 时区锚点 = 出口 IP 的地理；界面语言 zh-CN；
- 业务站为每个号生成并固化 `client` 档案；镜像**只在凭据包带 `client` 时**
  归一化。Pool 对真实上游拒绝缺失或不完整档案，部署前需完成档案回填。
- 头、发送体、页面垫片三层一起改；垫片只做声明式信号。

## 不碰的东西

`openai-sentinel-*`、`x-conduit-token` 是握手的凭据，必须原样通过；
`Accept-Encoding` 也不能改——项目里量过，把它覆盖成 `identity` 会把 200
变成 403（见 `rewrite.REQUEST_DROP` 上面的注释）。
"""
from __future__ import annotations

import hashlib
import html
import json
import re
from dataclasses import dataclass, replace
from datetime import datetime
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

# 乘客浏览器的身份头。带 `client` 的号一律不发。
PASSENGER_IDENTITY_HEADERS = frozenset({
    "oai-device-id", "oai-session-id", "oai-language",
    "oai-telemetry", "oai-echo-logs",
})

# 发送体 `client_contextual_info` 里属于「这个客户端」的字段。
CONTEXT_FIELDS = ("screen_width", "screen_height", "page_width", "page_height",
                  "pixel_ratio", "is_dark_mode", "app_name")

SHIM_PATH = "__chatshare/identity.js"

# 垫片脚本。**同步、在 head 最前面执行**：它要在页面自己的脚本读到
# navigator/screen 之前就生效，所以不能 defer。CSP 不允许内联脚本，
# 所以脚本自己是外链，值通过 `data-cs-identity` 传进来。
SHIM_SCRIPT = r"""
(() => {
  try {
    const el = document.currentScript;
    const d = JSON.parse((el && el.dataset && el.dataset.csIdentity) || '{}');
    const set = (obj, prop, value) => {
      try { Object.defineProperty(obj, prop, { configurable: true, get: () => value }); }
      catch (e) {}
    };
    const px = (n) => Math.max(1, Math.round(Number(n) || 0));
    if (d.ua) {
      set(navigator, 'userAgent', d.ua);
      set(navigator, 'appVersion', String(d.ua).replace(/^Mozilla\//, ''));
    }
    if (d.platform) set(navigator, 'platform', d.platform);
    if (d.language) {
      set(navigator, 'language', d.language);
      set(navigator, 'languages', [d.language]);
    }
    if (d.hardware) set(navigator, 'hardwareConcurrency', Number(d.hardware));
    if (d.chrome) {
      set(navigator, 'vendor', 'Google Inc.');
      const brands = d.brands || [];
      const data = {
        brands: brands, mobile: false,
        platform: d.ua_platform || d.platform || '',
        getHighEntropyValues: async () => ({ brands: brands, mobile: false,
          platform: d.ua_platform || d.platform || '',
          platformVersion: '', architecture: 'x86', bitness: '64',
          uaFullVersion: d.full || '', model: '', wow64: false }),
      };
      set(navigator, 'userAgentData', data);
    } else {
      set(navigator, 'vendor', '');
      set(navigator, 'userAgentData', undefined);
    }
    if (d.screen && d.screen.length === 2) {
      const w = px(d.screen[0]), h = px(d.screen[1]);
      set(screen, 'width', w); set(screen, 'height', h);
      set(screen, 'availWidth', w); set(screen, 'availHeight', h);
    }
    if (d.dpr) set(window, 'devicePixelRatio', Number(d.dpr));
    if (d.timezone) {
      const tz = String(d.timezone);
      const Real = Intl.DateTimeFormat;
      // **构造时就固定时区**，而不是只改 resolvedOptions()：后者会让
      // format() 仍然按乘客的真实时区输出，而它报告的是账号时区。
      function Patched(locales, options) {
        const opts = Object.assign({}, options || {});
        if (!opts.timeZone) opts.timeZone = tz;
        return new Real(locales, opts);
      }
      Patched.prototype = Real.prototype;
      Patched.supportedLocalesOf = Real.supportedLocalesOf;
      try {
        Object.defineProperty(Intl, 'DateTimeFormat',
          {value: Patched, configurable: true, writable: true});
      } catch (e) {}
      // 偏移随日期变化（DST、历史日期），不能固定成注入时的那个常数。
      try {
        const parts = new Real('en-US', {timeZone: tz, hour12: false,
          year: 'numeric', month: '2-digit', day: '2-digit',
          hour: '2-digit', minute: '2-digit', second: '2-digit'});
        const offsetAt = (date) => {
          const time = date.getTime();
          if (!Number.isFinite(time)) return NaN;
          const got = {};
          for (const part of parts.formatToParts(date)) got[part.type] = part.value;
          const asUTC = Date.UTC(Number(got.year), Number(got.month) - 1,
            Number(got.day), Number(got.hour) % 24,
            Number(got.minute), Number(got.second));
          // formatToParts has second precision. Including the input's
          // milliseconds made the reported timezone drift on every call.
          return Math.round((time - asUTC) / 60000);
        };
        Date.prototype.getTimezoneOffset = function () { return offsetAt(this); };
      } catch (e) {}
    }
    if (d.device) {
      // 换号之后已有的旧设备号必须被覆盖：HTTP 那边强制用新设备号，
      // 只写「不存在才写」会让 JS 和请求头说两台机器。
      const m = document.cookie.match(/(?:^|;\s*)oai-did=([^;]*)/);
      if (!m || decodeURIComponent(m[1]) !== d.device) {
        document.cookie = 'oai-did=' + encodeURIComponent(d.device) +
          '; path=/; max-age=31536000; SameSite=Lax';
      }
    }
  } catch (e) {}
})();
"""


def nav_platform(value: str) -> str:
    """档案里的平台 → `navigator.platform` 的写法。

    `Linux x86_64` 是 navigator 的写法，`Linux` 是 UA-CH 的写法；两者不能
    互相填。空值保持空（这一项不说）。
    """
    raw = (value or "").strip()
    low = raw.lower()
    if not raw:
        return ""
    if low.startswith("win"):
        return "Win32"
    if low.startswith("mac"):
        return "MacIntel"
    if low.startswith("linux"):
        return raw if " " in raw else "Linux x86_64"
    return raw


def ua_platform(value: str) -> str:
    """档案里的平台 → `Sec-CH-UA-Platform` / userAgentData.platform 的写法。"""
    low = (value or "").strip().lower()
    if low.startswith("win"):
        return "Windows"
    if low.startswith("mac"):
        return "macOS"
    if low.startswith("linux"):
        return "Linux"
    return ""


@dataclass(frozen=True)
class Client:
    """这个号呈现给上游的客户端。空值 = 这一项不说（兼容旧凭据包）。"""

    user_agent: str = ""
    platform: str = ""
    locale: str = ""
    timezone: str = ""
    screen_width: int | None = None
    screen_height: int | None = None
    viewport_width: int | None = None
    viewport_height: int | None = None
    pixel_ratio: float | None = None
    dark_mode: bool | None = None
    app_name: str = ""
    device_id: str = ""
    hardware_concurrency: int | None = None

    @property
    def language(self) -> str:
        return self.locale.split(",")[0].split(";")[0].strip()

    def offset_minutes(self, now: datetime | None = None) -> int | None:
        """JS 的 `getTimezoneOffset`（UTC - 本地，分钟）。"""
        if not self.timezone:
            return None
        try:
            zone = ZoneInfo(self.timezone)
        except (ZoneInfoNotFoundError, ValueError):
            return None
        moment = (now or datetime.now(zone)).astimezone(zone)
        offset = moment.utcoffset()
        return -int(offset.total_seconds() // 60) if offset is not None else None

    def context(self) -> dict:
        wanted = {
            "screen_width": self.screen_width,
            "screen_height": self.screen_height,
            "page_width": self.viewport_width,
            "page_height": self.viewport_height,
            "pixel_ratio": self.pixel_ratio,
            "is_dark_mode": self.dark_mode,
            "app_name": self.app_name,
        }
        return {key: value for key, value in wanted.items() if value is not None}

    @classmethod
    def from_payload(cls, value) -> "Client | None":
        if not isinstance(value, dict):
            return None

        def text(key: str) -> str:
            raw = value.get(key)
            return str(raw).strip() if raw not in (None, "") else ""

        def number(key: str, cast):
            raw = value.get(key)
            if raw in (None, ""):
                return None
            try:
                return cast(raw)
            except (TypeError, ValueError):
                return None

        dark = value.get("dark_mode")
        return cls(
            user_agent=text("user_agent"),
            platform=text("platform"),
            locale=text("locale"),
            timezone=text("timezone"),
            screen_width=number("screen_width", int),
            screen_height=number("screen_height", int),
            viewport_width=number("viewport_width", int),
            viewport_height=number("viewport_height", int),
            pixel_ratio=number("pixel_ratio", float),
            dark_mode=bool(dark) if dark is not None else None,
            app_name=text("app_name"),
            device_id=text("device_id"),
            hardware_concurrency=number("hardware_concurrency", int),
        )


def with_account_agent(client: Client, user_agent: str) -> Client:
    """凭据里的 UA 是账号自己的浏览器；`client` 没带 UA 时用它。"""
    if client.user_agent or not user_agent:
        return client
    return replace(client, user_agent=user_agent)


def _chrome_major(user_agent: str) -> str:
    match = re.search(r"Chrome/(\d+)\.", user_agent or "")
    return match.group(1) if match else ""


def apply_headers(headers: dict, client: Client, account_ua: str,
                  jar_device: str) -> None:
    """把乘客的客户端身份从请求头里剔掉，换成这个号的。

    `jar_device` 是账号 cookie 里的 `oai-did`：档案没给设备号时用它——会话
    就是在这台机器上创建的，上游应该看到同一个设备。
    """
    for name in [key for key in headers
                 if key.lower() in PASSENGER_IDENTITY_HEADERS
                 or key.lower().startswith("sec-ch-")
                 or key.lower() == "user-agent"]:
        del headers[name]
    user_agent = client.user_agent or account_ua
    if user_agent:
        headers["User-Agent"] = user_agent
        major = _chrome_major(user_agent)
        if major:
            # Chrome 每次同源请求都会带 client hints；只换 UA、不换它们，
            # 请求里就同时有「Chrome 145」和「Chrome 155」两个版本。
            brands = f'"Google Chrome";v="{major}", "Chromium";v="{major}", "Not/A)Brand";v="99"'
            headers["sec-ch-ua"] = brands
            headers["sec-ch-ua-mobile"] = "?0"
            if client.platform:
                headers["sec-ch-ua-platform"] = f'"{ua_platform(client.platform)}"'
    language = client.language
    if language:
        headers["oai-language"] = language
    device = client.device_id or jar_device
    if device:
        headers["oai-device-id"] = device


def normalize_send_body(body: bytes, client: Client) -> bytes:
    """把发送体里客户端的值换成账号的固定值。

    只替换「body 里已经有、且 client 给了值」的字段：messages（prompt 在这里）、
    conversation_id、parent_message_id 一个字节都不动，缺的字段也不凭空补。
    解析失败原样返回——一条发不出去的消息比一个被改坏的消息好。
    """
    # 前导空白是合法 JSON，但首字节判断会把它当成「不是 JSON」而整条跳过
    # （实测可绕过归一化）。
    if not body or body.lstrip()[:1] != b"{":
        return body
    try:
        data = json.loads(body)
    except (ValueError, UnicodeError):
        return body
    if not isinstance(data, dict):
        return body

    changed = False
    if client.timezone and "timezone" in data and data["timezone"] != client.timezone:
        data["timezone"] = client.timezone
        changed = True
    offset = client.offset_minutes()
    if (offset is not None and "timezone_offset_min" in data
            and data["timezone_offset_min"] != offset):
        data["timezone_offset_min"] = offset
        changed = True
    context = data.get("client_contextual_info")
    if isinstance(context, dict):
        for key, value in client.context().items():
            if key in context and context[key] != value:
                context[key] = value
                changed = True
    if not changed:
        return body
    return json.dumps(data, ensure_ascii=False,
                      separators=(",", ":")).encode("utf-8")


def shim_payload(client: Client) -> dict:
    """给页面垫片的值。只放声明式信号。"""
    payload = {
        "ua": client.user_agent,
        "platform": nav_platform(client.platform),
        "ua_platform": ua_platform(client.platform),
        "language": client.language,
        "timezone": client.timezone,
        "offset": client.offset_minutes(),
        "screen": [client.screen_width, client.screen_height],
        "dpr": client.pixel_ratio,
        "hardware": client.hardware_concurrency,
        "device": client.device_id,
    }
    major = _chrome_major(client.user_agent)
    payload["chrome"] = bool(major)
    if major:
        payload["full"] = re.search(r"Chrome/([\d.]+)", client.user_agent).group(1)
        payload["brands"] = [{"brand": "Google Chrome", "version": major},
                             {"brand": "Chromium", "version": major},
                             {"brand": "Not/A)Brand", "version": "99"}]
    return payload


def tags(client: Client | None) -> str:
    """页面 head 最前面的那个外链脚本标签。没有 client 就什么都不加。"""
    if client is None:
        return ""
    payload = json.dumps(shim_payload(client), ensure_ascii=False,
                         separators=(",", ":"))
    escaped = html.escape(payload, quote=True)
    version = hashlib.sha256(SHIM_SCRIPT.encode("utf-8")).hexdigest()[:10]
    return (f'<script src="/{SHIM_PATH}?v={version}"'
            f' data-cs-identity="{escaped}"></script>')


def inject(html_text: str, snippet: str) -> str:
    """插在 `<head>` 刚开的地方：垫片必须比页面自己的脚本先跑。"""
    if not snippet:
        return html_text
    lowered = html_text.lower()
    at = lowered.find("<head")
    if at != -1:
        end = lowered.find(">", at)
        if end != -1:
            return html_text[:end + 1] + snippet + html_text[end + 1:]
    return snippet + html_text
