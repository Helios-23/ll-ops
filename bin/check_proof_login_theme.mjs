import assert from 'node:assert/strict';
import {readFileSync} from 'node:fs';
import {runInNewContext} from 'node:vm';

const script=readFileSync(new URL('../roles/keycloak/files/themes/pharos/login/resources/js/pharos-auth.js',import.meta.url),'utf8');
const origin='https://pharos.example.invalid',issuer='https://auth.example.invalid';
const mount='/proof_spa/identity/realms/pharos/';
const epoch=1800000000000;
const storage=new Map();
function render(path,started=epoch,{login=true}={}){
 const events=new Map(),dispatched=[],username={value:'prior@example.invalid',defaultValue:'prior@example.invalid'};
 const form={action:issuer+'/realms/pharos/login-actions/authenticate',querySelector:()=>({}),reset(){dispatched.push('reset');}};
 const document={currentScript:{src:origin+'/theme.js?issuer='+issuer},getElementById:id=>id==='username'?username:id==='kc-form-login'&&login?form:null,forms:[form],querySelectorAll:()=>[],querySelector:()=>null,documentElement:{dataset:{}},readyState:'complete',visibilityState:'visible'};
 const window={};
 for(const [scope,object] of Object.entries({document,window,form}))object.addEventListener=(type,fn)=>events.set(scope+':'+type,fn);
 let now=started;
 runInNewContext(script,{URL,document,window,performance:{timeOrigin:started},Date:{now:()=>now},location:{pathname:mount+path,href:origin+mount+path,replace:target=>dispatched.push(target)},history:{replaceState:(_,__,url)=>assert.equal(url,'/proof_spa/sign-in')},sessionStorage:{setItem:(key,value)=>storage.set(key,value),getItem:key=>storage.get(key)}});
 const dispatch=(event,extra={})=>{
  let blocked=false;events.get(event)?.({preventDefault(){blocked=true;},stopImmediatePropagation(){},...extra});return blocked;
 };
 return {form,username,dispatched,dispatch,setClock:ms=>{now=ms;}};
}

const initial=render('protocol/openid-connect/auth');
assert.equal(initial.username.value,'');
assert.equal(initial.username.defaultValue,'');
assert.match(initial.form.action,/^\/proof_spa\/identity\//);
assert.equal(initial.dispatch('form:submit'),false,'Fresh credentials can submit normally');
const retry=render('login-actions/authenticate',epoch+180000);
assert.equal(retry.username.value,'prior@example.invalid','Same-attempt wrong-password feedback keeps the field');
retry.setClock(epoch+240000);
assert.equal(retry.dispatch('form:submit'),true,'An expired form never posts stale credentials');
assert.equal(retry.dispatch('form:submit'),true,'A second click cannot submit during navigation');
assert.deepEqual(retry.dispatched,['reset','/proof_spa/__pharos/keycloak/login?reauthenticate=true']);
for(const event of ['document:visibilitychange','window:focus','window:pageshow','form:pointerdown','form:focusin','form:keydown']){
 const view=render('protocol/openid-connect/auth');view.setClock(epoch+480000);
 assert.deepEqual(view.dispatched,[],'Idle form does not create new attempts in the background');
 view.dispatch(event,{persisted:true});
 assert.deepEqual(view.dispatched,['reset','/proof_spa/__pharos/keycloak/login?reauthenticate=true']);
}
const reset=render('login-actions/reset-credentials',epoch,{login:false});
reset.setClock(epoch+480000);reset.dispatch('document:visibilitychange');
assert.deepEqual(reset.dispatched,[],'Password reset is not restarted by the password-login guard');
assert.equal(reset.username.value,'prior@example.invalid');
console.log('Proof sign-in: blank fresh form, bounded retry, interaction recovery, stale submit blocked, reset undisturbed.');
