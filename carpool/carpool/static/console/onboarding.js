(() => {
  const target=document.querySelector('#import-target'), tier=document.querySelector('#import-tier');
  const cards=[...document.querySelectorAll('#slot-picker article')];
  const slot=document.querySelector('#import-slot'), status=document.querySelector('#slot-selection');
  const next=document.querySelector('#import-continue');
  const initialSlot=slot?.dataset.initial;
  function clear() {
    slot.value=''; next.disabled=true; status.textContent='请选择槽位。';
    cards.forEach(c=>{c.classList.remove('selected');c.querySelector('.choose-slot').setAttribute('aria-pressed','false');});
  }
  function choose(card) {
    if(!card || card.hidden || card.dataset.available!=='yes' || !card.dataset.tiers.split(',').includes(tier.value)) return;
    if(slot.value && slot.value!==card.dataset.slot)document.querySelector('#import-profile').value='';
    slot.value=card.dataset.slot; status.textContent='已选择：'+slot.value; next.disabled=false;
    cards.forEach(c=>{c.classList.toggle('selected',c===card);c.querySelector('.choose-slot').setAttribute('aria-pressed',String(c===card));});
  }
  function filter() {
    const zone=document.querySelector('#slot-timezone').value.toLowerCase();
    const available=document.querySelector('#slot-availability').value;
    cards.forEach(c=>{c.hidden=!c.dataset.tiers.split(',').includes(tier.value) || !c.dataset.timezone.toLowerCase().includes(zone) || (available && c.dataset.available!==available);});
    if(!cards.some(c=>!c.hidden && c.dataset.slot===slot.value)) clear();
  }
  if(target) {
    function suggest() {clear();const opt=target.selectedOptions[0];if(opt.dataset.tier) tier.value=opt.dataset.tier;filter();choose(cards.find(c=>c.dataset.slot===(opt.dataset.slot||initialSlot)));}
    target.addEventListener('change',()=>{document.querySelector('#import-profile').value='';suggest();}); tier.addEventListener('change',filter);
    document.querySelector('#slot-timezone').addEventListener('input',filter);
    document.querySelector('#slot-availability').addEventListener('change',filter);
    cards.forEach(c=>c.querySelector('.choose-slot').addEventListener('click',()=>choose(c)));suggest();
  }
  const draft=document.querySelector('#import-draft');
  if(draft && ['opening','validating'].includes(draft.dataset.state)) setTimeout(()=>location.reload(),3000);
  document.querySelector('#capture-form')?.addEventListener('submit',()=>document.querySelector('.chrome-frame')?.remove());
})();
