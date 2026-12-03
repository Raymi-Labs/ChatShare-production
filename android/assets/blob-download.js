(() => {
  if (window.__chatshareBlobInstalled) return;
  window.__chatshareBlobInstalled = true;
  let port;
  const maxBytes = 32 * 1024 * 1024;
  window.addEventListener('message', event => {
    // Android postWebMessage has no sending Window; iframe/window messages do.
    if (event.source === null && event.data === 'chatshare-download-port' && event.ports.length === 1) {
      if (port) port.close();
      port = event.ports[0];
    }
  });
  const originalClick = HTMLAnchorElement.prototype.click;
  HTMLAnchorElement.prototype.click = function () {
    if (!this.href.startsWith('blob:') || !this.download || !port) {
      return originalClick.call(this);
    }
    const url = this.href;
    const filename = this.download;
    fetch(url).then(response => {
      if (!response.ok) throw Error('blob_read');
      return response.blob();
    }).then(blob => {
      if (blob.size > maxBytes) throw Error('too_large');
      // The HTML viewer supplies text/plain. MediaStore otherwise appends .txt to its .html name.
      const mime = blob.type === 'text/plain' && /\.html$/i.test(filename)
        ? 'text/html' : blob.type || 'application/octet-stream';
      const reader = new FileReader();
      reader.onload = () => port.postMessage(JSON.stringify({
        filename, mime,
        data: String(reader.result).split(',')[1]
      }));
      reader.onerror = () => port.postMessage(JSON.stringify({error: 'blob_read'}));
      reader.readAsDataURL(blob);
    }).catch(error => port.postMessage(JSON.stringify({error: error.message === 'too_large' ? 'too_large' : 'blob_read'})));
  };
})();
