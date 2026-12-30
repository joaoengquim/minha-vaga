// Minha Vaga — service worker: permite instalar o app e receber avisos com o app fechado.
importScripts('https://www.gstatic.com/firebasejs/10.12.2/firebase-app-compat.js');
importScripts('https://www.gstatic.com/firebasejs/10.12.2/firebase-messaging-compat.js');
importScripts('config.js');

const cfg = (self.MINHA_VAGA_CONFIG || {}).firebase;
if (cfg && cfg.apiKey) {
  firebase.initializeApp(cfg);
  firebase.messaging(); // avisos com "notification" são exibidos automaticamente
}

const CACHE = 'minhavaga-v2';
const BASE = ['./', 'index.html', 'config.js', 'logo-branco.png', 'icone.png', 'icone-192.png'];

self.addEventListener('install', e => {
  e.waitUntil(caches.open(CACHE).then(c => c.addAll(BASE)).then(() => self.skipWaiting()));
});
self.addEventListener('activate', e => {
  e.waitUntil(caches.keys().then(ks => Promise.all(ks.filter(k => k !== CACHE).map(k => caches.delete(k))))
    .then(() => self.clients.claim()));
});
// Busca sempre a versão nova; sem internet, usa a cópia guardada.
self.addEventListener('fetch', e => {
  const u = new URL(e.request.url);
  if (e.request.method !== 'GET' || u.origin !== location.origin) return;
  e.respondWith(fetch(e.request).then(r => {
    const copia = r.clone();
    caches.open(CACHE).then(c => c.put(e.request, copia));
    return r;
  }).catch(() => caches.match(e.request).then(r => r || caches.match('index.html'))));
});
self.addEventListener('notificationclick', e => {
  e.notification.close();
  const link = (e.notification.data && e.notification.data.FCM_MSG && e.notification.data.FCM_MSG.notification
    && e.notification.data.FCM_MSG.notification.click_action) || './';
  e.waitUntil(clients.openWindow(link));
});
