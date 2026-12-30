// Minha Vaga — service worker padrão do Firebase Cloud Messaging (o SDK procura este arquivo).
importScripts('https://www.gstatic.com/firebasejs/10.12.2/firebase-app-compat.js');
importScripts('https://www.gstatic.com/firebasejs/10.12.2/firebase-messaging-compat.js');
importScripts('config.js');
const cfg = (self.MINHA_VAGA_CONFIG || {}).firebase;
if (cfg && cfg.apiKey) { firebase.initializeApp(cfg); firebase.messaging(); }
self.addEventListener('notificationclick', e => {
  e.notification.close();
  e.waitUntil(clients.openWindow('./'));
});
