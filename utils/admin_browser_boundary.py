"""支付后台使用管理员身份和 CSRF，不依赖代理还原出的外部 Origin。

支付设置响应不继承公共 API 的宽松 CORS：外站脚本不能读取配置及 CSRF，
携带自定义 CSRF 头的跨站写入会在预检阶段被拒绝。同站浏览器无需 CORS。
"""
from starlette.responses import JSONResponse


class PaymentSettingsBrowserBoundary:
    def __init__(self, app, api_prefix=''):
        self.app = app
        prefix = (api_prefix or '').strip('/')
        self.roots = ('/admin/payments', f'/{prefix}/admin/payments') if prefix else ('/admin/payments',)

    async def __call__(self, scope, receive, send):
        path = scope.get('path', '')
        root_path = scope.get('root_path', '').rstrip('/')
        if root_path and path.startswith(root_path + '/'):
            path = path[len(root_path):]
        protected = scope['type'] == 'http' and any(path == p or path.startswith(p + '/') for p in self.roots)
        if not protected:
            await self.app(scope, receive, send)
            return

        async def send_private(message):
            if message['type'] == 'http.response.start':
                headers = [(k, v) for k, v in message.get('headers', [])
                           if not k.lower().startswith(b'access-control-')
                           and k.lower() not in (b'cache-control', b'x-frame-options', b'x-content-type-options')]
                headers.extend([(b'cache-control', b'no-store'),
                                (b'x-frame-options', b'DENY'),
                                (b'x-content-type-options', b'nosniff'),
                                (b'content-security-policy', b"frame-ancestors 'none'")])
                message = {**message, 'headers': headers}
            await send(message)

        if scope['method'] == 'OPTIONS':
            await JSONResponse({'detail': '支付后台不提供跨域接口'}, status_code=403)(scope, receive, send_private)
            return
        await self.app(scope, receive, send_private)
