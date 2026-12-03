/** Preload: register task browsers before work and clean them on fatal errors. */
const fs=require('node:fs'),path=require('node:path'),os=require('node:os');
const helper=require(path.join(os.homedir(),'.codex/skills/playwright-skill/lib/background-browser.cjs'));
const launch=helper.launchBackgroundBrowser;const browsers=new Set();
async function register(browser){
  const out=process.env.CHATSHARE_E2E_OUTPUT;if(!out)return;
  const cdp=await browser.newBrowserCDPSession();
  try{const info=await cdp.send('SystemInfo.getProcessInfo');fs.mkdirSync(out,{recursive:true,mode:0o700});fs.writeFileSync(path.join(out,'browser-processes.json'),JSON.stringify(info.processInfo.map(p=>({pid:p.id,type:p.type}))),{mode:0o600});}
  finally{await cdp.detach();}
}
helper.launchBackgroundBrowser=async(...args)=>{
  const browser=await launch(...args);browsers.add(browser);
  const close=browser.close.bind(browser);
  browser.close=async()=>{try{await register(browser);}catch{}try{await close();}finally{browsers.delete(browser);}};
  try{await register(browser);}catch(error){await browser.close();throw error;}
  return browser;
};
let stopping=false;
async function stop(code,error){
  if(stopping)return;stopping=true;if(error)console.error(error);
  const deadline=setTimeout(()=>process.exit(code),10000);
  await Promise.allSettled([...browsers].map(b=>b.close()));clearTimeout(deadline);process.exit(code);
}
for(const signal of ['SIGTERM','SIGINT'])process.on(signal,()=>stop(124));
process.on('uncaughtException',error=>stop(1,error));
process.on('unhandledRejection',error=>stop(1,error));
