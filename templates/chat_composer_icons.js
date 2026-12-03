/* External SVG <use> loads can wait behind the entire module graph in Chrome.
 * Render the same public upstream symbol locally; never substitute an icon. */
(() => {
  'use strict';
  if (window.__chatshareComposerIcons) return;
  window.__chatshareComposerIcons = true;
  const sprites = __CHATSHARE_COMPOSER_SPRITES__;
  const assets = new Map(), definitions = new WeakMap();
  const namespace = 'http://www.w3.org/2000/svg';
  let serial = 0, stopped = false;
  function source(use) {
    if (use.localName !== 'use' || use.namespaceURI !== namespace) return null;
    const href = use.getAttribute('href') || use.getAttribute('xlink:href') || '';
    const match = /^(\/(?:cdn\/)?assets\/sprites-composer-[\w-]+\.svg)#([\w-]+)$/.exec(href);
    return match ? {href, path:match[1], id:match[2]} : null;
  }
  function enhance(use) {
    const ref = source(use);
    if (!ref || stopped) return;
    const filename = ref.path.split('/').pop();
    if (!Object.hasOwn(sprites, filename)) return;
    if (!assets.has(filename)) assets.set(filename,
      new DOMParser().parseFromString(sprites[filename], 'image/svg+xml'));
    const symbol = assets.get(filename).getElementById(ref.id);
    if (!symbol || symbol.localName !== 'symbol') return;
    const copy = document.importNode(symbol, true), defs = document.createElementNS(namespace, 'defs');
    copy.id = 'chatshare-composer-icon-' + (++serial);
    defs.append(copy);
    definitions.get(use)?.remove();
    definitions.set(use, defs);
    defs.setAttribute('data-chatshare-icon', '');
    use.parentNode.prepend(defs);
    use.setAttribute('href', '#' + copy.id);
    use.removeAttribute('xlink:href');
  }
  const observer = new MutationObserver(records => {
    for (const record of records) {
      if (record.type === 'attributes') enhance(record.target);
      for (const node of record.addedNodes) {
        if (!(node instanceof Element)) continue;
        if (node.localName === 'use') enhance(node);
        node.querySelectorAll('use').forEach(enhance);
      }
    }
  });
  observer.observe(document, {subtree:true, childList:true, attributes:true, attributeFilter:['href', 'xlink:href']});
  document.querySelectorAll('use').forEach(enhance);
  window.addEventListener('pageshow', event => {
    if (!event.persisted) return;
    stopped = false;
    observer.observe(document, {subtree:true, childList:true, attributes:true, attributeFilter:['href', 'xlink:href']});
    document.querySelectorAll('use').forEach(enhance);
  });
  window.addEventListener('pagehide', () => {
    stopped = true; observer.disconnect(); assets.clear();
  });
})();
