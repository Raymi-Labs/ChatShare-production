"""用户侧 CSRF：token 的签发、注入与校验，全仓只有这一份。

这个模块存在的直接原因是一次真实缺陷：``/settings`` 与 ``/account`` 页内的
「退出登录」按钮点下去只会得到一屏裸 JSON ``{"detail":"CSRF 校验失败"}``，而且
**没有真的登出**。

根因不是某一个模板忘了写隐藏域，而是**注入点不唯一**：

  - ``gateway.user._render_with_csrf`` 会往上下文塞 ``csrf_token`` 并在响应上写
    cookie；
  - 直接调 ``templates.TemplateResponse`` 的路由（当时是 ``/account``）两件事都不做。

只要还有第二条渲染路径，下一个新页面就会再漏一次。所以注入下沉到模板层：
:class:`CsrfTemplates` 是所有页面渲染的唯一出口，它保证

  1. 上下文里一定有 ``csrf_token``（由 context processor 提供，与调用方无关）；
  2. 响应上一定带着同一枚 cookie（由 ``TemplateResponse`` 覆写负责）。

路由怎么写、走哪条渲染路径都不影响这两条。模板里的表单用 ``{{ csrf_field() }}``
取那个隐藏域。``tests/test_user_page_csrf.py`` 会遍历全部模板，任何 POST 表单少了
CSRF 字段都会让它变红 —— 那才是「下一个页面也不会漏」的保证。

校验口径是标准的 double-submit cookie：cookie 里的值与表单里的值必须一致。
cookie 本身不是凭据（它不签名、也不绑定会话），它的作用只是让「跨站伪造的表单
提交」带不上正确的值 —— 攻击者的页面读不到受害者的 cookie。
"""
import hmac
import secrets as pysecrets

from fastapi import HTTPException, Request
from fastapi.templating import Jinja2Templates
from jinja2 import pass_context
from markupsafe import Markup

import utils.configs as configs


class CsrfError(HTTPException):
    """CSRF 校验失败。

    单独一个异常类型而不是直接抛 ``HTTPException(403)``：只有把这一类失败标出来，
    才能只给它配中文错误页（见 ``gateway.user.csrf_error_page``），而不动其余 403
    的响应口径 —— 尤其是反代那些必须保持 JSON 的接口。

    ``detail`` 保持既有字符串不变：接口客户端读到的仍是同一句话。
    """

    def __init__(self, detail: str = "CSRF 校验失败"):
        super().__init__(status_code=403, detail=detail)


def is_https(request: Request) -> bool:
    """是否走 HTTPS。反代内网里 ``url.scheme`` 常是 http，所以也认这个头。"""
    return request.url.scheme == "https" or request.headers.get("x-forwarded-proto") == "https"


def cookie_token(request: Request) -> str:
    """请求里**已有**的 CSRF token；没有则空串。

    校验方必须用这个而不是 :func:`ensure_token`：后者在缺失时会现生成一枚，
    于是任何没有 cookie 的请求都能自证，校验就形同虚设。
    """
    return request.cookies.get(configs.user_csrf_cookie) or ""


def ensure_token(request: Request) -> str:
    """本次请求使用的 token：沿用 cookie，缺了就新发一枚并记在 ``request.state``。

    同一请求内可重复调用（context processor 与响应钩子都会调），结果稳定 ——
    否则表单里那一枚和响应 cookie 里那一枚不是同一个值，用户下一次提交必然 403。
    """
    token = getattr(request.state, "csrf_token", "")
    if token:
        return token
    token = cookie_token(request) or pysecrets.token_hex(16)
    request.state.csrf_token = token
    return token


def attach_cookie(response, request: Request, token: str) -> None:
    """把 token 写到响应 cookie 上。

    ``httponly=False`` 是刻意的：cookie 值本身不是凭据，页面脚本读得到才有意义。
    真正拦住跨站提交的是 ``samesite="strict"`` 与「跨站页面读不到本站 cookie」。
    """
    response.set_cookie(
        configs.user_csrf_cookie, token,
        max_age=configs.user_session_max_age, httponly=False, samesite="strict",
        secure=is_https(request), path="/",
    )


def verify(request: Request, form_token) -> None:
    """校验表单 token 与 cookie 是否一致；不一致抛 :class:`CsrfError`。

    比较前先编码成 bytes：``hmac.compare_digest`` 不接受非 ASCII 的 str，直接比较
    会抛 ``TypeError`` 变成 500 —— 一个畸形表单不该被当成服务器故障。
    """
    cookie_val = cookie_token(request)
    submitted = form_token or ""
    if not cookie_val or not submitted:
        raise CsrfError()
    if not hmac.compare_digest(cookie_val.encode("utf-8"), submitted.encode("utf-8")):
        raise CsrfError()


@pass_context
def _csrf_field(context) -> Markup:
    """模板全局：``{{ csrf_field() }}`` 展开成隐藏域。

    隐藏域的字段名只写在这里一处，模板侧无从写错；空 token 会渲染成空 value，
    提交时被 :func:`verify` 挡下，而不是静默通过。
    """
    token = context.get("csrf_token", "")
    return Markup(f'<input type="hidden" name="csrf_token" value="{token}">')


def _csrf_context(request: Request) -> dict:
    """context processor：任何一次模板渲染都带上 ``csrf_token``。"""
    return {"csrf_token": ensure_token(request)}


def _request_of(args, kwargs):
    """从 ``TemplateResponse`` 的实参里取 request；取不到返回 ``None``（不抛）。

    starlette 同时接受 ``(name, context)`` 与 ``(request, name, context)`` 两种写法，
    这里两种都认。认不出来只是少写一枚 cookie，不该把整个页面渲染搞崩。
    """
    if args:
        first = args[0]
        if isinstance(first, Request):
            return first
        context = args[1] if len(args) > 1 else kwargs.get("context")
    else:
        context = kwargs.get("context")
    if isinstance(context, dict):
        return context.get("request")
    return kwargs.get("request")


class CsrfTemplates(Jinja2Templates):
    """全站唯一的模板渲染出口（``app.templates``）。见模块 docstring。

    相对 ``Jinja2Templates`` 只增加两件事，且都在这一层完成：上下文里的
    ``csrf_token``、响应上的 CSRF cookie。不渲染模板的响应（重定向、JSON）不受影响。
    """

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.context_processors.append(_csrf_context)
        self.env.globals["csrf_field"] = _csrf_field

    def TemplateResponse(self, *args, **kwargs):
        request = _request_of(args, kwargs)
        response = super().TemplateResponse(*args, **kwargs)
        if request is not None:
            attach_cookie(response, request, ensure_token(request))
        return response
