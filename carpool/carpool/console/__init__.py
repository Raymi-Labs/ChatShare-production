"""Independent admin console; prefix is changed only by the coordinator."""

PREFIX = "/console"
PAGES = (
    ("admin", "总览", ""),
    ("admin_fleet", "车队", "/fleet"),
    ("admin_health", "健康", "/health"),
    ("admin_jobs", "任务", "/jobs"),
    ("admin_trade", "交易与权益", "/trade"),
    ("admin_logs", "日志与审计", "/logs"),
    ("admin_settings", "设置", "/settings"),
)


def install(app):
    from .views import router

    app.include_router(router, prefix=PREFIX)
    from .onboarding import router as onboarding_router
    from .onboarding import websocket_router
    app.include_router(onboarding_router, prefix=PREFIX)
    app.include_router(websocket_router, prefix=PREFIX)
