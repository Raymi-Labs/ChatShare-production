/** Real authenticated E2E with immutable public assets encoded by the candidate.
 * Private HTML/APIs and uncaptured assets remain live. No performance claims:
 * Playwright interception changes scheduling, so this is functional proof only.
 */
const {brotliDecompressSync,gunzipSync}=require('node:zlib');
const http=require('node:http'),fs=require('node:fs'),path=require('node:path'),os=require('node:os');
const {launchBackgroundBrowser:launch}=require(path.join(os.homedir(),'.codex/skills/playwright-skill/lib/background-browser.cjs'));
function rawGet(url,accept){return new Promise((resolve,reject)=>{
 const req=http.get(url,{headers:{'accept-encoding':accept}},res=>{const chunks=[];res.on('data',b=>chunks.push(b));res.on('end',()=>resolve({status:res.statusCode,headers:res.headers,body:Buffer.concat(chunks)}));res.on('error',reject);});
 req.setTimeout(10000,()=>req.destroy(new Error('Candidate static service timed out')));req.on('error',reject);
});}
async function launchBackgroundBrowser(){
 const browser=await launch(),original=browser.newContext.bind(browser),close=browser.close.bind(browser);
 const stats={encoded:0,bytes:0,liveFallback:0,encodings:{}};
 browser.newContext=async options=>{const context=await original(options);
  await context.route(/^https:\/\/(?:free|plus|pro)\.chatshare\.tv\/(?:cdn\/)?assets\//,async route=>{
   const req=route.request(),url=new URL(req.url());
   if(req.method()!=='GET'||url.search){stats.liveFallback++;return route.continue();}
   const response=await rawGet('http://127.0.0.1:8871/__public/'+url.hostname.split('.')[0]+url.pathname,'br, gzip');
   if(response.status!==200){stats.liveFallback++;return route.continue();}
   const encoding=response.headers['content-encoding']||'identity';stats.encoded++;stats.bytes+=response.body.length;stats.encodings[encoding]=(stats.encodings[encoding]||0)+1;
   // CDP Fetch.fulfillRequest expects decoded bytes even if a Content-Encoding
   // header is supplied. Real browser wire decoding is covered by paired.cjs.
   const body=encoding==='br'?brotliDecompressSync(response.body):encoding==='gzip'?gunzipSync(response.body):response.body;
   const headers={...response.headers};delete headers['content-encoding'];delete headers['content-length'];
   await route.fulfill({status:response.status,headers,body});
  });return context;
 };
 browser.close=async()=>{try{await close();}finally{fs.writeFileSync(process.env.PERF_STATIC_PROOF||'perf/artifacts/live-static-proof.json',JSON.stringify(stats,null,2));}};
 return browser;
}
module.exports={launchBackgroundBrowser};
