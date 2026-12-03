"""模板环境。

模板目录、过滤器、全局变量集中在这里，路由只管往模板里塞数据。

两条规矩：

1. **过滤器不查库、不取时间。** 时间由路由算好传进来（`now`），同一个页面上
   所有「还剩几天」因此是同一个瞬间算出来的，渲染中间也不会多出数据库往返
   （方案 6.6：服务端处理 ≤ 50 毫秒）。
2. **显示用的中文一律走过滤器**，不要在路由里拼字符串——同一个东西在两处
   拼法不同，页面上就会出现两种说法。
"""
from __future__ import annotations

from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from fastapi.templating import Jinja2Templates

from chatshare import clock

# 模板和站点自己的样式随包分发，不用 data_dir——那是运行期数据目录，
# 换台机器部署时不该把模板一起搬过去。
TEMPLATE_DIR = Path(__file__).with_name("templates")
STATIC_DIR = Path(__file__).with_name("static")

SITE_NAME = "ChatShare"

# 北京时间。站上所有给用户看的日期都用它，和用户手机上的日期一致
# （`commerce.benefits.beijing_day` 也是同一个理由）。
BEIJING = ZoneInfo("Asia/Shanghai")

# 车型的叫法照 PRD 03 的示例：「Plus · 3 人拼车」。独享不写人数——它不是拼车。
VEHICLE_NAMES = {1: "独享", 3: "3 人拼车", 5: "5 人拼车"}
TIER_NAMES = {"plus": "Plus", "pro": "Pro", "free": "Free"}

# 邀请关系走到哪一步（PRD 06）。账户页和福利页都要显示它，所以放在这里一份。
REFERRAL_STATES = {
    "pending": "已注册",
    "activated": "已首次对话",
    "paid": "已付费",
    "rewarded": "已付费，奖励已发",
    "rejected": "不符合发放条件",
}

# 3 天以内改倒计时，超过 3 天给日期（PRD 03「区域一」）。
COUNTDOWN_WINDOW = 3 * clock.DAY


def money(minor: int) -> str:
    """分 → ¥。整元不写小数点：价目表里 18 项都是整元，写 ¥31.00 只是噪音。"""
    yuan, cents = divmod(int(minor), 100)
    return f"¥{yuan}" if cents == 0 else f"¥{yuan}.{cents:02d}"


def vehicle(value: int) -> str:
    return VEHICLE_NAMES.get(int(value), f"{value} 人车")


def tier(value: str) -> str:
    return TIER_NAMES.get(str(value), str(value))


def referral(value: str) -> str:
    return REFERRAL_STATES.get(str(value), str(value))


def _beijing(at: int) -> datetime:
    return datetime.fromtimestamp(int(at), BEIJING)


def day(at: int) -> str:
    return _beijing(at).strftime("%Y-%m-%d")


def moment(at: int) -> str:
    return _beijing(at).strftime("%Y-%m-%d %H:%M")


def _span(seconds: int) -> str:
    days, rest = divmod(int(seconds), clock.DAY)
    hours, rest = divmod(rest, clock.HOUR)
    minutes = rest // clock.MINUTE
    if days:
        return f"{days} 天 {hours} 小时"
    if hours:
        return f"{hours} 小时 {minutes} 分"
    return f"{minutes} 分钟"


def left(ends_at: int, now: int) -> str:
    """离到期还有多久。超过 3 天给日期，3 天以内给倒计时（PRD 03）。"""
    remaining = int(ends_at) - int(now)
    if remaining <= 0:
        return "已到期"
    if remaining > COUNTDOWN_WINDOW:
        stamp = _beijing(ends_at)
        return f"{stamp.month} 月 {stamp.day} 日到期"
    return "还剩 " + _span(remaining)


def days_left(ends_at: int, now: int) -> int:
    """向上取整到天。到期提醒条问「还有几天」时用它。"""
    remaining = int(ends_at) - int(now)
    if remaining <= 0:
        return 0
    return -(-remaining // clock.DAY)


_UA_PATTERNS = (
    ("Edg", "Edge"),
    ("OPR", "Opera"),
    ("Chrome", "Chrome"),
    ("Safari", "Safari"),
    ("Firefox", "Firefox"),
)

_PLATFORM_PATTERNS = (
    ("iPhone", "iPhone"),
    ("iPad", "iPad"),
    ("Android", "Android"),
    ("Mac OS X", "macOS"),
    ("Macintosh", "macOS"),
    ("Windows", "Windows"),
    ("Linux", "Linux"),
)


def agent(user_agent: str) -> str:
    """把 User-Agent 压成一句人话。

    登录设备列表要让用户认出「这是我哪台机器」。整串 UA 一屏放不下，
    而且真正能认出设备的只有浏览器和系统两个词。认不出就说「未知设备」，
    不假装知道。
    """
    raw = str(user_agent or "")
    if not raw.strip():
        return "未知设备"
    browser = next((name for token, name in _UA_PATTERNS if token in raw), "")
    system = next((name for token, name in _PLATFORM_PATTERNS if token in raw), "")
    label = " · ".join(part for part in (browser, system) if part)
    return label or "未知设备"


templates = Jinja2Templates(directory=str(TEMPLATE_DIR))
templates.env.filters.update(
    money=money,
    vehicle=vehicle,
    tier=tier,
    referral=referral,
    day=day,
    moment=moment,
    left=left,
    days_left=days_left,
    agent=agent,
)
templates.env.globals.update(SITE_NAME=SITE_NAME)


def render(request, name: str, *, status_code: int = 200, **context):
    """渲染一个模板。

    页面共用的三样东西在这里补齐，路由不用每次记得传：

    * `now`——同一个页面上的「还剩几天」必须是同一瞬间算出来的，
      否则同一屏里两个数字会互相矛盾；
    * `here`——导航高亮当前页；
    * `benefit_dot`——福利入口上的红点，只在算得出的页面上传。

    **`user` 必须由路由显式传进来，登录页也要写成 `user=None`。** 骨架按它决定
    显示站内导航还是「了解产品」那一套。漏传的后果很隐蔽——不报错，只是登录用户
    看到一个点进去就跳登录页的匿名导航——所以这里直接抛，让它在第一次请求时就露出来。
    """
    if "user" not in context:
        raise TypeError(f"渲染 {name} 时没有传 user（匿名也要写 user=None）")
    context.setdefault("benefit_dot", False)
    context["now"] = clock.now()
    context["here"] = request.url.path
    return templates.TemplateResponse(request, name, context, status_code=status_code)
