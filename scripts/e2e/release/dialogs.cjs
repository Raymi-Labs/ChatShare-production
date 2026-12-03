/** Dismiss only observed informational dialogs, through their normal UI. */
async function install(page,record=()=>{}) {
  const community=page.locator('#community-join-dialog[open]');
  await page.addLocatorHandler(community,async()=>{await community.getByRole('button',{name:'关闭入群提醒',exact:true}).click();record('dismissed-community-introduction');});
  const health=page.getByRole('dialog').filter({hasText:'你已可在 ChatGPT 中使用健康'});
  await page.addLocatorHandler(health,async()=>{await health.getByRole('button').first().click();record('clicked-health-introduction-close');});
  const memory=page.getByRole('dialog').filter({hasText:'更相关、更个性化的回复'});
  await page.addLocatorHandler(memory,async()=>{await memory.getByRole('button',{name:'知道了',exact:true}).click();record('clicked-memory-introduction-acknowledgment');});
}
module.exports={install};
