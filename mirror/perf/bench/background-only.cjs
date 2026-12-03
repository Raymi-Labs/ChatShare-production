// Test-process-only adapter for older regression files that launch Chromium.
// Keeps all such tests headful/background and retains the launcher cleanup path.
const path=require('node:path'),os=require('node:os');
const pw=require(require.resolve('playwright',{paths:[process.cwd(),path.join(os.homedir(),'.codex/skills/playwright-skill')]}));
const {launchBackgroundBrowser}=require(path.join(os.homedir(),'.codex/skills/playwright-skill/lib/background-browser.cjs'));
pw.chromium.launch=()=>launchBackgroundBrowser();
