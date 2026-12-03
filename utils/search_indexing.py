"""Explicit public search surface; never infer a canonical origin from Host."""
from urllib.parse import parse_qsl, urlsplit

from starlette.datastructures import Headers, MutableHeaders
from starlette.responses import PlainTextResponse, Response

SITE_ORIGIN = 'https://chatshare.tv'
SITE_NAME = 'ChatShare'
# Public ownership proof downloaded from Baidu; retain while the site is verified.
BAIDU_VERIFICATION_PATH = '/baidu_verify_codeva-dOi9ah38Cb.html'
BAIDU_VERIFICATION_BODY = 'd754821f306385c47758c0bb232cadaf'
PUBLIC_PAGES = {
    '/': ('ChatShare｜ChatGPT Plus、Pro 拼车与独享，支持免费体验', '在 ChatShare 使用 ChatGPT 聊天、联网搜索、深度研究和图片生成。了解 Plus、Pro 拼车与独享套餐，以及 Free 公益入口和一小时 Plus 试用。'),
    '/store': ('ChatGPT Plus、Pro 拼车与独享套餐价格｜ChatShare', '比较当前 ChatGPT Plus、Pro 拼车与独享价格、人数和时长。了解两档怎么选、短期使用与深度研究额度规则；匿名可看真实商品，登录后购买。'),
    '/help': ('使用帮助与 QQ 群支持｜ChatShare', '查看 ChatShare 注册、免费体验、套餐有效期、续费与故障排查说明。客服在 QQ 交流群内，群号 1126584370。'),
    '/free-trial': ('ChatGPT 免费体验：Free 与一小时 Plus 试用｜ChatShare', '了解 Free 公益车队与一小时 Plus 试用的区别。注册后从概览进入，Plus 试用从首次点击开始计时，活动福利另按活动规则领取。'),
    '/deep-research': ('ChatGPT 深度研究教程：Plus / Pro 额度、开始与报告下载｜ChatShare', '用真实测试说明 ChatGPT 深度研究如何确认草案、开始任务、核对来源和下载报告。了解 Plus / Pro 额度区别，以及三人车、五人车如何分配次数。'),
    '/guide': ('ChatShare 新手指南：注册、选套餐与开始聊天', '从注册验证邮箱到进入 Free、Plus 或 Pro，了解聊天、联网搜索、上传文件、历史会话和续费的使用步骤。'),
    '/about': ('关于 ChatShare：产品、使用方式与支持渠道', 'ChatShare 提供 ChatGPT 网页聊天使用权限，支持拼车与独享。了解独立运营关系、服务范围及 QQ 群支持渠道。'),
    '/privacy': ('隐私与数据使用说明｜ChatShare', '了解 ChatShare 的账号、订单、使用记录及聊天内容如何用于提供服务，共享账号的边界，以及数据问题的联系渠道。'),
    '/terms': ('服务与购买规则｜ChatShare', '了解 ChatShare 套餐计时、共享与独享、功能范围、到期保留、退款及故障处理规则，购买前请阅读。'),
}


def public_request(request):
    return (request.url.hostname == urlsplit(SITE_ORIGIN).hostname
            and request.url.path in (*PUBLIC_PAGES, '/landing')
            and not request.query_params.get('token'))


def search_context(request):
    path = '/' if request.url.path == '/landing' else request.url.path
    if not public_request(request):
        return {'search_page': None}
    title, description = PUBLIC_PAGES[path]
    return {'search_page': {'title': title, 'description': description,
                            'url': SITE_ORIGIN + path},
            'search_site_name': SITE_NAME, 'search_site_origin': SITE_ORIGIN}


class SearchIndexingBoundary:
    """Serve crawler files before chat authentication, protect every other response.

    robots is not access control. Private routes remain crawlable on the website
    so crawlers can see noindex; existing authentication still protects content.
    No response bodies or streaming/WebSocket behavior are changed.
    """
    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope['type'] != 'http':
            return await self.app(scope, receive, send)
        headers = Headers(scope=scope)
        host = headers.get('host', '').lower()
        website = host == urlsplit(SITE_ORIGIN).netloc
        path = scope.get('path', '')
        if path == BAIDU_VERIFICATION_PATH:
            if not website:
                response = PlainTextResponse('Not Found', status_code=404)
            elif scope['method'] not in ('GET', 'HEAD'):
                response = PlainTextResponse('Method Not Allowed', status_code=405,
                                             headers={'Allow': 'GET, HEAD'})
            else:
                response = Response(BAIDU_VERIFICATION_BODY, media_type='text/html')
            response.headers['X-Robots-Tag'] = 'noindex'
            if scope['method'] == 'HEAD':
                response.body = b''
            return await response(scope, receive, send)
        if scope['method'] in ('GET', 'HEAD') and path in ('/robots.txt', '/sitemap.xml'):
            if path == '/robots.txt':
                body = ('User-agent: *\nAllow: /\n\nSitemap: ' + SITE_ORIGIN + '/sitemap.xml\n'
                        if website else 'User-agent: *\nDisallow: /\n')
                response = PlainTextResponse(body)
            elif website:
                entries = ''.join('<url><loc>' + SITE_ORIGIN + p + '</loc></url>' for p in PUBLIC_PAGES)
                response = Response('<?xml version="1.0" encoding="UTF-8"?>\n'
                    '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">'
                    + entries + '</urlset>\n', media_type='application/xml')
            else:
                response = PlainTextResponse('Not Found', status_code=404)
            response.headers['X-Robots-Tag'] = 'noindex'
            if scope['method'] == 'HEAD':
                response.body = b''
            return await response(scope, receive, send)

        query = dict(parse_qsl(scope.get('query_string', b'').decode('latin1')))
        candidate = website and path in (*PUBLIC_PAGES, '/landing') and not query.get('token')

        async def indexed_send(message):
            if message['type'] == 'http.response.start':
                response_headers = MutableHeaders(scope=message)
                is_html = response_headers.get('content-type', '').startswith('text/html')
                public = candidate and message['status'] == 200 and is_html
                if not public:
                    response_headers['X-Robots-Tag'] = 'noindex, nofollow'
                elif path == '/':
                    # Root depends on login; neither CDN nor browser may cache it.
                    response_headers['Cache-Control'] = 'private, no-store'
            await send(message)

        await self.app(scope, receive, indexed_send)
