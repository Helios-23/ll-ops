// Pharos implementation of the Keycloak 26.8.1 login theme's authChecker module.
const SESSION_COOKIE = 'KEYCLOAK_SESSION';
const AUTH_HASH_COOKIE = 'KC_AUTH_SESSION_HASH';
const POLL_INTERVAL = 2000;
const pending = new Set();
let stopped = false;

async function readableCookie(name) {
 let value;
 if (globalThis.cookieStore) {
  try {
   value = (await globalThis.cookieStore.get(name))?.value;
  } catch {
   return null;
  }
 } else {
  const entry = document.cookie.split(';').map(cookie => cookie.trim()).find(cookie => cookie.startsWith(name + '='));
  value = entry?.slice(name.length + 1);
 }
 return value?.startsWith('"') && value.endsWith('"') ? value.slice(1, -1) : value || null;
}

const initialSession = readableCookie(SESSION_COOKIE);

function schedule(action, delay) {
 if (stopped) return;
 const timer = setTimeout(() => {
  pending.delete(timer);
  if (!stopped) void action();
 }, delay);
 pending.add(timer);
}

function stop() {
 stopped = true;
 for (const timer of pending) clearTimeout(timer);
 pending.clear();
}

for (const form of document.forms) form.addEventListener('submit', stop);
globalThis.addEventListener('beforeunload', stop);

export async function startSessionPolling(redirectUrl) {
 if (await initialSession || stopped) return;
 const session = await readableCookie(SESSION_COOKIE);
 if (stopped) return;
 if (!session) {
  schedule(() => startSessionPolling(redirectUrl), POLL_INTERVAL);
  return;
 }
 stop();
 location.href = redirectUrl;
}

export function checkAuthSession(pageAuthSessionHash) {
 schedule(async () => {
  const actualHash = await readableCookie(AUTH_HASH_COOKIE);
  if (!stopped && actualHash && actualHash !== pageAuthSessionHash) location.reload();
 }, 1000);
}

export async function startCrossDeviceStatusPolling(statusUrl, onExpired) {
 let terminalReadings = 0;
 async function poll() {
  if (stopped) return;
  let status;
  try {
   const response = await fetch(statusUrl, {headers:{Accept:'application/json'}, cache:'no-store'});
   status = await response.json();
  } catch {
   // A transient failure leaves the login pending.
  }
  if (stopped) return;
  if (status?.status === 'complete' && status.redirectUri) {
   stop();
   location.href = status.redirectUri;
   return;
  }
  terminalReadings = ['expired', 'error'].includes(status?.status) ? terminalReadings + 1 : 0;
  // A poll can arrive between consumption of the login state and publication of completion.
  if (terminalReadings >= 2) onExpired?.();
  else schedule(poll, POLL_INTERVAL);
 }
 await poll();
}
