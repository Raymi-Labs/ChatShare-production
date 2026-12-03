// Local interactive handoff. No payments, generation, or production mutation.
const fs = require('node:fs');
const crypto = require('node:crypto');
const {interactiveContext} = require('./mirror_acceptance/interactive_context.cjs');

async function openLocalPreview({origin, credentialsPath, certificatePath, email, check = false}) {
  const {chromium} = require(process.env.PLAYWRIGHT_MODULE || 'playwright');
  const url = new URL(origin);
  if (url.protocol !== 'https:' || !url.hostname.endsWith('.test') || url.pathname !== '/')
    throw new Error('Expected a local HTTPS .test origin');
  const certificate = new crypto.X509Certificate(fs.readFileSync(certificatePath));
  if (Date.now() < Date.parse(certificate.validFrom) || Date.now() > Date.parse(certificate.validTo))
    throw new Error('Renew the local TLS certificate before opening the preview');
  const pin = crypto.createHash('sha256').update(certificate.publicKey.export({type:'spki', format:'der'})).digest('base64');
  const browser = await chromium.launch({headless:false, args:[
    '--no-proxy-server',
    `--host-resolver-rules=MAP *.${url.hostname} 127.0.0.1, MAP ${url.hostname} 127.0.0.1`,
    '--ignore-certificate-errors-spki-list=' + pin,
  ]});
  try {
    const context = await interactiveContext(browser);
    const user = await context.newPage();
    const creds = JSON.parse(fs.readFileSync(credentialsPath));
    await user.goto(url.origin + '/signin');
    await user.locator('#email').fill(email);
    await user.locator('#password').fill(creds.password);
    await user.getByRole('button', {name:'登录', exact:true}).click();
    await user.waitForURL(url.origin + '/dashboard');
    const adminContext = await interactiveContext(browser);
    const admin = await adminContext.newPage();
    await admin.goto(url.origin + '/admin/login');
    await admin.locator('#admin-password').fill(creds.admin);
    await admin.getByRole('button', {name:'登录后台'}).click();
    await admin.waitForURL(url.origin + '/admin');
    await user.bringToFront();
    if (user.viewportSize() !== null || !await user.evaluate(() => innerHeight < outerHeight && innerWidth <= outerWidth))
      throw new Error('Preview does not fit the native window');
    console.log(JSON.stringify({userDashboard:true, adminAuthenticated:true, nativeViewport:true, check}));
    if (check) await browser.close();
    else await new Promise(resolve => browser.on('disconnected', resolve));
  } catch (error) {
    await browser.close();
    throw error;
  }
}
module.exports = {openLocalPreview};
if (require.main === module) {
  const args = process.argv.slice(2), check = args.includes('--check');
  const positional = args.filter(arg => arg !== '--check');
  if (positional.length !== 4) {
    console.error('Usage: node scripts/open_local_preview.cjs ORIGIN CREDENTIALS_JSON TLS_CERT EMAIL [--check]');
    process.exitCode = 1;
  } else {
    const [origin, credentialsPath, certificatePath, email] = positional;
    openLocalPreview({origin, credentialsPath, certificatePath, email, check}).catch(() => {
      console.error('Local preview failed; check the service, local certificate and private credentials.');
      process.exitCode = 1;
    });
  }
}
