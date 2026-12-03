from fastapi import Request
from app import app
from gateway.account_surface import account_surface_response


@app.get("/login")
async def login_html(request: Request):
    """Retire the legacy seed form; operators import credentials in admin/pool."""
    return account_surface_response('/login', request.method)
