"""号池的客户端档案：一个号对外就是一台固定机器。

## 口径（2026-10-17 interview，见 docs/V3-IDENTITY.md）

- 同一号的所有乘客呈现**完全相同**的 UA、TLS 指纹、设备号、屏幕、时区、语言；
  乘客只贡献 prompt。
- **时区锚点 = 出口 IP 的地理位置**；**界面语言固定 zh-CN**。
- 档案生成后**不漂移**：一个槽位、一个固定 IP、一个固定账号。出口变了只在
  健康页标红（`egress_drift`），由人处理，不自动改档案。
- 非 VM 号（Free、未迁移 Plus）从下面这份预先审过的模板里**按账号 id
  确定性分配**——同一个号永远同一条，号与号之间不同。
- 槽位号用 webchat 导出的真实值（UA/设备号/屏幕），时区仍取出口配置。

## 为什么模板要「自洽」

UA 的 Chrome 大版本和 curl_cffi 的 impersonate 目标必须一一对应：TLS 指纹报
Chrome 145 而 UA 说 Chrome 150，是真实浏览器不会产生的组合。屏幕和平台也
跟着同一条模板走，不从别处拼。
"""
from __future__ import annotations

import hashlib
import json
import re
import uuid
from dataclasses import asdict, dataclass, fields
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

# 界面语言。用户定的是「界面中文，时区跟 IP」。
LOCALE = "zh-CN"
APP_NAME = "chatgpt.com"

# 非 VM 号的档案池。每条都必须自洽：
#   UA 里的 Chrome 大版本 == fingerprint 的版本 == curl_cffi 支持的 impersonate。
# 平台、屏幕、视口、像素比、CPU 核数都是常见桌面组合。
_TEMPLATES: tuple[dict, ...] = (
    {
        "user_agent": ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
                       "AppleWebKit/537.36 (KHTML, like Gecko) "
                       "Chrome/145.0.0.0 Safari/537.36"),
        "fingerprint": "chrome145",
        "platform": "macOS",
        "screen_width": 1920, "screen_height": 1080,
        "viewport_width": 1470, "viewport_height": 956,
        "pixel_ratio": 1.0,
        "hardware_concurrency": 8,
    },
    {
        "user_agent": ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                       "AppleWebKit/537.36 (KHTML, like Gecko) "
                       "Chrome/146.0.0.0 Safari/537.36"),
        "fingerprint": "chrome146",
        "platform": "Windows",
        "screen_width": 1920, "screen_height": 1080,
        "viewport_width": 1536, "viewport_height": 864,
        "pixel_ratio": 1.0,
        "hardware_concurrency": 12,
    },
    {
        "user_agent": ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
                       "AppleWebKit/537.36 (KHTML, like Gecko) "
                       "Chrome/150.0.0.0 Safari/537.36"),
        "fingerprint": "chrome150",
        "platform": "macOS",
        "screen_width": 2560, "screen_height": 1440,
        "viewport_width": 1470, "viewport_height": 956,
        "pixel_ratio": 1.0,
        "hardware_concurrency": 8,
    },
    {
        "user_agent": ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                       "AppleWebKit/537.36 (KHTML, like Gecko) "
                       "Chrome/142.0.0.0 Safari/537.36"),
        "fingerprint": "chrome142",
        "platform": "Windows",
        "screen_width": 1366, "screen_height": 768,
        "viewport_width": 1366, "viewport_height": 657,
        "pixel_ratio": 1.0,
        "hardware_concurrency": 4,
    },
)

# 槽位浏览器（Camoufox / Firefox）导出的 UA 映射到 curl_cffi 认识的版本。
_FIREFOX_FLOORS = (147, 144, 135, 133)


@dataclass(frozen=True)
class Profile:
    """一个号呈现给上游的客户端。字段与镜像 `identity.Client` 一一对应。"""

    user_agent: str
    fingerprint: str
    platform: str
    locale: str
    timezone: str
    screen_width: int
    screen_height: int
    viewport_width: int
    viewport_height: int
    pixel_ratio: float
    hardware_concurrency: int
    device_id: str
    app_name: str = APP_NAME
    dark_mode: bool = False

    def as_json(self) -> str:
        return json.dumps(asdict(self), ensure_ascii=False, sort_keys=True)

    def validate(self) -> None:
        if not self.user_agent or not self.fingerprint:
            raise ValueError("user_agent")
        if not self.device_id:
            raise ValueError("device_id")
        if not self.locale:
            raise ValueError("locale")
        try:
            ZoneInfo(self.timezone)
        except (ZoneInfoNotFoundError, ValueError):
            raise ValueError("timezone") from None
        for field in ("screen_width", "screen_height",
                      "viewport_width", "viewport_height"):
            if int(getattr(self, field)) <= 0:
                raise ValueError(field)
        if float(self.pixel_ratio) <= 0:
            raise ValueError("pixel_ratio")
        if int(self.hardware_concurrency) <= 0:
            raise ValueError("hardware_concurrency")
        # 自洽：Chrome 的 UA 大版本必须和 impersonate 目标一致。
        lowered = self.user_agent
        if self.fingerprint.startswith("chrome"):
            major = self.fingerprint[len("chrome"):].split("_")[0]
            if f"Chrome/{major}." not in lowered:
                raise ValueError("fingerprint")
        if self.fingerprint.startswith("firefox"):
            if "Firefox/" not in lowered and "rv:" not in lowered:
                raise ValueError("fingerprint")


def _pick(account_id: str) -> dict:
    """按账号 id 确定性选模板：同一个号永远同一条。"""
    digest = hashlib.sha256(account_id.encode("utf-8")).digest()
    return _TEMPLATES[int.from_bytes(digest[:4], "big") % len(_TEMPLATES)]


def deterministic_device_id(account_id: str) -> str:
    """没有现成 `oai-did` 的号用这个：稳定、只由账号决定、不是随机数。"""
    return str(uuid.uuid5(uuid.NAMESPACE_URL, f"chatshare:{account_id}"))


def _base(account_id: str, device_id: str, timezone: str,
          template: dict) -> Profile:
    profile = Profile(
        user_agent=template["user_agent"],
        fingerprint=template["fingerprint"],
        platform=template["platform"],
        locale=LOCALE,
        timezone=timezone,
        screen_width=int(template["screen_width"]),
        screen_height=int(template["screen_height"]),
        viewport_width=int(template["viewport_width"]),
        viewport_height=int(template["viewport_height"]),
        pixel_ratio=float(template["pixel_ratio"]),
        hardware_concurrency=int(template["hardware_concurrency"]),
        device_id=device_id or deterministic_device_id(account_id),
    )
    profile.validate()
    return profile


def virtual_profile(account_id: str, timezone: str, *,
                    device_id: str = "") -> Profile:
    """非 VM 号：按账号 id 从模板池里确定性分配。"""
    return _base(account_id, device_id, timezone, _pick(account_id))


def fingerprint_of(user_agent: str) -> str:
    """把浏览器 UA 映射到 curl_cffi 认识的 Firefox 版本。"""
    match = re.search(r"rv:(\d+)", user_agent or "")
    version = int(match.group(1)) if match else 0
    for floor in _FIREFOX_FLOORS:
        if version >= floor:
            return f"firefox{floor}"
    return "firefox"


def slot_profile(account_id: str, timezone: str, export: dict, *,
                 device_id: str = "") -> Profile:
    """槽位号：UA/设备号/屏幕用 VM 里那台浏览器的真实值。

    `export` 是 webchat `/admin/slots/{id}/export` 的返回体。缺的几何值
    （老版本 webchat）用常见桌面值兜底，并在 `platform` 上如实标 Linux——
    但 UA 一定是导出值，不猜。
    """
    user_agent = str(export.get("user_agent") or "")
    if not user_agent:
        raise ValueError("user_agent")
    screen = export.get("screen") if isinstance(export.get("screen"), dict) else {}
    viewport = (export.get("viewport")
                if isinstance(export.get("viewport"), dict) else {})
    profile = Profile(
        user_agent=user_agent,
        fingerprint=fingerprint_of(user_agent),
        platform=str(export.get("platform") or "Linux"),
        locale=LOCALE,
        timezone=timezone,
        screen_width=int(screen.get("width") or 1366),
        screen_height=int(screen.get("height") or 768),
        viewport_width=int(viewport.get("width") or 1366),
        viewport_height=int(viewport.get("height") or 657),
        pixel_ratio=float(export.get("pixel_ratio") or 1.0),
        hardware_concurrency=int(export.get("hardware_concurrency") or 8),
        device_id=device_id or str(export.get("device_id") or "")
        or deterministic_device_id(account_id),
        dark_mode=bool(export.get("dark_mode")),
    )
    profile.validate()
    return profile


_FIELDS = tuple(item.name for item in fields(Profile))


def from_row(row) -> Profile | None:
    raw = str(row["client_profile"] or "") if row is not None else ""
    if not raw:
        return None
    try:
        data = json.loads(raw)
    except ValueError:
        return None
    if not isinstance(data, dict):
        return None
    try:
        profile = Profile(**{key: data[key] for key in _FIELDS})
    except (KeyError, TypeError):
        return None
    try:
        profile.validate()
    except ValueError:
        return None
    return profile
