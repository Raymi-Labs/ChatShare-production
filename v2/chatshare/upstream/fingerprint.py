"""设备画像：一号一份，生成时自洽，之后绝不漂移。

为什么要有它：一个共享账号在上游眼里只能有**一个**设备身份。指纹随请求变化，
等于告诉对方「这台机器的主人换人了」；不同号的指纹互相撞衫（旧系统 15 个号共用
一个 TLS 指纹），等于告诉对方「同一台机器在操作很多账号」。

两条硬约束：
  1. **自洽**：操作系统决定字体表与音频基值；nav_platform 从 sec-ch-ua-platform 反推；
     UA 主版本必须与 impersonate 的 Chrome 主版本一致。不自洽的画像宁可报错，
     也不要发出去——「说自己用 Windows 但字体表是 Linux」是立刻穿帮的破绽。
  2. **不漂移**：ensure() 对已有画像一律原样返回。老号只缺字段（旧系统有 16 个号
     只有 UA），补写等于给它换一套设备身份，比缺字段更危险。缺字段由导入检查提示，
     不在这里补。

取值池是**整机**（屏幕、核数、内存、显卡、系统成套搭配），不是各字段独立随机——
真实设备有搭配规律：4K 屏配好显卡、8 核配 16G 内存。独立随机会生成「4 核 + 4K 屏」
这种商店里不存在的组合。

只有本文件生成画像；只有 upstream/client.py 把它送上网。别的模块只读。
"""
from __future__ import annotations

import hashlib
import json
import random
import sqlite3
import uuid

from chatshare.errors import NotFound

# ---------------------------------------------------------------------------
# Chrome 版本：只从 curl_cffi 真实存在的连接指纹里挑
# ---------------------------------------------------------------------------
# (主版本 -> 该主版本的真实 build 号)。主版本必须同时满足两件事：curl_cffi 有对应的
# impersonate 目标（chrome131/136/142/145/146/150），且 UA 里能写同一个主版本。
# build 号只是让 sec-ch-ua-full-version 看起来像真的；载荷在于主版本对齐，
# 不要为了「更新」而编一个 curl_cffi 没有的目标——那会把连接层和请求头层拆开。
_CHROME_BUILDS: dict[int, tuple[str, ...]] = {
    131: ("131.0.6778.86", "131.0.6778.140"),
    136: ("136.0.7103.93", "136.0.7103.114"),
    142: ("142.0.7444.60", "142.0.7444.135"),
    145: ("145.0.7632.76", "145.0.7632.110"),
    146: ("146.0.7680.121", "146.0.7680.165"),
    150: ("150.0.7891.40", "150.0.7891.98"),
}

# 最近版本占多数：真实用户的 Chrome 会自动升级，长尾不会拖太久。
_CHROME_WEIGHTS: tuple[tuple[int, int], ...] = ((150, 3), (146, 3), (145, 3), (142, 2), (136, 2), (131, 1))

# ---------------------------------------------------------------------------
# 操作系统：决定字体表、音频基值、nav_platform、任务栏高度、显卡厂商
# ---------------------------------------------------------------------------
_NAV_PLATFORM = {"windows": "Win32", "macos": "MacIntel"}
_TASKBAR_HEIGHT = {"windows": 40, "macos": 25}
_PLATFORM_HEADER = {"windows": '"Windows"', "macos": '"macOS"'}
_PLATFORM_VERSION = {"windows": ("10.0.0",), "macos": ("13.6.0", "14.5.0", "15.1.0")}
# macOS 上 Chrome 的 UA 被 Apple 冻结在 10_15_7（macOS 11 以后也这么报），
# 而 sec-ch-ua-platform-version 报真实版本——两者不一致是真实的。
_UA_OS = {"windows": "Windows NT 10.0; Win64; x64", "macos": "Macintosh; Intel Mac OS X 10_15_7"}
_ALLOWED_PIXEL_RATIO = {"windows": (1.0, 1.25, 1.5, 2.0), "macos": (1.0, 2.0)}
# AudioContext 输出基线：不同系统的硬件/浮点路径给出略微不同的值
_AUDIO_BASE = {"windows": 35.748905, "macos": 35.749561}

# 字体表：各系统**默认安装**字体的子集。跨系统混淆（Windows 报 DejaVu）立刻穿帮。
_FONTS_BY_OS: dict[str, tuple[str, ...]] = {
    "windows": (
        "Arial", "Arial Black", "Arial Narrow", "Cambria", "Cambria Math", "Candara",
        "Comic Sans MS", "Consolas", "Constantia", "Corbel", "Courier New", "Ebrima",
        "Franklin Gothic Medium", "Gabriola", "Gadugi", "Georgia", "Impact",
        "Lucida Console", "Lucida Sans Unicode", "Malgun Gothic", "Marlett",
        "Microsoft Sans Serif", "Microsoft YaHei", "MingLiU-ExtB", "Mongolian Baiti",
        "MS Gothic", "Palatino Linotype", "Segoe Print", "Segoe Script", "Segoe UI",
        "SimSun", "Sylfaen", "Symbol", "Tahoma", "Times New Roman", "Trebuchet MS",
        "Verdana", "Webdings", "Wingdings",
    ),
    "macos": (
        "Apple SD Gothic Neo", "AppleMyungjo", "Arial", "Arial Black", "Arial Hebrew",
        "Avenir", "Avenir Next", "Charter", "Comic Sans MS", "Courier", "Courier New",
        "Geneva", "Georgia", "Helvetica", "Helvetica Neue", "Hiragino Sans",
        "Lucida Grande", "Menlo", "Monaco", "Optima", "PT Sans", "Palatino",
        "SF Mono", "SF Pro", "STIX", "Symbol", "Tahoma", "Times", "Times New Roman",
        "Trebuchet MS", "Verdana", "Zapfino",
    ),
}

# navigator.languages。真实分布以英语为主；出口是美国住宅 IP，语言与出口不矛盾。
_LANGUAGES: tuple[tuple[str, ...], ...] = (
    ("en-US", "en"), ("en-US", "en"), ("en-US", "en"),
    ("en-US", "en", "zh-CN"), ("en-GB", "en"),
)

# ---------------------------------------------------------------------------
# 整机池：一台真实机器的搭配，不是字段的独立随机
# ---------------------------------------------------------------------------
# device_memory 取 4 或 8：**navigator.deviceMemory 上限就是 8**，16G 机器在浏览器里
# 也报 8（API 只给分档近似值），所以「8 核配 16G」在画像里表现为「8 核配 8」。
# devicePixelRatio 与屏挂钩：macOS 视网膜屏 2.0，Windows 4K 屏常见 150% 缩放即 1.5。
# arch 与显卡同源：Apple 芯片报 arm，Intel 集显与全部 Windows 报 x86——真实机器上
# 这两件事不可能各说各话。
_DEVICES: tuple[dict, ...] = (
    {"os": "windows", "arch": "x86", "width": 1920, "height": 1080, "cores": 4, "memory": 4, "ratio": 1.0,
     "gpu": ("Google Inc. (Intel)", "ANGLE (Intel, Intel(R) UHD Graphics 630 Direct3D11 vs_5_0 ps_5_0, D3D11)")},
    {"os": "windows", "arch": "x86", "width": 1920, "height": 1080, "cores": 8, "memory": 8, "ratio": 1.0,
     "gpu": ("Google Inc. (NVIDIA)", "ANGLE (NVIDIA, NVIDIA GeForce GTX 1650 Direct3D11 vs_5_0 ps_5_0, D3D11)")},
    {"os": "windows", "arch": "x86", "width": 2560, "height": 1440, "cores": 8, "memory": 8, "ratio": 1.0,
     "gpu": ("Google Inc. (NVIDIA)", "ANGLE (NVIDIA, NVIDIA GeForce RTX 3060 Direct3D11 vs_5_0 ps_5_0, D3D11)")},
    {"os": "windows", "arch": "x86", "width": 2560, "height": 1440, "cores": 12, "memory": 8, "ratio": 1.0,
     "gpu": ("Google Inc. (AMD)", "ANGLE (AMD, AMD Radeon RX 6700 XT Direct3D11 vs_5_0 ps_5_0, D3D11)")},
    # 4K 屏配独显，系统缩放 150%
    {"os": "windows", "arch": "x86", "width": 3840, "height": 2160, "cores": 16, "memory": 8, "ratio": 1.5,
     "gpu": ("Google Inc. (NVIDIA)", "ANGLE (NVIDIA, NVIDIA GeForce RTX 4060 Direct3D11 vs_5_0 ps_5_0, D3D11)")},
    {"os": "windows", "arch": "x86", "width": 3440, "height": 1440, "cores": 12, "memory": 8, "ratio": 1.0,
     "gpu": ("Google Inc. (NVIDIA)", "ANGLE (NVIDIA, NVIDIA GeForce RTX 3060 Direct3D11 vs_5_0 ps_5_0, D3D11)")},
    {"os": "windows", "arch": "x86", "width": 1920, "height": 1080, "cores": 2, "memory": 4, "ratio": 1.0,
     "gpu": ("Google Inc. (Intel)", "ANGLE (Intel, Intel(R) HD Graphics 4000 Direct3D11 vs_5_0 ps_5_0, D3D11)")},
    {"os": "windows", "arch": "x86", "width": 5120, "height": 1440, "cores": 16, "memory": 8, "ratio": 1.0,
     "gpu": ("Google Inc. (NVIDIA)", "ANGLE (NVIDIA, NVIDIA GeForce RTX 4060 Direct3D11 vs_5_0 ps_5_0, D3D11)")},
    {"os": "macos", "arch": "arm", "width": 2560, "height": 1600, "cores": 8, "memory": 8, "ratio": 2.0,
     "gpu": ("Apple Inc.", "Apple M1")},
    {"os": "macos", "arch": "arm", "width": 2880, "height": 1800, "cores": 8, "memory": 8, "ratio": 2.0,
     "gpu": ("Apple Inc.", "Apple M1 Pro")},
    {"os": "macos", "arch": "arm", "width": 3456, "height": 2234, "cores": 12, "memory": 8, "ratio": 2.0,
     "gpu": ("Apple Inc.", "Apple M3")},
    {"os": "macos", "arch": "x86", "width": 1920, "height": 1080, "cores": 4, "memory": 4, "ratio": 1.0,
     "gpu": ("Intel Inc.", "Intel Iris OpenGL Engine")},
    {"os": "macos", "arch": "x86", "width": 2560, "height": 1440, "cores": 4, "memory": 4, "ratio": 1.0,
     "gpu": ("Intel Inc.", "Intel Iris OpenGL Engine")},
)

# 只有这些字段可以变成 HTTP 头。**白名单**，不是黑名单：黑名单会腐烂——每新增一个
# 画像字段都得靠每个调用点记得排除它，漏排的代价是往上流发一个格式合法但语义错误的头
# （旧系统就因此拿到过 502）。画像字段（screen/canvas/audio/webgl…）永远出不了网。
_HEADER_FIELDS: tuple[str, ...] = (
    "user-agent",
    "oai-device-id",
    "oai-session-id",
    "sec-ch-ua",
    "sec-ch-ua-mobile",
    "sec-ch-ua-platform",
    "sec-ch-ua-platform-version",
    "sec-ch-ua-arch",
    "sec-ch-ua-bitness",
    "sec-ch-ua-full-version",
    "sec-ch-ua-full-version-list",
    "sec-ch-ua-form-factors",
    "sec-ch-ua-model",
)

_REQUIRED_FIELDS: tuple[str, ...] = (
    "user-agent", "impersonate", "os", "nav_platform",
    "sec-ch-ua", "sec-ch-ua-mobile", "sec-ch-ua-platform", "sec-ch-ua-platform-version",
    "sec-ch-ua-arch", "sec-ch-ua-bitness", "sec-ch-ua-full-version",
    "sec-ch-ua-full-version-list", "sec-ch-ua-form-factors",
    "oai-device-id", "oai-session-id",
    "screen", "viewport", "pixel_ratio", "hardware_concurrency", "device_memory",
    "languages", "fonts", "font_list_hash", "canvas_hash", "audio", "webgl",
)


class Inconsistent(ValueError):
    """画像自相矛盾。宁可当场报错，也不要把它发出去。"""


# ---------------------------------------------------------------------------
# 生成
# ---------------------------------------------------------------------------

def _pick_os_family(sec_ch_ua_platform: str) -> str:
    """从 sec-ch-ua-platform 反推操作系统族；不认的值直接报错，不猜。"""
    key = str(sec_ch_ua_platform).strip().strip('"').lower()
    for family, header in _PLATFORM_HEADER.items():
        if key == header.strip('"').lower():
            return family
    raise Inconsistent(f"未知的 sec-ch-ua-platform: {sec_ch_ua_platform!r}")


def _pick_chrome_major(rng: random.Random) -> int:
    majors = [major for major, _ in _CHROME_WEIGHTS]
    weights = [weight for _, weight in _CHROME_WEIGHTS]
    return rng.choices(majors, weights=weights, k=1)[0]


def _build_viewport(rng: random.Random, device: dict) -> dict:
    """可视区从屏幕推导。真实窗口要么最大化（占满屏宽，高度减掉系统栏与浏览器工具栏），
    要么留边；page_height 必然小于 screen_height，page_width 不会超过 screen_width。"""
    width, height, family = device["width"], device["height"], device["os"]
    chrome_bars = rng.choice((88, 96, 104, 112, 120))  # 标签栏 + 地址栏 + 书签栏
    maximized = rng.random() < 0.8
    if maximized:
        page_width = width
    else:
        page_width = width - rng.choice((16, 32, 48, 160))
    page_height = height - _TASKBAR_HEIGHT[family] - chrome_bars
    return {
        "page_width": page_width,
        "page_height": page_height,
        "screen_width": width,
        "screen_height": height,
    }


def _build_fonts(rng: random.Random, family: str) -> tuple[list[str], str]:
    """字体表：该系统的默认字体里，取 80%–100% 的子集（个别字体是否安装因人而异），
    哈希是真实 sentinel 会采集的那种指纹值。"""
    fonts = _FONTS_BY_OS[family]
    keep = rng.randint(int(len(fonts) * 0.8), len(fonts))
    subset = sorted(rng.sample(list(fonts), keep))
    return subset, hashlib.sha256("|".join(subset).encode()).hexdigest()[:32]


def generate(account_id: str) -> dict:
    """给一个账号生成完整画像。同一 account_id 必然得到同一份（可复现，便于取证）。

    这是**唯一**的画像生成入口。生成后立刻自检：不自洽宁可报错。
    """
    if not account_id:
        raise ValueError("生成画像需要 account_id")
    rng = random.Random("chatshare-fingerprint|" + account_id)
    device = dict(rng.choice(_DEVICES))
    family = device["os"]
    major = _pick_chrome_major(rng)
    full_version = rng.choice(_CHROME_BUILDS[major])
    screen_width, screen_height = device["width"], device["height"]
    fonts, font_list_hash = _build_fonts(rng, family)
    ratio = device["ratio"]

    user_agent = (
        f"Mozilla/5.0 ({_UA_OS[family]}) AppleWebKit/537.36 (KHTML, like Gecko) "
        f"Chrome/{major}.0.0.0 Safari/537.36"
    )
    brands = (f'"Not)A;Brand";v="99", "Google Chrome";v="{major}", '
              f'"Chromium";v="{major}"')
    brands_full = (f'"Google Chrome";v="{full_version}", "Chromium";v="{full_version}", '
                   f'"Not)A;Brand";v="99.0.0.0"')

    fp = {
        "user-agent": user_agent,
        # 连接层指纹：与 UA 主版本严格对齐（chrome145 配 Chrome/145），
        # 偏离过远会被识别成自动化客户端。
        "impersonate": f"chrome{major}",
        "os": family,
        # 从 sec-ch-ua-platform 反推，保证头与 JS 侧读到的值一致
        "nav_platform": _NAV_PLATFORM[family],
        "sec-ch-ua": brands,
        "sec-ch-ua-mobile": "?0",
        "sec-ch-ua-platform": _PLATFORM_HEADER[family],
        "sec-ch-ua-platform-version": f'"{rng.choice(_PLATFORM_VERSION[family])}"',
        "sec-ch-ua-arch": f'"{device["arch"]}"',
        "sec-ch-ua-bitness": '"64"',
        "sec-ch-ua-full-version": f'"{full_version}"',
        "sec-ch-ua-full-version-list": brands_full,
        "sec-ch-ua-form-factors": '"Desktop"',
        "oai-device-id": str(uuid.uuid5(uuid.NAMESPACE_URL, "chatshare-device|" + account_id)),
        "oai-session-id": str(uuid.uuid5(uuid.NAMESPACE_URL, "chatshare-session|" + account_id)),
        "screen": {
            "width": screen_width,
            "height": screen_height,
            "avail_width": screen_width,
            "avail_height": screen_height - _TASKBAR_HEIGHT[family],
            "color_depth": 24,
            "pixel_depth": 24,
        },
        "viewport": _build_viewport(rng, device),
        "pixel_ratio": ratio,
        "hardware_concurrency": device["cores"],
        "device_memory": device["memory"],
        "languages": list(rng.choice(_LANGUAGES)),
        "fonts": fonts,
        "font_list_hash": font_list_hash,
        # 画布指纹：由账号本身派生，同号多次请求不变、不同号自然分散
        "canvas_hash": hashlib.sha256(
            f"canvas|{account_id}|{family}|{screen_width}x{screen_height}|{ratio}".encode()
        ).hexdigest()[:32],
        "audio": {
            "sample_rate": 48000 if rng.random() < 0.9 else 44100,
            "base_value": round(_AUDIO_BASE[family] + rng.uniform(-0.0001, 0.0001), 6),
        },
        "webgl": {
            "vendor": device["gpu"][0],
            "renderer": device["gpu"][1],
            "unmasked_vendor": device["gpu"][0],
            "unmasked_renderer": device["gpu"][1],
        },
    }
    assert_consistent(fp)
    return fp


# ---------------------------------------------------------------------------
# 自检
# ---------------------------------------------------------------------------

def _chrome_major_of_ua(user_agent: str) -> int:
    marker = "Chrome/"
    if marker not in user_agent:
        raise Inconsistent(f"UA 里没有 Chrome 版本: {user_agent!r}")
    try:
        return int(user_agent.split(marker)[1].split(".")[0])
    except (IndexError, ValueError) as exc:
        raise Inconsistent(f"UA 版本不可解析: {user_agent!r}") from exc


def assert_consistent(fp: dict) -> None:
    """画像自洽性检查。生成后必过；测试与导入检查也用它。

    只检查「字段之间」的互相推导关系——单个字段取值本身合不合理由池子负责。
    """
    missing = [name for name in _REQUIRED_FIELDS if name not in fp]
    if missing:
        raise Inconsistent(f"画像缺字段: {', '.join(missing)}")

    # 1) 操作系统三处必须一致：sec-ch-ua-platform → os → nav_platform
    family = _pick_os_family(fp["sec-ch-ua-platform"])
    if fp["os"] != family:
        raise Inconsistent(f"os={fp['os']!r} 与 sec-ch-ua-platform={fp['sec-ch-ua-platform']!r} 不符")
    if fp["nav_platform"] != _NAV_PLATFORM[family]:
        raise Inconsistent(
            f"nav_platform={fp['nav_platform']!r} 与平台 {family} 应对应 "
            f"{_NAV_PLATFORM[family]!r}"
        )

    # 2) UA 与系统、与 impersonate 的版本必须对齐
    user_agent = fp["user-agent"]
    if family == "windows" and "Windows NT" not in user_agent:
        raise Inconsistent(f"系统是 windows，UA 却是: {user_agent!r}")
    if family == "macos" and "Macintosh" not in user_agent:
        raise Inconsistent(f"系统是 macos，UA 却是: {user_agent!r}")
    ua_major = _chrome_major_of_ua(user_agent)
    impersonate = str(fp["impersonate"])
    if not impersonate.startswith("chrome"):
        raise Inconsistent(f"impersonate 必须是 chrome 目标: {impersonate!r}")
    if impersonate != f"chrome{ua_major}":
        raise Inconsistent(
            f"impersonate={impersonate!r} 与 UA 主版本 {ua_major} 不一致——"
            "连接层与请求头层会对不上"
        )
    if ua_major not in _CHROME_BUILDS:
        raise Inconsistent(f"UA 主版本 {ua_major} 不在受支持的 Chrome 版本池里")
    if f'"{ua_major}"' not in fp["sec-ch-ua"]:
        raise Inconsistent(f"sec-ch-ua={fp['sec-ch-ua']!r} 里没有 UA 主版本 {ua_major}")

    # 3) 环境字段必须与系统一致：字库、音频基值、显卡厂商、像素比
    base_fonts = set(_FONTS_BY_OS[family])
    stray = [name for name in fp["fonts"] if name not in base_fonts]
    if stray:
        raise Inconsistent(f"{family} 的字体表里出现了别的系统的字体: {stray}")
    if not fp["fonts"]:
        raise Inconsistent("字体表为空")
    if hashlib.sha256("|".join(fp["fonts"]).encode()).hexdigest()[:32] != fp["font_list_hash"]:
        raise Inconsistent("font_list_hash 与 fonts 不一致")
    audio_base = fp["audio"]["base_value"]
    expected_base = _AUDIO_BASE[family]
    if abs(float(audio_base) - expected_base) > 0.001:
        raise Inconsistent(
            f"音频基值 {audio_base} 与 {family} 的基值 {expected_base} 相差过大"
        )
    if fp["audio"]["sample_rate"] not in (44100, 48000):
        raise Inconsistent(f"音频采样率不真实: {fp['audio']['sample_rate']}")
    vendor = str(fp["webgl"]["vendor"])
    if family == "windows" and not vendor.startswith("Google Inc."):
        raise Inconsistent(f"Windows 的 WebGL vendor 应是 ANGLE（Google Inc.），实为 {vendor!r}")
    if family == "macos" and not vendor.startswith(("Apple", "Intel")):
        raise Inconsistent(f"macOS 的 WebGL vendor 应来自 Apple/Intel，实为 {vendor!r}")
    arch = str(fp["sec-ch-ua-arch"]).strip('"')
    if arch not in ("arm", "x86"):
        raise Inconsistent(f"sec-ch-ua-arch 只能是 arm 或 x86，实为 {arch!r}")
    if (arch == "arm") != vendor.startswith("Apple"):
        # Apple 芯片配 Intel 集显（或反过来）的机器不存在
        raise Inconsistent(f"arch={arch!r} 与显卡 {vendor!r} 对不上")
    if fp["pixel_ratio"] not in _ALLOWED_PIXEL_RATIO[family]:
        raise Inconsistent(
            f"{family} 不会有 pixel_ratio={fp['pixel_ratio']}；"
            f"允许 {_ALLOWED_PIXEL_RATIO[family]}"
        )

    # 4) 屏幕与可视区必须能画出来
    screen, viewport = fp["screen"], fp["viewport"]
    if not (0 < viewport["page_width"] <= screen["width"]):
        raise Inconsistent(f"可视区宽度 {viewport['page_width']} 超出屏幕 {screen['width']}")
    if not (0 < viewport["page_height"] < screen["height"]):
        raise Inconsistent(f"可视区高度 {viewport['page_height']} 不小于屏幕 {screen['height']}")
    if screen["avail_height"] > screen["height"] or screen["avail_width"] > screen["width"]:
        raise Inconsistent("可用屏幕区域比屏幕本身还大")
    if screen["pixel_depth"] != screen["color_depth"]:
        raise Inconsistent("color_depth 与 pixel_depth 不一致")
    if (viewport["screen_width"], viewport["screen_height"]) != (screen["width"], screen["height"]):
        raise Inconsistent("viewport 与 screen 报告的屏幕尺寸不一致")

    # 5) 硬件档位与标识
    if fp["hardware_concurrency"] not in (2, 4, 6, 8, 12, 16):
        raise Inconsistent(f"核数不真实: {fp['hardware_concurrency']}")
    if fp["device_memory"] not in (4, 8):
        raise Inconsistent(
            f"device_memory={fp['device_memory']}：navigator.deviceMemory 只报 4 或 8"
        )
    if not fp["languages"] or not all(isinstance(item, str) for item in fp["languages"]):
        raise Inconsistent("语言表不合法")
    device_id, session_id = str(fp["oai-device-id"]), str(fp["oai-session-id"])
    if not device_id or not session_id:
        raise Inconsistent("设备标识为空")
    if device_id == session_id:
        raise Inconsistent("oai-device-id 与 oai-session-id 不能是同一个值")
    for name in ("canvas_hash", "font_list_hash"):
        value = str(fp[name])
        if len(value) != 32 or any(ch not in "0123456789abcdef" for ch in value):
            raise Inconsistent(f"{name} 不是 32 位十六进制: {value!r}")


# ---------------------------------------------------------------------------
# 存取
# ---------------------------------------------------------------------------

def ensure(conn: sqlite3.Connection, account_id: str) -> dict:
    """确保账号有画像：没有就生成一份完整的并落库，有就**原样返回**。

    已有画像绝不改写、绝不补齐——旧系统有 16 个号只有 UA 和连接指纹，代码里刻意
    不补（补写等于给一个已稳定使用的号换设备，比缺字段更危险）。缺字段由导入检查
    提示给人看，不由这里静默处理。

    conn 由调用方给出并持有事务（用 Db.run_write 包一层）。
    """
    row = conn.execute(
        "SELECT fingerprint FROM accounts WHERE account_id = ?", (account_id,)
    ).fetchone()
    if row is None:
        raise NotFound(f"账号不存在: {account_id}")

    existing = json.loads(row[0] or "{}")
    if existing:
        return existing

    fp = generate(account_id)
    conn.execute(
        "UPDATE accounts SET fingerprint = ? WHERE account_id = ?",
        (json.dumps(fp, ensure_ascii=False, sort_keys=True), account_id),
    )
    return fp


# ---------------------------------------------------------------------------
# 出网边界
# ---------------------------------------------------------------------------

def header_fields(fp: dict) -> dict:
    """取出可作为 HTTP 头出网的字段。

    白名单（见 _HEADER_FIELDS），只放行字符串值：画像字段是 dict/list/int，
    把它们塞进请求头会发出「格式合法但语义错误」的头。类型不对就报错——
    这一层唯一的职责是别把脏东西放出去，不是替调用方猜怎么转换。
    """
    headers: dict[str, str] = {}
    for name in _HEADER_FIELDS:
        if name not in fp:
            continue
        value = fp[name]
        if not isinstance(value, str):
            raise TypeError(f"请求头字段 {name} 必须是字符串，实为 {type(value).__name__}")
        headers[name] = value
    return headers
