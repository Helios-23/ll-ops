'use strict';
(() => {
 const source=document.currentScript;
 const issuer=new URL(new URL(source.src).searchParams.get('issuer'));
 const base='/proof';
 const mount=base+'/identity';
 if(!location.pathname.startsWith(mount+'/realms/'))return;
 const realm=location.pathname.slice(mount.length).match(/^\/realms\/[^/]+\//)?.[0];
 const secure=issuer.protocol==='https:'||(issuer.protocol==='http:'&&issuer.hostname==='localhost'&&issuer.port);
 if(!realm||!secure||issuer.username||issuer.password)return;
 const local=value=>{
  const url=new URL(value,location.href);
  if(url.origin!==issuer.origin||!url.pathname.startsWith(realm))return null;
  return mount+url.pathname+url.search+url.hash;
 };
 const update=()=>{
  for(const form of document.forms){const target=local(form.action);if(target)form.action=target;}
  for(const link of document.querySelectorAll('a[href]')){const target=local(link.href);if(target)link.href=target;}
 };
 const guardLogin=(form,username)=>{
  if(!username||!form.querySelector('input[type="password"]'))return;
  const initial=location.pathname===mount+realm+'protocol/openid-connect/auth';
  const clockKey='proof.sign-in.started-at';
  let started=performance.timeOrigin;
  try{
   if(initial)sessionStorage.setItem(clockKey,String(started));
   else{
    const previous=Number(sessionStorage.getItem(clockKey));
    if(Number.isFinite(previous)&&previous>0&&previous<=started)started=previous;
   }
  }catch{}
  if(initial&&!username.readOnly&&!username.disabled){
   // Do not carry a provider-suggested identity into a new Proof sign-in. Keep same-attempt retries intact.
   username.defaultValue='';username.value='';
  }
  let restarting=false;
  const renew=event=>{
   const age=Date.now()-started;
   // Leave a margin before the runtime discards its five-minute authorization state.
   if(!restarting&&age>=0&&age<240000)return;
   event?.preventDefault();event?.stopImmediatePropagation();
   if(restarting)return;
   restarting=true;form.reset();
   location.replace(base+'/__pharos/keycloak/login?reauthenticate=true');
  };
  for(const type of ['pointerdown','focusin','keydown','submit'])form.addEventListener(type,renew,true);
  window.addEventListener('focus',()=>renew());
  window.addEventListener('pageshow',event=>{if(event.persisted)renew();});
  document.addEventListener('visibilitychange',()=>{if(document.visibilityState==='visible')renew();});
 };
 const ready=()=>{
  update();document.documentElement.dataset.proofSignin='true';
  document.title='Proof · Sign in';
  const brand=document.getElementById('kc-header-wrapper');if(brand){brand.textContent='PHAROS';const label=document.createElement('span');label.textContent='PROOF';brand.append(label);}
  const heading=document.getElementById('kc-page-title');if(heading&&document.getElementById('kc-form-login'))heading.hidden=true;
  const username=document.getElementById('username'),loginForm=document.getElementById('kc-form-login');
  if(loginForm)guardLogin(loginForm,username);
  if(username&&(document.getElementById('kc-form-login')||document.getElementById('kc-reset-password-form'))){username.type='email';username.autocomplete='username';username.inputMode='email';username.placeholder='you@example.com';const label=document.querySelector('label[for="username"]');if(label)label.textContent='Email';}
  const submit=document.getElementById('kc-login');if(submit){submit.title='Sign in';submit.setAttribute('aria-label','Sign in');}
  const actions=submit?.closest('.pf-v5-c-form__actions'),reviewers=document.getElementById('proof-add-reviewers');
  if(actions){
   actions.classList.add('proof-login-actions');actions.classList.remove('pf-v5-u-pt-xs');
   if(reviewers){const footer=reviewers.closest('.pf-v5-c-login__main-footer');actions.insertBefore(reviewers,submit);if(footer&&!footer.textContent.trim()&&!footer.querySelector('a,button,input'))footer.hidden=true;}
  }

  document.addEventListener('submit',update,true);
  document.addEventListener('click',event=>{if(event.target.closest('a[href]'))update();},true);
  // Keep provider action codes out of the visible page URL; native form actions retain their full CSRF context.
  history.replaceState(null,'',base+'/sign-in');
 };
 if(document.readyState==='loading')document.addEventListener('DOMContentLoaded',ready,{once:true});else ready();
})();
