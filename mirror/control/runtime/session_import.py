"""Private ST injection; no token, cookie or upstream response is logged."""
import re
import time

from capture import phase, wait_for_target_page
from playwright.async_api import async_playwright

NAME = '__Secure-next-auth.session-token'


def cookies_for(token):
    token = str(token).strip().removeprefix('sess-').replace('|||', '')
    if not 20 <= len(token) <= 65536 or not re.fullmatch(r'[A-Za-z0-9_.~+/=-]+', token):
        raise ValueError('session_invalid')
    parts = [token[n:n+3933] for n in range(0, len(token), 3933)]
    return [dict(name=NAME if len(parts)==1 else NAME+'.'+str(n), value=value,
                 domain='.chatgpt.com', path='/', secure=True, httpOnly=True,
                 sameSite='Lax', expires=int(time.time())+30*86400) for n,value in enumerate(parts)]


async def inject(port, token):
    cookies = cookies_for(token)
    async with async_playwright() as p:
        with phase('import.connect_cdp'):
            browser = await p.chromium.connect_over_cdp(f'http://127.0.0.1:{port}')
        if len(browser.contexts) != 1:
            raise ValueError('profile_isolation_failed')
        context = browser.contexts[0]
        for c in await context.cookies('https://chatgpt.com/'):
            if c['name'] == NAME or c['name'].startswith(NAME+'.'):
                await context.clear_cookies(name=c['name'], domain=c['domain'], path=c['path'])
        with phase('import.cookies'):
            await context.add_cookies(cookies)
        # This fresh import profile is owned by this operation. Its initial
        # startup navigation can fail before proxy readiness (ERR_NETWORK_CHANGED).
        # Injection explicitly navigates the fixed origin; capture remains read-only.
        if len(context.pages) != 1:
            raise ValueError('profile_isolation_failed')
        page = context.pages[0]
        with phase('import.navigate'):
            await page.goto('https://chatgpt.com/', wait_until='domcontentloaded', timeout=45000)
        with phase('import.page_ready'):
            await wait_for_target_page(browser, context)
        # Real page creates its device cookie; no fabricated fingerprint/device ID.
        for _ in range(30):
            if any(c['name']=='oai-did' for c in await context.cookies('https://chatgpt.com/')):
                return
            await page.wait_for_timeout(500)
        raise ValueError('device_missing')


async def persist(port):
    async with async_playwright() as p:
        with phase('import.connect_cdp'):
            browser = await p.chromium.connect_over_cdp(f'http://127.0.0.1:{port}')
        session = await browser.new_browser_cdp_session()
        await session.send('Browser.close')
