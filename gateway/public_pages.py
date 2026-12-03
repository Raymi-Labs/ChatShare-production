"""Public product explanations; no user, account-pool or payment mutations."""
from fastapi import Request
from app import app, templates

PAGES = {
    '/free-trial': 'trial', '/deep-research': 'research', '/guide': 'guide',
    '/about': 'about', '/privacy': 'privacy', '/terms': 'terms',
}

async def public_page(request: Request):
    return templates.TemplateResponse('public_content.html', {
        'request': request, 'public_guest': True, 'page_key': PAGES[request.url.path],
    }, headers={'Cache-Control': 'private, no-store'})

for path in PAGES:
    app.add_api_route(path, public_page, methods=['GET'], include_in_schema=False)
