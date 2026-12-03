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
  const slides=[...document.querySelectorAll('.showcase-slide')],choices=[...document.querySelectorAll('[data-slide-index]')];
  let current=0;
  const select=index=>{current=(index+slides.length)%slides.length;slides.forEach((slide,i)=>slide.hidden=i!==current);choices.forEach((choice,i)=>choice.setAttribute('aria-pressed',String(i===current)));document.querySelector('[data-slide-count]').textContent=`${current+1} / ${slides.length}`;};
  if(slides.length){choices.forEach(el=>el.addEventListener('click',()=>select(Number(el.dataset.slideIndex))));document.querySelectorAll('[data-slide-step]').forEach(el=>el.addEventListener('click',()=>select(current+Number(el.dataset.slideStep))));}
})();
