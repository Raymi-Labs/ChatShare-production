"""Public dependency extraction must never publish arbitrary upstream URLs."""
from gateway.chat_preparation import public_assets


def test_public_assets_filter_private_and_foreign_urls():
    html = '''<script src="https://cdn.oaistatic.com/assets/a.js"></script>
    <script src="https://evil.test/assets/private.js"></script>
    <script src="https://user:secret@cdn.oaistatic.com/assets/private.js"></script>
    <script src="/backend-api/models"></script>
    <script src="/assets/private.js?token=secret"></script>
    <script src="/assets/../private.js"></script>
    <script src="/assets/%2e%2e/private.js"></script>
    <script src="http://cdn.oaistatic.com/assets/insecure.js"></script>
    <script src="https://[malformed/assets/private.js"></script>
    <link rel="stylesheet" href="/cdn/assets/b.css">
    <script>const manifest=["/assets/a.js", "/cdn/assets/chunk.js"];</script>'''
    assert public_assets(html, 'https://plus.chatshare.test') == [
        'https://plus.chatshare.test/assets/a.js',
        'https://plus.chatshare.test/cdn/assets/b.css',
        'https://plus.chatshare.test/cdn/assets/chunk.js',
    ]


def test_public_asset_manifest_is_bounded_and_deduplicated():
    html = ''.join(f'<script src="/assets/{index}.js"></script>' for index in range(300))
    result = public_assets(html + html, 'https://pro.chatshare.test')
    assert len(result) == len(set(result)) == 256
    assert all(url.startswith('https://pro.chatshare.test/assets/') for url in result)


def test_early_init_preserves_the_official_new_conversation_shape(tmp_path):
    import subprocess
    from pathlib import Path
    from gateway.chat_ui_policy import inject_chat_ui_policy
    document = tmp_path / 'early.html'
    document.write_text(inject_chat_ui_policy('<html><head></head><body></body></html>',
                                             preparation_context='a' * 64))
    script = r"""
const fs=require('fs'),path=require('path'),os=require('os'),assert=require('node:assert/strict');
const {chromium}=require(require.resolve('playwright', {paths:[process.cwd(),path.join(os.homedir(),'.codex/skills/playwright-skill')]}));
(async()=>{
 const browser=await chromium.launch({headless:true});
 try {
  const page=await browser.newPage(); const calls=[];
  await page.addInitScript(()=>Object.defineProperty(document,'prerendering',{value:true}));
  await page.route('https://plus.chatshare.test/**',async route=>{
   const request=route.request(),url=new URL(request.url());
   if(url.pathname==='/')return route.fulfill({contentType:'text/html; charset=utf-8',body:fs.readFileSync(process.argv[1],'utf8')});
   calls.push({path:url.pathname,method:request.method(),body:request.postData(),type:request.headers()['content-type']});
   return route.fulfill({json:url.pathname.endsWith('/init')?{default_model_slug:'current'}:{models:[{slug:'current'}]}});
  });
  await page.goto('https://plus.chatshare.test/');
  await page.waitForFunction(()=>performance.getEntriesByName('chatshare-early-init-end').length>0 && performance.getEntriesByName('chatshare-early-models-end').length>0);
  const init=calls.find(r=>r.path.endsWith('/init'));
  assert.equal(init.method,'POST'); assert.equal(init.type,'application/json');
  const expected=await page.evaluate(()=>({requested_default_model:null,conversation_id:null,timezone:Intl.DateTimeFormat().resolvedOptions().timeZone,timezone_offset_min:new Date().getTimezoneOffset(),conversation_origin:null}));
  assert.deepEqual(JSON.parse(init.body),expected);
  // A real official call with the same fields in another JSON order reuses once.
  await page.evaluate(async body=>{const r=await fetch(new Request(location.origin+'/backend-api/conversation/init',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(body)}));await r.json();},Object.fromEntries(Object.entries(expected).reverse()));
  assert.equal(calls.filter(r=>r.path.endsWith('/init')).length,1);
  await page.evaluate(async body=>{await fetch(new Request(location.origin+'/backend-api/conversation/init',{method:'POST',body:JSON.stringify(body)}));},expected);
  assert.equal(calls.filter(r=>r.path.endsWith('/init')).length,2);
  assert.equal(calls.find(r=>r.path.endsWith('/models')).type,undefined);
  assert.equal(await page.evaluate(()=>performance.getEntriesByName('chatshare-composer-ready').length),0);
 } finally {await browser.close();}
})().catch(error=>{console.error(error.stack);process.exitCode=1});
"""
    result = subprocess.run(['node', '-e', script, str(document)],
                            cwd=Path(__file__).resolve().parents[1],
                            capture_output=True, text=True, timeout=30)
    assert result.returncode == 0, result.stdout + result.stderr


def test_preparation_prioritizes_boot_resources_and_verified_chinese_bundle():
    html = ('<link rel="icon" href="/cdn/assets/favicon.ico">'
            '<link rel="modulepreload" href="/cdn/assets/4813494d-k8irhwgyndslitf0.js">'
            '<link rel="stylesheet" href="/cdn/assets/root.css">')
    assets = public_assets(html, 'https://plus.chatshare.test')
    assert assets[-1].endswith('/favicon.ico')
    assert any(url.endswith('/04a8820c-nidi2mzu6wv9l7sn.js') for url in assets)
    assert not any('04a8820c' in url for url in public_assets(
        html.replace('k8irhwgyndslitf0', 'unverified'), 'https://plus.chatshare.test'))
