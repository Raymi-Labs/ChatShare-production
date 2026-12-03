"""真实客户端 IP —— 管理后台白名单与用户侧限流**共用同一套**判定。

两条规则，缺一不可：

  1. TCP 对端 IP 是唯一不可伪造的来源。只有当对端本身出现在 ``USER_TRUSTED_PROXIES``
     里时，才允许它替别人说话（指认 X-Forwarded-For）。
  2. 采信 XFF 时**从右往左**剥掉可信跳，取第一个不可信的作为客户端。Cloudflare 与
     Nginx 都是**追加**（``$proxy_add_x_forwarded_for``）而非覆盖：客户端自带
     ``XFF: 1.2.3.4`` 时 app 看到的是 ``1.2.3.4, <真实IP>``，取最左段等于让攻击者用
     一行请求头决定自己被认成谁。

2026-09 之前后台另有一套自己的解析（``ADMIN_TRUST_PROXY`` 布尔开关 + 取 XFF 最左段）。
那套在反代下有两个后果：所有人被算成同一个 IP（限流/白名单一起失真），且最左段可伪造
—— 自带 ``X-Forwarded-For: <白名单里的 IP>`` 就能直接穿过后台白名单。两条路径合并到
这里之后，后台不可能再出现与用户侧不一致的判定。

失败方向仍与用户侧一致：未配置 ``USER_TRUSTED_PROXIES`` 时谁的 XFF 都不信，一律用 TCP
对端 —— 反代下表现为「所有人挤在一个桶里 / 全被白名单拒掉」（五分钟内必然被发现），
而不是「白名单静默失效」。
"""
import ipaddress

from utils.Logger import logger
import utils.configs as configs


def peer_ip(request) -> str:
    """TCP 对端 IP —— 唯一不可伪造的那个。"""
    return request.client.host if request.client else "unknown"


def is_trusted_proxy(peer: str) -> bool:
    """``peer`` 是否是配置里声明过的反代（支持单 IP 与 CIDR）。"""
    if not configs.user_trusted_proxies or peer in ("", "unknown"):
        return False
    try:
        peer_obj = ipaddress.ip_address(peer)
    except ValueError:
        return False
    for rule in configs.user_trusted_proxies:
        try:
            if "/" in rule:
                if peer_obj in ipaddress.ip_network(rule, strict=False):
                    return True
            elif peer_obj == ipaddress.ip_address(rule):
                return True
        except ValueError:
            logger.warning(f"[client-ip] USER_TRUSTED_PROXIES 规则无效: {rule}")
    return False


def client_ip(request) -> str:
    """限流 / 白名单用的客户端 IP（规则见模块 docstring）。"""
    peer = peer_ip(request)
    if not is_trusted_proxy(peer):
        return peer
    hops = [h.strip() for h in (request.headers.get("x-forwarded-for") or "").split(",")]
    for hop in reversed(hops):
        if hop and not is_trusted_proxy(hop):
            return hop
    # 整条链都是可信反代（或 XFF 为空）：没有比对端更靠谱的信息了
    return peer


def ip_in_rules(ip: str, rules) -> bool:
    """``ip`` 是否命中规则列表（单 IP / CIDR / IPv6）。

    ``rules`` 为空 = 未配置：本函数返回 False，由调用方决定「未配置」的语义是放行还是
    拒绝。把这两种情况分开是有意的 —— 「没配白名单」和「配了但不匹配」在后台是相反的
    结局（全放行 vs 403），不能在这儿合并。
    """
    if not rules or ip in ("", "unknown"):
        return False
    try:
        ip_obj = ipaddress.ip_address(ip)
    except ValueError:
        logger.warning(f"[client-ip] 无法解析 IP: {ip}")
        return False
    for rule in rules:
        rule = (rule or "").strip()
        if not rule:
            continue
        try:
            if "/" in rule:
                if ip_obj in ipaddress.ip_network(rule, strict=False):
                    return True
            elif ip == rule or ip_obj == ipaddress.ip_address(rule):
                return True
        except ValueError:
            logger.warning(f"[client-ip] 规则无效: {rule}")
            continue
    return False


def request_scheme(request) -> str:
    """浏览器实际用的协议（``http`` 或 ``https``）。

    **与 ``utils.mailer.request_origin`` 是两个问题，不要合并：**

      * 这里回答「回给**这个调用者自己**的地址该用什么协议」。答错的代价是浏览器按
        混合内容把它拦掉 —— 上传的 PUT、websocket 握手都是这个死法，静默、无日志，
        只表现为「点了没反应」；
      * 那边回答「邮件里那条**别人会点开**的链接该指向谁」。答错的代价是别人拿着一次性
        token 去攻击者的域名，所以它只在 TCP 对端是可信反代时才采信转发头。

    ``X-Forwarded-Proto`` 在这里可以优先采信：本仓部署里 nginx 是用
    ``proxy_set_header``（覆写）而非追加设置它，客户端伪造的值到不了应用；而 TLS 在
    反代终结，``request.url.scheme`` 在生产上恒为 ``http``。

    取第一个值：反代链可能给出 ``https, http``，第一个才是客户端实际用的。
    """
    forwarded = (request.headers.get("x-forwarded-proto") or "").split(",")[0].strip().lower()
    if forwarded in ("http", "https"):
        return forwarded
    return request.url.scheme or "http"


def browser_origin(request) -> str:
    """回给浏览器的绝对源（``scheme://host``，无结尾斜杠）；Host 缺失时返回空串。

    与 :func:`request_scheme` 配套：拼出来的地址是交给**发起这次请求的那个浏览器**
    自己去用的，所以 Host 就用它自己发的那个（反代已用 ``proxy_set_header Host $host``
    覆写），不再做信任判定 —— 这不是一条要给别人点开的链接，见 ``request_scheme``。
    """
    host = (request.headers.get("host") or "").strip()
    if not host:
        return ""
    return f"{request_scheme(request)}://{host}"
