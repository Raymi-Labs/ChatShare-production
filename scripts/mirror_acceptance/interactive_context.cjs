// Human previews must follow the native window, including later user resizing.
// Fixed viewports are for automated device screenshots, not interactive handoff.
async function interactiveContext(browser) {
  return browser.newContext({viewport: null});
}
module.exports = {interactiveContext};
