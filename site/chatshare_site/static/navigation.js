'use strict';
(() => {
  const menu=document.querySelector('.nav-toggle'), nav=document.getElementById('primary-nav');
  menu?.addEventListener('click',()=>{const open=menu.getAttribute('aria-expanded')!=='true';menu.setAttribute('aria-expanded',String(open));nav.classList.toggle('expanded',open);});
  const dialog=document.getElementById('announcement-modal');
  const key='chatshare-announcement-seen';
  const remember=()=>{try{sessionStorage.setItem(key,'1');}catch{/* Storage-disabled browsers can still dismiss this page's dialog. */}};
  if(dialog){
    document.querySelectorAll('[data-close-announcement]').forEach(el=>el.addEventListener('click',()=>{remember();dialog.close();}));
    document.querySelectorAll('[data-open-announcement]').forEach(el=>el.addEventListener('click',()=>dialog.showModal()));
    dialog.addEventListener('cancel',remember);
    let seen=false;try{seen=sessionStorage.getItem(key)==='1';}catch{}
    if(!seen){dialog.showModal();remember();}
  }
})();
