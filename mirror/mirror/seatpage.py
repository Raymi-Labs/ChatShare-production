"""The stand-in for the carpool backend that does not exist yet.

Seat isolation needs one thing from the real product: an answer to "which seat is
this". When the carpool backend exists, that answer comes from a login. Until
then it comes from here — a page with a button per seat, which sets the cookie
and sends you into the mirror as that seat.

It carries the allowances too, because the split is only meaningful if it can be
read: the account's `remaining` for each capped feature, what this mirror gives
each seat out of it, and what that seat has spent. A number nobody can see is a
number nobody can check.

It is deliberately as plain as it looks. It is not part of the product and it is
not trying to be: it exists so that the isolation and the split can be *walked* —
enter as 席位一, use the thing up, come back, and see that it is used up.

Served from our own namespace, like the courtesy layer's script, so the wall has
no opinion about it and upstream never hears of it.
"""
from __future__ import annotations

from .seats import COOKIE, OWNER

PATH = "__chatshare"
SEATS_PATH = f"{PATH}/seat"

# The seats the mock offers. The real product will not have a list — a seat will
# be whatever the login says — and this is the only place that assumes one. It is
# also what the allowance is divided by.
SEATS = (
    ("seat-1", "席位一"),
    ("seat-2", "席位二"),
    ("seat-3", "席位三"),
)

# How each capped feature is enforcible, in the passenger's own terms.
_KIND = {
    "refusable": "可拒绝",
    "countable": "只计数",
    "": "仅展示",
}

_STYLE = """
 body{font-family:system-ui,-apple-system,"PingFang SC",sans-serif;margin:0;
      padding:32px 20px;background:#f5f5f4;color:#1c1c1a}
 main{max-width:760px;margin:0 auto}
 h1{font-size:19px;margin:0 0 6px}
 p.lead{margin:0 0 20px;font-size:13px;color:#6b6b66;line-height:1.7}
 .grid{display:grid;grid-template-columns:repeat(auto-fit,minmax(228px,1fr));gap:14px}
 .card{background:#fff;border:1px solid #e3e3e0;border-radius:14px;padding:16px 18px}
 .card.now{border-color:#1c1c1a}
 .card h2{font-size:15px;margin:0 0 2px}
 .card .id{font-size:11px;color:#8b8b86;margin:0 0 12px}
 a.seat{display:block;text-align:center;text-decoration:none;color:#1c1c1a;
      border:1px solid #d8d8d4;border-radius:9px;padding:9px;margin:0 0 14px;font-size:13.5px}
 a.seat:hover{background:#f0f0ee}
 a.seat.now{background:#1c1c1a;color:#fff;border-color:#1c1c1a}
 table{width:100%;border-collapse:collapse;font-size:12.5px}
 td{padding:3px 0;vertical-align:baseline}
 td.f{font-family:ui-monospace,SFMono-Regular,Menlo,monospace;font-size:11.5px;color:#3a3a36}
 td.n{text-align:right;font-variant-numeric:tabular-nums;white-space:nowrap}
 .spent{color:#b4442f}
 .muted{color:#8b8b86}
 .zero{color:#a8a8a3}
 footer{margin-top:20px;font-size:12px;color:#8b8b86;line-height:1.7}
 code{font-size:11.5px;background:#f2f2f0;padding:1px 5px;border-radius:4px}
"""


def _esc(text: str) -> str:
    return (text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
            .replace('"', "&quot;"))


def _rows(board: dict) -> str:
    if not board:
        return '<tr><td class="f muted" colspan="2">读不到额度</td></tr>'
    out = []
    for feature, row in sorted(board.items()):
        left, share, account = row["left"], row["share"], row["account"]
        if feature in ("deep_research", "file_upload"):
            kind = "refusable"
        elif feature == "image_gen":
            kind = "countable"
        else:
            kind = ""
        cls = "zero" if left <= 0 else ""
        used = f' <span class="spent">−{row["used"]}</span>' if row["used"] else ""
        out.append(
            f'<tr><td class="f">{_esc(feature)}</td>'
            f'<td class="n {cls}">{left}/{share}{used}'
            f'<span class="muted"> · 账号{account}</span></td></tr>'
        )
    return "".join(out)


def page(current: str, boards: dict | None = None) -> str:
    """The chooser: who you are, and what each seat has left."""
    boards = boards or {}
    cards = []
    for seat_id, label in SEATS:
        board = boards.get(seat_id, {})
        cards.append(
            f'<div class="card{" now" if seat_id == current else ""}">'
            f'<h2>{_esc(label)}</h2><p class="id">{_esc(seat_id)}</p>'
            f'<a class="seat{" now" if seat_id == current else ""}" '
            f'href="/{SEATS_PATH}/{_esc(seat_id)}">'
            f'{"已是此席位" if seat_id == current else "以此席位进入"}</a>'
            f'<table>{_rows(board)}</table></div>'
        )
    owner_row = _rows(boards.get(OWNER, {}))
    return f"""<!doctype html>
<html lang="zh-CN"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>ChatShare 席位</title><style>{_STYLE}</style></head>
<body><main>
<h1>ChatShare 席位</h1>
<p class="lead">拼车后端的替身。点一个席位就以那个身份进入镜像；每个席位只看得到自己创建的东西。<br>
额度是账号的，按席位数等分（<b>不足一个的余数留给号主</b>），下面的数字是
<b>剩余/份额 · 账号总量</b>。<code>可拒绝</code>是这一跳就能挡下的，
<code>只计数</code>是发生在回合里、只能事后计数的。
当前身份：<code>{_esc(current)}</code></p>
<div class="grid">{''.join(cards)}</div>
<footer>
号主（<code>{OWNER}</code>）：<table>{owner_row}</table>
<a href="/{SEATS_PATH}/{OWNER}">回到号主身份（看得到全部，也不受份额限制）</a>
</footer>
</main></body></html>
"""


# Entering a seat has to happen on a page rather than a redirect, and the reason
# is a flash a passenger can see.
#
# The app persists the account's conversation list in `localStorage`, under a key
# that names the **account** — `cache/user-…/…/conversation-history` — and every
# seat shares that account. So a seat switch lands on a page whose sidebar is
# restored from the last seat's copy, and only replaces it when the fresh
# (filtered) list arrives. Measured: the rows appear for a moment and then
# vanish. Nobody can click them in that window, but a sidebar that shows
# somebody else's conversations at all is the one thing this feature exists to
# prevent, so it is not a cosmetic problem.
#
# Clearing the app's own query cache before the app boots is the whole fix, and
# it only has to happen here: this page is the only way a seat changes.
_ENTER = """<!doctype html>
<html lang="zh-CN"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>进入席位</title>
<noscript><meta http-equiv="refresh" content="0;url=/"></noscript>
<script>
try{
  var doomed=[];
  for(var i=0;i<localStorage.length;i++){
    var key=localStorage.key(i);
    // The app's persisted query cache. Everything under here is refetched.
    if(key&&key.indexOf("cache/")===0)doomed.push(key);
  }
  for(var j=0;j<doomed.length;j++)localStorage.removeItem(doomed[j]);
}catch(error){}
location.replace("/");
</script></head>
<body style="font-family:system-ui,sans-serif;padding:24px">正在进入席位…</body></html>
"""


def enter() -> str:
    """The page that changes seat: clear the app's cache, then go."""
    return _ENTER


def is_seat(value: str) -> bool:
    return any(value == seat_id for seat_id, _ in SEATS) or value == OWNER
