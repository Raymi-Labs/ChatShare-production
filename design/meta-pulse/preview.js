const button=document.querySelector('#theme');
let palette;
fetch('theme.json').then(r=>r.json()).then(d=>{palette=d.colors}).catch(()=>{});
button.addEventListener('click',()=>{const dark=document.documentElement.dataset.theme!=='dark';document.documentElement.dataset.theme=dark?'dark':'light';button.setAttribute('aria-pressed',String(dark));button.textContent=dark?'切换浅色':'切换深色';if(palette)document.querySelectorAll('[data-color]').forEach(el=>el.textContent=palette[dark?'dark':'light'][el.dataset.color]);});
document.querySelector('#demo').addEventListener('click',()=>document.querySelector('#status').textContent='操作状态示例：已完成。未发送任何业务请求。');
