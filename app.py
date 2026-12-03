import warnings
import logging

import uvicorn
from fastapi import FastAPI, HTTPException
from fastapi.security import HTTPBearer, HTTPAuthorizationCredentials
from fastapi.middleware.cors import CORSMiddleware

from utils.configs import enable_gateway, api_prefix
from utils.user_csrf import CsrfTemplates

warnings.filterwarnings("ignore")



class ChatExchangeLogFilter(logging.Filter):
    """Remove exchange secrets from Uvicorn's path-with-query access field."""
    def filter(self, record):
        if isinstance(record.args, tuple) and len(record.args) == 5:
            client, method, path, version, status = record.args
            if isinstance(path, str) and path.split('?', 1)[0].startswith('/chat/'):
                record.args = (client, method, path.split('?', 1)[0], version, status)
        return True


logging.getLogger("uvicorn.access").addFilter(ChatExchangeLogFilter())

log_config = uvicorn.config.LOGGING_CONFIG
default_format = "%(asctime)s | %(levelname)s | %(message)s"
access_format = r'%(asctime)s | %(levelname)s | %(client_addr)s: %(request_line)s %(status_code)s'
log_config["formatters"]["default"]["fmt"] = default_format
log_config["formatters"]["access"]["fmt"] = access_format
log_config.setdefault("filters", {})["chat_exchange_queries"] = {
    "()": ChatExchangeLogFilter,
}
log_config["handlers"]["access"].setdefault("filters", []).append("chat_exchange_queries")

app = FastAPI(
    docs_url=f"/{api_prefix}/docs",    # 设置 Swagger UI 文档路径
    redoc_url=f"/{api_prefix}/redoc",  # 设置 Redoc 文档路径
    openapi_url=f"/{api_prefix}/openapi.json"  # 设置 OpenAPI JSON 路径
)
from starlette.exceptions import HTTPException as StarletteHTTPException
from utils.diagnostics import http_exception_handler as diagnostic_http_exception_handler
app.add_exception_handler(StarletteHTTPException, diagnostic_http_exception_handler)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

# CsrfTemplates, not the stock Jinja2Templates: it is the single choke point every
# page render passes through, so CSRF token injection lives there and no route --
# new or old -- can render a form without a token. See utils/user_csrf.py.
templates = CsrfTemplates(directory="templates")
from utils.search_indexing import search_context
templates.context_processors.append(search_context)
security_scheme = HTTPBearer()

from app import app

import api.chat2api
import api.image_generations
import gateway.admin
# Admin sections are split into their own modules so parallel work items do not
# all contend for gateway/admin.py, which is the hub every admin page touches.
import gateway.admin_pool
import gateway.admin_nodes
import gateway.admin_ops
import gateway.admin_users
import gateway.admin_config
import gateway.admin_catalog
from gateway.admin_entitlement_ops import router as entitlement_ops_router
app.include_router(entitlement_ops_router)

if not enable_gateway:
    # Keep the operator shell's navigation honest when the user gateway is
    # intentionally disabled. Register inert endpoints without importing the
    # user/communications modules (which attach public routes at import time).
    from fastapi import APIRouter
    _disabled_admin_routes = APIRouter()

    async def _disabled_admin_endpoint():
        raise HTTPException(status_code=404, detail="Gateway is disabled")

    for _path in ("/admin/usage", "/admin/api/usage", "/admin/api/usage/export.csv",
                  "/admin/communications", "/admin/promotions"):
        _disabled_admin_routes.add_api_route(_path, _disabled_admin_endpoint,
                                             methods=["GET", "POST"] if _path.endswith("communications") else ["GET"])
    app.include_router(_disabled_admin_routes)

if enable_gateway:
    import gateway.login
    import gateway.chatgpt
    import gateway.gpts
    import gateway.share
    import gateway.v1
    import gateway.f_conversation_gateway
    import gateway.account
    import gateway.user
    import gateway.landing
    import gateway.public_pages
    import gateway.saas
    from gateway.usage_details import router as usage_router
    from gateway.admin_usage import router as admin_usage_router
    app.include_router(usage_router)
    from gateway.feature_quotas import router as feature_quota_router
    app.include_router(feature_quota_router)
    app.include_router(admin_usage_router)
    from gateway.onboarding_commerce import router as commerce_router
    app.include_router(commerce_router)
    import gateway.communications
    app.include_router(gateway.communications.router)
    import gateway.community
    app.include_router(gateway.community.router)
    import gateway.promotions
    app.include_router(gateway.promotions.router)
    import gateway.referrals
    app.include_router(gateway.referrals.router)
    import gateway.chat_entry
    import gateway.diagnostics
    # Declared ahead of ``gateway.backend`` below: its catch-all would otherwise
    # absorb these paths instead of letting the product pages answer them.
    import gateway.health
    import gateway.subscriptions
    import gateway.notifications
    import gateway.status
    import gateway.demo
    # Its HTTP route is declared in gateway/backend.py, ahead of the greedy
    # catch-all; this import is for the relay's WebSocket route, which no HTTP
    # route can shadow.
    import gateway.ws_relay
    # Its startup hook keeps a last-known-good copy of the ecosystem sandbox, so an
    # upstream that loses its own bundle is not an outage on our side.
    import gateway.sandbox_warm
    import gateway.backend
    from gateway.reverseProxy import ConnectorHostSandboxMiddleware

    # Registered before the app serves anything. The ecosystem-widget connector
    # host asks for `/`, which the landing route already owns, so this dispatch
    # has to happen ahead of routing -- see the middleware's own docstring.
    app.add_middleware(ConnectorHostSandboxMiddleware)
else:
    @app.api_route("/{path:path}", methods=["GET", "POST", "PUT", "DELETE", "OPTIONS", "HEAD", "PATCH", "TRACE"])
    async def reverse_proxy():
        raise HTTPException(status_code=404, detail="Gateway is disabled")


# 位于公共 CORS 外层，支付后台不会向外站泄漏 CSRF 或配置响应。
from utils.admin_browser_boundary import PaymentSettingsBrowserBoundary
app.add_middleware(PaymentSettingsBrowserBoundary, api_prefix=api_prefix)
if enable_gateway:
    from gateway.chat_entry import ChatEntryBoundary
    app.add_middleware(ChatEntryBoundary)
    from gateway.chat_access import ChatAccessBoundary
    app.add_middleware(ChatAccessBoundary)

if enable_gateway:
    from gateway.public_assets import PublicAssetCache
    app.add_middleware(PublicAssetCache)

from utils.request_timing import RequestTimingMiddleware
app.add_middleware(RequestTimingMiddleware)
from utils.diagnostics import DiagnosticsMiddleware
app.add_middleware(DiagnosticsMiddleware)

# Crawler discovery files must remain available even when the user gateway is
# disabled. The boundary itself never exposes private application routes.
from utils.search_indexing import SearchIndexingBoundary
app.add_middleware(SearchIndexingBoundary)

if __name__ == "__main__":
    uvicorn.run("app:app", host="0.0.0.0", port=5005)
    # uvicorn.run("app:app", host="0.0.0.0", port=5005, ssl_keyfile="key.pem", ssl_certfile="cert.pem")
